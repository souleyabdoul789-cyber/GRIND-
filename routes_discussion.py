"""Discussion privée type groupe, liée à chaque classe GRIND.

La classe scolaire peut accueillir jusqu’à 200 membres. La salle audio LiveKit
est indépendante et limite à 10 les participants connectés simultanément. Le
groupe de messages reste une entité distincte, plafonnée à 200 membres.
"""
from datetime import datetime, timedelta, timezone
import asyncio
import logging
import hashlib
import re
import secrets
import uuid
from urllib.parse import urlparse, urlunparse, quote, urljoin

import httpx
from fastapi import APIRouter, Depends, HTTPException, Request, File, Form, UploadFile, BackgroundTasks
from fastapi.responses import StreamingResponse
from sqlalchemy import func
from sqlalchemy.orm import Session

from auth_grind import verifier_session
from database import get_db
from discussion_service import assurer_discussion, MAX_MEMBRES_DISCUSSION
from classe_salle_service import MAX_MEMBRES_CLASSE, assurer_prof_et_sieges, prochain_siege
from models import (
    Classe, ClasseMembre, ClasseDiscussion, ClasseDiscussionMembre,
    ClasseDiscussionMessage, ClasseDiscussionMessageMasque, ClasseDiscussionMention, CompteGrind,
    NotificationGrind, GrindMediaAccessTicket,
)
from ws_manager import manager
from moderation import sanction_active
from push_notifications import envoyer_notifications_push, envoyer_push_a_utilisateur, envoyer_notifications_push_par_ids
from media import _envoyer_cloudinary, _informations_fichier, CLOUDINARY_CLOUD_NAME
from cloudinary_delivery import url_privee_telechargement_raw
from media_access import creer_ticket_media, verifier_ticket_media

router = APIRouter()
MAX_MESSAGE = 5000
MAX_PAGE = 60
MAX_VOCAL_OCTETS = 8 * 1024 * 1024
logger = logging.getLogger("grind.discussion.media")


def _url_telechargement_document_cloudinary(source: str) -> str | None:
    """Délégation au helper partagé de livraison Cloudinary raw."""
    return url_privee_telechargement_raw(source, {"pdf", "docx"})


def _url_media_discussion_sans_filigrane(source: str) -> str:
    """Retire uniquement l'étape de watermark des anciennes URLs du fil privé.

    Les assets historiques du fil utilisaient le dossier public grind_posts avec
    un watermark ajouté dans l'URL de transformation. Le média source reste le
    même ; seules les URLs de livraison de discussion sont normalisées ici.
    """
    parsed = urlparse(source or "")
    if (parsed.scheme != "https" or parsed.hostname != "res.cloudinary.com"
            or parsed.port not in (None, 443) or not CLOUDINARY_CLOUD_NAME):
        return source
    parts = parsed.path.strip("/").split("/")
    if len(parts) < 6 or parts[0] != CLOUDINARY_CLOUD_NAME or parts[2] != "upload":
        return source
    if parts[1] not in {"image", "video"}:
        return source
    version_index = next((i for i, part in enumerate(parts[3:], start=3)
                          if re.fullmatch(r"v\d+", part)), None)
    if version_index is None or version_index >= len(parts) - 1:
        return source
    transformations = [part for part in parts[3:version_index]
                       if "l_grind_watermark" not in part]
    nouvelle = parts[:3] + transformations + parts[version_index:]
    return urlunparse(parsed._replace(path="/" + "/".join(nouvelle)))


def _url_poster_video_cloudinary(source: str) -> str | None:
    """Construit l'URL JPG de la première image d'une vidéo GRIND Cloudinary.

    Le nom d'hôte et le chemin de ressource sont contrôlés : aucune URL externe
    fournie par le client n'est acceptée. Les transformations de découpe existantes
    sont conservées afin que l'image corresponde au début du clip.
    """
    parsed = urlparse(source or "")
    if parsed.scheme != "https" or parsed.hostname != "res.cloudinary.com" or parsed.port not in (None, 443):
        return None
    parts = parsed.path.strip("/").split("/")
    if not CLOUDINARY_CLOUD_NAME or len(parts) < 6 or parts[0] != CLOUDINARY_CLOUD_NAME or parts[1:3] != ["video", "upload"]:
        return None
    # parts[0] = cloud name ; les segments avant v<version> sont des transformations.
    version_index = next((i for i, part in enumerate(parts[3:], start=3) if re.fullmatch(r"v\d+", part)), None)
    if version_index is None or version_index >= len(parts) - 1:
        return None
    transformations = [part for part in parts[3:version_index]
                       if "l_grind_watermark" not in part]
    if transformations:
        # A clip published from a trimmed video URL keeps its original start
        # offset, but `eo` (end offset) is irrelevant when extracting a still.
        transformations = [re.sub(r"(?:^|,)eo_[^,]+", "", part).strip(",") for part in transformations]
        transformations = [part for part in transformations if part]
    if not any(re.search(r"(?:^|,)so_[^,]+", part) for part in transformations):
        transformations = ["so_0"] + transformations
    asset_parts = parts[version_index:]
    filename = asset_parts[-1]
    stem = filename.rsplit(".", 1)[0] if "." in filename else filename
    if not stem:
        return None
    asset_parts[-1] = stem + ".jpg"
    new_parts = parts[:3] + transformations + asset_parts
    return f"https://res.cloudinary.com/{'/'.join(new_parts)}"


def _identite(session_token: str, db: Session) -> str:
    username = verifier_session(session_token, db)
    if not username:
        raise HTTPException(status_code=401, detail="Session GRIND invalide ou expirée.")
    return username


def _classe_et_discussion(db: Session, classe_id: int):
    classe = db.get(Classe, classe_id)
    if classe is None:
        raise HTTPException(status_code=404, detail="Classe introuvable.")
    discussion = assurer_discussion(db, classe)
    db.flush()
    return classe, discussion


def _membre(db: Session, discussion_id: int, username: str) -> ClasseDiscussionMembre:
    membre = db.query(ClasseDiscussionMembre).filter_by(
        discussion_id=discussion_id, username=username
    ).first()
    if membre is None or membre.actif == 0:
        raise HTTPException(status_code=403, detail="Tu n'es pas membre de cette discussion.")
    return membre


def _nom_compte(db: Session, username: str) -> str:
    compte = db.get(CompteGrind, username)
    if not compte:
        return username
    return " ".join(x for x in [compte.prenom, compte.nom] if x).strip() or username


def _identites_comptes(db: Session, usernames: set[str]) -> dict[str, str]:
    """Précharge les identités d'un lot pour éviter une requête par message/membre."""
    if not usernames:
        return {}
    comptes = db.query(CompteGrind).filter(CompteGrind.username.in_(usernames)).all()
    resultat = {}
    for compte in comptes:
        resultat[compte.username] = (
            " ".join(x for x in [compte.prenom, compte.nom] if x).strip() or compte.username
        )
    return resultat

def _serialiser_messages(db: Session, classe_id: int, messages: list[ClasseDiscussionMessage]) -> list[dict]:
    if not messages:
        return []
    parent_ids = {int(m.reply_to_id) for m in messages if m.reply_to_id}
    parents = db.query(ClasseDiscussionMessage).filter(ClasseDiscussionMessage.id.in_(parent_ids)).all() if parent_ids else []
    parent_map = {p.id: p for p in parents}
    usernames = {m.auteur_username for m in messages}
    usernames.update(p.auteur_username for p in parents)
    noms = _identites_comptes(db, usernames)
    # Un seul chargement des curseurs de lecture pour toute la page (pas de N+1).
    curseurs_lecture = {
        username: int(dernier_id or 0)
        for username, dernier_id, actif in db.query(
            ClasseDiscussionMembre.username,
            ClasseDiscussionMembre.dernier_message_lu_id,
            ClasseDiscussionMembre.actif,
        ).filter_by(discussion_id=messages[0].discussion_id).all()
        if actif != 0
    }
    resultats = []
    for message in messages:
        supprime = bool(getattr(message, "supprime_pour_tous", 0))
        parent = parent_map.get(message.reply_to_id) if message.reply_to_id else None
        parent_supprime = bool(getattr(parent, "supprime_pour_tous", 0)) if parent else False
        extrait_parent = (
            "Message supprimé" if parent_supprime else
            ((parent.contenu or "")[:180] or ("Message vocal" if parent.piece_type == "audio" else parent.piece_nom or "Pièce jointe"))
        ) if parent else None
        resultats.append({
            "id": message.id, "auteur": message.auteur_username,
            "client_message_id": getattr(message, "client_message_id", None),
            "auteur_nom": noms.get(message.auteur_username, message.auteur_username),
            "contenu": "Ce message a été supprimé." if supprime else (message.contenu or ""),
            "reply_to_id": message.reply_to_id,
            "reply": ({"id": parent.id, "auteur": parent.auteur_username,
                       "auteur_nom": noms.get(parent.auteur_username, parent.auteur_username),
                       "contenu": extrait_parent} if parent else None),
            "style_texte": message.style_texte or "normal",
            "piece": ({"url": f"/api/classes/{classe_id}/discussion/messages/{message.id}/piece",
                       "type": message.piece_type, "nom": message.piece_nom,
                       "mime": message.piece_mime, "taille": message.piece_taille}
                      if message.piece_url and not supprime else None),
            "created_at": message.created_at.isoformat() if message.created_at else None,
            "modifie": bool(getattr(message, "modifie", 0)) and not supprime,
            "modifie_le": message.modifie_le.isoformat() if getattr(message, "modifie_le", None) else None,
            "supprime_pour_tous": supprime,
            "lu_par_au_moins_un": any(
                lecteur != message.auteur_username and dernier_id >= int(message.id)
                for lecteur, dernier_id in curseurs_lecture.items()
            ),
        })
    return resultats

def _serialiser_message(db: Session, classe_id: int, message: ClasseDiscussionMessage) -> dict:
    return _serialiser_messages(db, classe_id, [message])[0]


def _creer_notifications_message(db: Session, classe: Classe, discussion: ClasseDiscussion,
                                 message: ClasseDiscussionMessage, auteur: str, extrait: str,
                                 exclus: set[str] | None = None):
    exclus = set(exclus or ()) | {auteur}
    usernames = [row[0] for row in db.query(ClasseDiscussionMembre.username).filter_by(
        discussion_id=discussion.id, actif=1
    ).all() if row[0] not in exclus]
    notifications = []
    for cible in usernames:
        notification = NotificationGrind(
            destinataire_username=cible, acteur_username=auteur, type="message_classe",
            resource_type="classe_discussion_message", resource_id=message.id,
            classe_id=classe.id, extrait=(extrait or "Nouveau message")[:180],
        )
        db.add(notification)
        notifications.append(notification)
    return notifications


def _preparer_notifications_discussion(db: Session, notifications):
    """Construit les payloads avant fermeture de la session SQLAlchemy."""
    lignes = list(notifications or [])
    if not lignes:
        return []
    usernames = {notification.acteur_username for notification in lignes if notification.acteur_username}
    noms = _identites_comptes(db, usernames)
    classe_ids = {int(n.classe_id) for n in lignes if n.classe_id}
    classes = db.query(Classe).filter(Classe.id.in_(classe_ids)).all() if classe_ids else []
    classes_map = {c.id: c for c in classes}
    discussion_ids = {
        int(n.resource_id) for n in lignes
        if n.resource_type == "classe_discussion" and n.resource_id
    }
    message_ids = {
        int(n.resource_id) for n in lignes
        if n.resource_type == "classe_discussion_message" and n.resource_id
    }
    messages = db.query(ClasseDiscussionMessage).filter(ClasseDiscussionMessage.id.in_(message_ids)).all() if message_ids else []
    discussion_ids.update(int(m.discussion_id) for m in messages if m.discussion_id)
    discussions = db.query(ClasseDiscussion).filter(ClasseDiscussion.id.in_(discussion_ids)).all() if discussion_ids else []
    discussions_map = {d.id: d for d in discussions}
    discussion_id_par_message = {m.id: m.discussion_id for m in messages}
    resultats = []
    for notification in lignes:
        discussion_id = (
            notification.resource_id if notification.resource_type == "classe_discussion"
            else discussion_id_par_message.get(notification.resource_id) if notification.resource_type == "classe_discussion_message"
            else None
        )
        classe = classes_map.get(notification.classe_id)
        discussion = discussions_map.get(discussion_id)
        resultats.append((notification.destinataire_username, {
            "type": "persistante", "id": f"notification-{notification.id}",
            "notificationId": notification.id, "eventType": notification.type,
            "acteur": notification.acteur_username,
            "acteur_nom": noms.get(notification.acteur_username, notification.acteur_username),
            "resource_type": notification.resource_type, "resource_id": notification.resource_id,
            "classe_id": notification.classe_id,
            "classe_nom": classe.nom if classe else None,
            "discussion_nom": discussion.nom if discussion else None,
            "extrait": notification.extrait, "lu": bool(notification.lu),
        }))
    return resultats


async def _diffuser_notifications_discussion(evenements):
    """Diffuse les payloads déjà préparés, en parallèle, hors requête SQL."""
    if evenements:
        await asyncio.gather(*(manager.notifier_utilisateur(username, payload)
                               for username, payload in evenements))



def _serialiser_membres(db: Session, classe_id: int, membres: list[ClasseDiscussionMembre]) -> list[dict]:
    if not membres:
        return []
    usernames = {m.username for m in membres}
    noms = _identites_comptes(db, usernames)
    membres_classe = {row[0] for row in db.query(ClasseMembre.username).filter(
        ClasseMembre.classe_id == classe_id, ClasseMembre.username.in_(usernames)
    ).all()}
    return [{
        "username": m.username, "nom": noms.get(m.username, m.username), "role": m.role,
        "restreint": bool(m.restreint),
        "restriction_jusqua": m.restriction_jusqua.isoformat() if m.restriction_jusqua else None,
        "est_en_classe": m.username in membres_classe,
    } for m in membres]

def _serialiser_membre(db: Session, classe_id: int, membre: ClasseDiscussionMembre) -> dict:
    return _serialiser_membres(db, classe_id, [membre])[0]

def _verifier_piece(piece: dict | None, db: Session | None = None, username: str | None = None):
    if not piece:
        return None
    url = str(piece.get("url") or "").strip()
    genre = str(piece.get("type") or "").strip().lower()
    nom = str(piece.get("nom") or "fichier").replace("\\", "/").split("/")[-1][:180]
    mime = str(piece.get("mime") or "")[:120]
    try:
        taille = int(piece.get("taille") or 0)
    except (TypeError, ValueError):
        taille = 0
    parsed = urlparse(url)
    if (parsed.scheme != "https" or parsed.hostname != "res.cloudinary.com"
            or parsed.port not in (None, 443) or not CLOUDINARY_CLOUD_NAME
            or parsed.path.strip("/").split("/", 1)[0] != CLOUDINARY_CLOUD_NAME):
        raise HTTPException(status_code=400, detail="La pièce jointe doit provenir du stockage GRIND.")
    limites = {"image": ("/image/upload/", 25), "video": ("/video/upload/", 300), "audio": ("/video/upload/", 8), "document": ("/raw/upload/", 15)}
    if genre not in limites:
        raise HTTPException(status_code=400, detail="Type de pièce jointe non accepté.")
    chemin, max_mo = limites[genre]
    if chemin not in parsed.path:
        raise HTTPException(status_code=400, detail="Le type de ressource Cloudinary ne correspond pas à la pièce jointe.")
    if db is None:
        if taille <= 0 or taille > max_mo * 1024 * 1024:
            raise HTTPException(status_code=413, detail=f"La pièce jointe est invalide ou dépasse {max_mo} Mo.")
    # Accepter uniquement les espaces GRIND prévus par les endpoints d'upload.
    # Le nom du cloud seul ne suffit pas : un autre public_id du même compte
    # ne doit pas pouvoir être attaché arbitrairement à une discussion.
    segments = parsed.path.strip("/").split("/")
    version_index = next((i for i, segment in enumerate(segments[3:], start=3)
                          if re.fullmatch(r"v[0-9]+", segment)), None)
    if version_index is None or version_index >= len(segments) - 1:
        raise HTTPException(status_code=400, detail="La référence Cloudinary n'est pas complète.")
    public_id = "/".join(segments[version_index + 1:])
    dossier_attendu = {
        "image": ("grind_posts/", "grind_discussion_media/"),
        "video": ("grind_posts/", "grind_discussion_media/"),
        "document": ("grind_documents/",),
        "audio": ("grind_discussion_audio/",),
    }
    if not public_id.startswith(dossier_attendu[genre]):
        raise HTTPException(status_code=400, detail="Ce fichier ne provient pas d'un espace de stockage média GRIND autorisé.")
    extension = nom.rsplit(".", 1)[-1].lower() if "." in nom else ""
    extensions = {
        "image": {"jpg", "jpeg", "png", "webp"},
        "video": {"mp4", "mov", "webm"},
        "document": {"pdf", "docx"},
        "audio": {"webm", "ogg", "m4a", "mp3"},
    }
    if extension not in extensions[genre]:
        raise HTTPException(status_code=415, detail="Extension de pièce jointe non prise en charge.")
    if genre == "audio" and not mime.startswith("audio/"):
        raise HTTPException(status_code=415, detail="Le message vocal doit être un fichier audio valide.")
    if db is not None:
        if not username:
            raise HTTPException(status_code=401, detail="Compte GRIND requis pour joindre ce média.")
        from media_assets import verifier_proprietaire_media
        asset = verifier_proprietaire_media(db, username=username, url=url)
        taille = int(asset.size_bytes or 0)
        mime_asset = str(asset.mime_type or "").lower()
        if taille <= 0 or taille > max_mo * 1024 * 1024:
            raise HTTPException(status_code=413, detail=f"La pièce jointe dépasse la limite de {max_mo} Mo.")
        mime_autorises = {
            "image": {"image/jpeg", "image/png", "image/webp"},
            "video": {"video/mp4", "video/quicktime", "video/webm"},
            "audio": {"audio/webm", "audio/ogg", "audio/mp4", "audio/mpeg"},
            "document": {"application/pdf", "application/vnd.openxmlformats-officedocument.wordprocessingml.document"},
        }
        if mime_asset not in mime_autorises[genre]:
            raise HTTPException(status_code=415, detail="Le type réel du fichier ne correspond pas à cette pièce jointe.")
        if mime and mime.lower() != mime_asset:
            raise HTTPException(status_code=415, detail="Le type de fichier déclaré ne correspond pas au fichier stocké.")
        mime = mime_asset
    return {"url": url, "type": genre, "nom": nom, "mime": mime, "taille": taille}


def _message_est_masque(db: Session, username: str, message_id: int) -> bool:
    return db.query(ClasseDiscussionMessageMasque.id).filter_by(
        username=username, message_id=message_id
    ).first() is not None


def _exiger_message_visible(db: Session, username: str, message_id: int) -> None:
    if _message_est_masque(db, username, message_id):
        raise HTTPException(status_code=404, detail="Message introuvable.")


def _restriction_active(db: Session, membre: ClasseDiscussionMembre) -> bool:
    if not membre.restreint:
        return False
    if membre.restriction_jusqua is not None:
        fin = membre.restriction_jusqua
        fin = fin if fin.tzinfo else fin.replace(tzinfo=timezone.utc)
        if fin <= datetime.now(timezone.utc):
            membre.restreint = 0
            membre.restriction_jusqua = None
            db.commit()
            return False
    return True


def _exiger_admin(membre: ClasseDiscussionMembre):
    if membre.role not in ("owner", "admin"):
        raise HTTPException(status_code=403, detail="Réservé au propriétaire et aux administrateurs du groupe.")


@router.get("/api/classes/{classe_id}/discussion")
async def obtenir_discussion(classe_id: int, request: Request, session_token: str, db: Session = Depends(get_db)):
    username = _identite(session_token, db)
    classe, discussion = _classe_et_discussion(db, classe_id)
    moi = _membre(db, discussion.id, username)
    membres = db.query(ClasseDiscussionMembre).filter_by(discussion_id=discussion.id, actif=1).order_by(
        ClasseDiscussionMembre.role.asc(), ClasseDiscussionMembre.joined_at.asc()
    ).all()
    messages_masques = db.query(ClasseDiscussionMessageMasque.message_id).filter_by(username=username)
    messages = db.query(ClasseDiscussionMessage).filter(
        ClasseDiscussionMessage.discussion_id == discussion.id,
        ~ClasseDiscussionMessage.id.in_(messages_masques),
    ).order_by(ClasseDiscussionMessage.id.desc()).limit(50).all()
    mentions = db.query(ClasseDiscussionMention).join(
        ClasseDiscussionMessage, ClasseDiscussionMessage.id == ClasseDiscussionMention.message_id
    ).filter(
        ClasseDiscussionMention.username == username,
        ClasseDiscussionMention.lu == 0,
        ClasseDiscussionMessage.discussion_id == discussion.id,
    ).count()
    photo_url_privee = None
    if discussion.photo_url:
        ticket_photo = creer_ticket_media(
            db, username=username, resource_type="discussion_photo", resource_id=discussion.id,
            container_id=classe.id, purpose="read", duree=3600,
        )
        photo_url_privee = (
            f"{str(request.base_url).rstrip('/')}/api/classes/{classe.id}/discussion/photo?ticket={ticket_photo}"
        )
    db.commit()  # persiste la création lazy éventuelle et le ticket photo individuel
    return {
        "discussion": {
            "id": discussion.id, "classe_id": classe.id,
            "nom": discussion.nom or classe.nom, "photo_url": photo_url_privee,
            "code_invitation": discussion.code_invitation,
            "owner_username": discussion.owner_username,
            "nb_membres": len(membres), "limite_membres": MAX_MEMBRES_DISCUSSION,
            "mon_role": moi.role, "restreint": _restriction_active(db, moi),
            "restriction_jusqua": moi.restriction_jusqua.isoformat() if moi.restriction_jusqua else None,
            "mentions_non_lues": mentions,
            "est_membre_classe": db.query(ClasseMembre.id).filter_by(classe_id=classe.id, username=username).first() is not None,
            "code_classe": classe.code_invitation,
            "nom_classe": classe.nom,
        },
        "membres": _serialiser_membres(db, classe.id, membres),
        "messages": _serialiser_messages(db, classe.id, list(reversed(messages))),
    }


@router.get("/api/classes/{classe_id}/discussion/messages")
async def lister_messages(classe_id: int, session_token: str, before_id: int | None = None,
                          after_id: int | None = None, limit: int = 50, db: Session = Depends(get_db)):
    username = _identite(session_token, db)
    classe, discussion = _classe_et_discussion(db, classe_id)
    _membre(db, discussion.id, username)
    limite = max(1, min(int(limit or 50), MAX_PAGE))
    messages_masques = db.query(ClasseDiscussionMessageMasque.message_id).filter_by(username=username)
    q = db.query(ClasseDiscussionMessage).filter(
        ClasseDiscussionMessage.discussion_id == discussion.id,
        ~ClasseDiscussionMessage.id.in_(messages_masques),
    )
    if before_id:
        q = q.filter(ClasseDiscussionMessage.id < before_id)
        rows = q.order_by(ClasseDiscussionMessage.id.desc()).limit(limite).all()
        rows = list(reversed(rows))
    elif after_id:
        q = q.filter(ClasseDiscussionMessage.id > after_id)
        rows = q.order_by(ClasseDiscussionMessage.id.asc()).limit(limite).all()
    else:
        rows = q.order_by(ClasseDiscussionMessage.id.desc()).limit(limite).all()
        rows = list(reversed(rows))
    return {"messages": _serialiser_messages(db, classe.id, rows), "has_more": len(rows) == limite}


@router.post("/api/classes/{classe_id}/discussion/lecture")
async def marquer_messages_lus(classe_id: int, data: dict, db: Session = Depends(get_db)):
    '''Enregistre le plus haut message réellement affiché par un membre actif.'''
    username = _identite(data.get("session_token", ""), db)
    _, discussion = _classe_et_discussion(db, classe_id)
    membre = db.query(ClasseDiscussionMembre).filter_by(
        discussion_id=discussion.id, username=username
    ).with_for_update().first()
    if membre is None or membre.actif == 0:
        raise HTTPException(status_code=403, detail="Tu n'es pas membre de cette discussion.")

    try:
        dernier_id_demande = int(data.get("dernier_message_id") or 0)
    except (TypeError, ValueError):
        dernier_id_demande = 0
    if dernier_id_demande <= 0:
        raise HTTPException(status_code=400, detail="Position de lecture invalide.")

    existe = db.query(ClasseDiscussionMessage.id).filter_by(
        id=dernier_id_demande, discussion_id=discussion.id
    ).first()
    if existe is None:
        raise HTTPException(status_code=404, detail="Message introuvable dans cette discussion.")

    precedent = int(membre.dernier_message_lu_id or 0)
    nouveau = max(precedent, dernier_id_demande)
    if nouveau > precedent:
        membre.dernier_message_lu_id = nouveau
        db.commit()
        await manager.diffuser_discussion(discussion.id, {
            "type": "read_receipt", "username": username, "last_message_id": nouveau,
        })
    return {"success": True, "dernier_message_lu_id": nouveau}


@router.post("/api/classes/{classe_id}/discussion/media-tickets")
async def creer_tickets_media_discussion(classe_id: int, data: dict, db: Session = Depends(get_db)):
    """Émet des URL temporaires limitées aux pièces des messages demandés."""
    username = _identite(data.get("session_token", ""), db)
    classe, discussion = _classe_et_discussion(db, classe_id)
    _membre(db, discussion.id, username)
    ids_bruts = data.get("message_ids") or []
    if not isinstance(ids_bruts, list) or len(ids_bruts) > MAX_PAGE:
        raise HTTPException(status_code=400, detail="La liste des médias demandés est invalide.")
    ids = []
    for valeur in ids_bruts:
        try:
            identifiant = int(valeur)
        except (TypeError, ValueError):
            continue
        if identifiant > 0 and identifiant not in ids:
            ids.append(identifiant)
    masques = {row[0] for row in db.query(ClasseDiscussionMessageMasque.message_id).filter(
        ClasseDiscussionMessageMasque.username == username,
        ClasseDiscussionMessageMasque.message_id.in_(ids),
    ).all()} if ids else set()
    messages = db.query(ClasseDiscussionMessage).filter(
        ClasseDiscussionMessage.discussion_id == discussion.id,
        ClasseDiscussionMessage.id.in_(ids),
        ClasseDiscussionMessage.piece_url.isnot(None),
        ClasseDiscussionMessage.supprime_pour_tous != 1,
        ~ClasseDiscussionMessage.id.in_(masques or [-1]),
    ).all() if ids else []
    resultats = {}
    for message in messages:
        ticket = creer_ticket_media(
            db, username=username, resource_type="discussion", resource_id=message.id,
            container_id=classe_id, purpose="read", duree=3600,
        )
        base = f"/api/classes/{classe_id}/discussion/messages/{message.id}/piece?ticket={ticket}"
        resultats[str(message.id)] = {"url": base, "poster_url": base + "&poster=1" if message.piece_type == "video" else None}
    db.commit()
    return {"tickets": resultats, "expires_in": 3600}

@router.post("/api/classes/{classe_id}/discussion/messages/{message_id}/media-ticket")
async def creer_ticket_media_discussion(classe_id: int, message_id: int, data: dict, db: Session = Depends(get_db)):
    username = _identite(data.get("session_token", ""), db)
    classe, discussion = _classe_et_discussion(db, classe_id)
    _membre(db, discussion.id, username)
    message = db.query(ClasseDiscussionMessage).filter_by(id=message_id, discussion_id=discussion.id).first()
    if message is None or not message.piece_url or bool(getattr(message, "supprime_pour_tous", 0)):
        raise HTTPException(status_code=404, detail="Pièce jointe introuvable.")
    _exiger_message_visible(db, username, message.id)
    purpose = "download" if bool(data.get("download")) else "read"
    ticket = creer_ticket_media(db, username=username, resource_type="discussion", resource_id=message.id,
                                container_id=classe_id, purpose=purpose, duree=300 if purpose == "download" else 3600)
    db.commit()
    url = f"/api/classes/{classe_id}/discussion/messages/{message.id}/piece?ticket={ticket}"
    if purpose == "download":
        url += "&download=1"
    return {"url": url, "expires_in": 300 if purpose == "download" else 3600}

@router.get("/api/classes/{classe_id}/discussion/messages/{message_id}/piece")
async def obtenir_piece_message(
    classe_id: int, message_id: int, request: Request, session_token: str | None = None,
    ticket: str | None = None, db: Session = Depends(get_db),
    download: bool = False,
    poster: bool = False,
):
    """Diffuse une pièce jointe privée aux seuls membres actifs, avec support Range.

    Les documents raw disposent d'un second chemin de livraison : si le CDN
    public Cloudinary renvoie 401, le serveur génère une URL API signée à durée
    courte et la consomme lui-même. Le lien et les secrets ne quittent jamais GRIND.
    """
    purpose = "download" if download else "read"
    if ticket:
        autorisation = verifier_ticket_media(
            db, ticket, resource_type="discussion", resource_id=message_id,
            container_id=classe_id, purpose=purpose,
        )
        username = autorisation.username
    else:
        # Compatibilité avec les anciennes versions : les nouvelles URLs utilisent ticket=.
        username = _identite(session_token or "", db)
    classe, discussion = _classe_et_discussion(db, classe_id)
    _membre(db, discussion.id, username)
    message = db.query(ClasseDiscussionMessage).filter_by(
        id=message_id, discussion_id=discussion.id
    ).first()
    if message is None or not message.piece_url or bool(getattr(message, "supprime_pour_tous", 0)):
        raise HTTPException(status_code=404, detail="Pièce jointe introuvable.")
    _exiger_message_visible(db, username, message.id)

    media_poster = False
    source_url = message.piece_url
    if message.piece_type in ("image", "video"):
        source_url = _url_media_discussion_sans_filigrane(source_url)
    if poster:
        if message.piece_type != "video":
            raise HTTPException(status_code=400, detail="Aucune miniature vidéo pour cette pièce jointe.")
        source_url = _url_poster_video_cloudinary(source_url)
        if not source_url:
            raise HTTPException(status_code=502, detail="La miniature de cette vidéo n'est pas disponible.")
        media_poster = True

    parsed = urlparse(source_url)
    if (parsed.scheme != "https" or parsed.hostname != "res.cloudinary.com"
            or parsed.port not in (None, 443) or not CLOUDINARY_CLOUD_NAME
            or parsed.path.strip("/").split("/", 1)[0] != CLOUDINARY_CLOUD_NAME):
        raise HTTPException(status_code=502, detail="La pièce jointe n'est pas disponible pour le moment.")

    entetes = {"Accept-Encoding": "identity", "Accept": "image/jpeg" if media_poster else "*/*"}
    range_header = request.headers.get("range")
    if not media_poster and message.piece_type != "document" and range_header and re.fullmatch(r"bytes=(?:\d+-\d*|-\d+)", range_header.strip()):
        entetes["Range"] = range_header.strip()

    client = httpx.AsyncClient(timeout=httpx.Timeout(300.0, connect=20.0), follow_redirects=False)
    upstream = None
    current_url = source_url
    try:
        # Première tentative via CDN. Pour les documents seulement, un 401
        # déclenche une seule tentative via l'URL privée signée.
        for tentative in range(2 if message.piece_type == "document" and not media_poster else 1):
            if tentative == 1:
                current_url = _url_telechargement_document_cloudinary(source_url)
                if not current_url:
                    break
                entetes.pop("Range", None)

            for numero_redirection in range(5):
                upstream_request = client.build_request("GET", current_url, headers=entetes)
                upstream = await client.send(upstream_request, stream=True)
                if upstream.status_code not in (301, 302, 303, 307, 308):
                    break

                location = upstream.headers.get("location")
                await upstream.aclose()
                upstream = None
                if not location or numero_redirection == 4:
                    break
                destination = urljoin(current_url, location)
                cible = urlparse(destination)
                hote = (cible.hostname or "").lower()
                domaine_cloudinary = hote == "cloudinary.com" or hote.endswith(".cloudinary.com")
                if cible.scheme != "https" or not domaine_cloudinary:
                    logger.warning("Redirection de pièce jointe refusée: message=%s host=%s", message_id, hote[:120])
                    break
                current_url = destination

            if upstream is not None and upstream.status_code in (200, 206):
                break

            status = upstream.status_code if upstream is not None else 0
            erreur_cdn = (upstream.headers.get("x-cld-error") or "")[:240] if upstream is not None else ""
            logger.warning(
                "Échec de récupération Cloudinary message=%s type=%s status=%s erreur=%s tentative=%s",
                message_id, message.piece_type, status, erreur_cdn, tentative + 1,
            )
            if upstream is not None:
                await upstream.aclose()
                upstream = None
            if tentative == 0 and status == 401 and message.piece_type == "document" and not media_poster:
                continue
            break

        if upstream is None or upstream.status_code not in (200, 206):
            if upstream is not None:
                await upstream.aclose()
                upstream = None
            raise HTTPException(status_code=502, detail="La pièce jointe n'est pas disponible pour le moment.")

        nom_piece = message.piece_nom or "piece-jointe"
        disposition = "inline" if media_poster else ("attachment" if download or message.piece_type == "document" else "inline")
        reponse_headers = {
            "Accept-Ranges": "bytes",
            "Cache-Control": "private, max-age=3600" if media_poster else "private, no-store",
            "X-Content-Type-Options": "nosniff",
            "Content-Disposition": disposition + f"; filename*=UTF-8''{quote(nom_piece, safe='')}",
        }
        for header in ("content-length", "content-range", "etag", "last-modified"):
            if upstream.headers.get(header):
                reponse_headers[header.title()] = upstream.headers[header]

        async def flux():
            try:
                lecteur_brut = getattr(upstream, "aiter_raw", None)
                flux_source = lecteur_brut() if lecteur_brut else upstream.aiter_bytes()
                async for morceau in flux_source:
                    yield morceau
            finally:
                await upstream.aclose()
                await client.aclose()

        media_type = "image/jpeg" if media_poster else (message.piece_mime or upstream.headers.get("content-type") or "application/octet-stream")
        return StreamingResponse(
            flux(), status_code=upstream.status_code, media_type=media_type, headers=reponse_headers
        )
    except HTTPException:
        if upstream is not None:
            await upstream.aclose()
        await client.aclose()
        raise
    except httpx.HTTPError as erreur:
        logger.warning("Erreur HTTP Cloudinary message=%s type=%s", message_id, type(erreur).__name__)
        if upstream is not None:
            await upstream.aclose()
        await client.aclose()
        raise HTTPException(status_code=502, detail="La pièce jointe n'est pas disponible pour le moment.")


@router.post("/api/classes/{classe_id}/discussion/vocaux")
async def envoyer_vocal_discussion(
    classe_id: int, background_tasks: BackgroundTasks,
    session_token: str = Form(...),
    file: UploadFile = File(...),
    reply_to_id: int | None = Form(None),
    client_message_id: str | None = Form(None),
    db: Session = Depends(get_db),
):
    """Stocke le vocal sur Cloudinary (pas dans SQL), puis publie son message."""
    username = _identite(session_token, db)
    classe, discussion = _classe_et_discussion(db, classe_id)
    membre = _membre(db, discussion.id, username)
    if _restriction_active(db, membre):
        raise HTTPException(status_code=403, detail="Tu ne peux pas envoyer de message pour le moment.")
    client_message_id = str(client_message_id or "").strip()[:64]
    if client_message_id:
        if not re.fullmatch(r"[A-Za-z0-9_-]{12,64}", client_message_id):
            raise HTTPException(status_code=400, detail="Identifiant de message invalide.")
        existant = db.query(ClasseDiscussionMessage).filter_by(
            discussion_id=discussion.id, auteur_username=username, client_message_id=client_message_id
        ).first()
        if existant is not None:
            return {"success": True, "message": _serialiser_message(db, classe.id, existant), "duplicate": True}

    nom, mime, taille = _informations_fichier(file, "audio", MAX_VOCAL_OCTETS)
    params = {
        "folder": "grind_discussion_audio",
        "public_id": uuid.uuid4().hex,
        "allowed_formats": "webm,ogg,m4a,mp3",
    }
    resultat = await _envoyer_cloudinary(file, nom, mime, "video", params)
    url = str(resultat.get("secure_url") or "")
    parsed = urlparse(url)
    if parsed.scheme != "https" or parsed.hostname != "res.cloudinary.com" or "/video/upload/" not in parsed.path:
        raise HTTPException(status_code=502, detail="Le stockage n'a pas retourné un fichier vocal exploitable.")
    from media_assets import enregistrer_media_asset
    enregistrer_media_asset(
        db, username=username, url=url, mime_type=mime,
        size_bytes=int(resultat.get("bytes") or taille),
    )
    db.flush()
    piece = _verifier_piece({
        "url": url, "type": "audio", "nom": nom, "mime": mime, "taille": taille,
    }, db=db, username=username)

    parent = None
    if reply_to_id is not None:
        parent = db.get(ClasseDiscussionMessage, int(reply_to_id))
        if parent is None or parent.discussion_id != discussion.id:
            raise HTTPException(status_code=404, detail="Le message auquel tu réponds est introuvable.")

    message = ClasseDiscussionMessage(
        discussion_id=discussion.id,
        auteur_username=username,
        contenu="",
        reply_to_id=parent.id if parent else None,
        style_texte="normal",
        piece_url=piece["url"],
        piece_type="audio",
        piece_nom=piece["nom"],
        piece_mime=piece["mime"],
        piece_taille=piece["taille"],
        client_message_id=client_message_id or None,
    )
    db.add(message)
    try:
        db.flush()
    except Exception as flush_error:
        from sqlalchemy.exc import IntegrityError
        db.rollback()
        if client_message_id and isinstance(flush_error, IntegrityError):
            existant = db.query(ClasseDiscussionMessage).filter_by(
                discussion_id=discussion.id, auteur_username=username, client_message_id=client_message_id
            ).first()
            if existant is not None:
                return {"success": True, "message": _serialiser_message(db, classe.id, existant), "duplicate": True}
        raise
    notifications = _creer_notifications_message(db, classe, discussion, message, username, "Message vocal")
    db.commit()
    db.refresh(message)
    payload = _serialiser_message(db, classe.id, message)
    manager.planifier_diffusion_discussion(discussion.id, {"type": "message", "message": payload})
    evenements = _preparer_notifications_discussion(db, notifications)
    if evenements:
        background_tasks.add_task(_diffuser_notifications_discussion, evenements)
    if notifications:
        background_tasks.add_task(envoyer_notifications_push_par_ids, [n.id for n in notifications if n.id])
    return {"success": True, "message": payload}


@router.post("/api/classes/{classe_id}/discussion/messages")
async def envoyer_message(classe_id: int, data: dict, background_tasks: BackgroundTasks, db: Session = Depends(get_db)):
    username = _identite(data.get("session_token", ""), db)
    classe, discussion = _classe_et_discussion(db, classe_id)
    membre = _membre(db, discussion.id, username)
    if _restriction_active(db, membre):
        raise HTTPException(status_code=403, detail="Tu ne peux pas envoyer de message pour le moment.")
    contenu = str(data.get("contenu") or "").strip()
    if len(contenu) > MAX_MESSAGE:
        raise HTTPException(status_code=400, detail=f"Un message ne peut pas dépasser {MAX_MESSAGE} caractères.")
    piece = _verifier_piece(data.get("piece"), db=db, username=username)
    client_message_id = str(data.get("client_message_id") or "").strip()[:64]
    if client_message_id:
        if not re.fullmatch(r"[A-Za-z0-9_-]{12,64}", client_message_id):
            raise HTTPException(status_code=400, detail="Identifiant de message invalide.")
        deja_envoye = db.query(ClasseDiscussionMessage).filter_by(
            discussion_id=discussion.id, auteur_username=username, client_message_id=client_message_id
        ).first()
        if deja_envoye is not None:
            return {"success": True, "message": _serialiser_message(db, classe.id, deja_envoye), "duplicate": True}
    if not contenu and not piece:
        raise HTTPException(status_code=400, detail="Écris un message ou ajoute une pièce jointe.")
    style = str(data.get("style_texte") or "normal")
    if style not in ("normal", "serif", "mono"):
        style = "normal"
    parent_id = data.get("reply_to_id")
    parent = None
    if parent_id:
        parent = db.get(ClasseDiscussionMessage, int(parent_id))
        if parent is None or parent.discussion_id != discussion.id:
            raise HTTPException(status_code=404, detail="Le message auquel tu réponds est introuvable.")

    message = ClasseDiscussionMessage(
        discussion_id=discussion.id, auteur_username=username, contenu=contenu,
        reply_to_id=parent.id if parent else None, style_texte=style,
        piece_url=piece["url"] if piece else None,
        piece_type=piece["type"] if piece else None,
        piece_nom=piece["nom"] if piece else None,
        piece_mime=piece["mime"] if piece else None,
        piece_taille=piece["taille"] if piece else None,
        client_message_id=client_message_id or None,
    )
    db.add(message)
    try:
        db.flush()
    except Exception as flush_error:
        from sqlalchemy.exc import IntegrityError
        db.rollback()
        if client_message_id and isinstance(flush_error, IntegrityError):
            deja_envoye = db.query(ClasseDiscussionMessage).filter_by(
                discussion_id=discussion.id, auteur_username=username, client_message_id=client_message_id
            ).first()
            if deja_envoye is not None:
                return {"success": True, "message": _serialiser_message(db, classe.id, deja_envoye), "duplicate": True}
        raise

    destinataires = []
    usernames_mentionnes = set()
    pseudos = list(dict.fromkeys(pseudo.lower() for pseudo in re.findall(r"(?<![A-Za-z0-9._-])@([A-Za-z0-9][A-Za-z0-9._-]{1,22}[A-Za-z0-9])(?![A-Za-z0-9._-])", contenu)))
    comptes_mentionnes = db.query(CompteGrind).filter(func.lower(CompteGrind.username).in_(pseudos)).all() if pseudos else []
    comptes_par_pseudo = {compte.username.lower(): compte for compte in comptes_mentionnes}
    membres_cibles = db.query(ClasseDiscussionMembre.username).filter(
        ClasseDiscussionMembre.discussion_id == discussion.id,
        ClasseDiscussionMembre.actif == 1,
        ClasseDiscussionMembre.username.in_([c.username for c in comptes_mentionnes]),
    ).all() if comptes_mentionnes else []
    membres_cibles_set = {row[0] for row in membres_cibles}
    for pseudo in pseudos:
        compte = comptes_par_pseudo.get(pseudo)
        if not compte or compte.username == username or compte.username not in membres_cibles_set:
            continue  # une mention ne donne jamais accès au groupe privé
        db.add(ClasseDiscussionMention(message_id=message.id, username=compte.username))
        usernames_mentionnes.add(compte.username)
        notification = NotificationGrind(
            destinataire_username=compte.username,
            acteur_username=username,
            type="mention_classe",
            resource_type="classe_discussion_message",
            resource_id=message.id,
            classe_id=classe.id,
            extrait=(contenu[:180] or "T'a mentionné dans une discussion"),
        )
        db.add(notification)
        destinataires.append((compte.username, notification))

    notifications_mentions = [notification for _, notification in destinataires]
    notifications_generiques = _creer_notifications_message(
        db, classe, discussion, message, username, contenu[:180] or "Nouveau message", usernames_mentionnes
    )
    try:
        db.commit()
    except Exception as commit_error:
        from sqlalchemy.exc import IntegrityError
        db.rollback()
        if client_message_id and isinstance(commit_error, IntegrityError):
            deja_envoye = db.query(ClasseDiscussionMessage).filter_by(
                discussion_id=discussion.id, auteur_username=username, client_message_id=client_message_id
            ).first()
            if deja_envoye is not None:
                return {"success": True, "message": _serialiser_message(db, classe.id, deja_envoye), "duplicate": True}
        raise
    db.refresh(message)
    payload = _serialiser_message(db, classe.id, message)
    manager.planifier_diffusion_discussion(discussion.id, {"type": "message", "message": payload})
    evenements = _preparer_notifications_discussion(db, notifications_generiques)
    if evenements:
        background_tasks.add_task(_diffuser_notifications_discussion, evenements)
    if notifications_mentions or notifications_generiques:
        background_tasks.add_task(envoyer_notifications_push_par_ids, [n.id for n in notifications_mentions + notifications_generiques if n.id])
    if destinataires:
        acteur_nom = _nom_compte(db, username)
        evenements_mentions = [(cible, {
            "type": "persistante", "id": f"notification-{notification.id}",
            "notificationId": notification.id, "eventType": "mention_classe",
            "acteur": username, "acteur_nom": acteur_nom,
            "resource_type": notification.resource_type, "resource_id": message.id,
            "classe_id": classe.id, "extrait": payload["contenu"][:180], "lu": False,
        }) for cible, notification in destinataires]
        background_tasks.add_task(_diffuser_notifications_discussion, evenements_mentions)
    return {"success": True, "message": payload}


@router.patch("/api/classes/{classe_id}/discussion/messages/{message_id}")
async def modifier_message_discussion(classe_id: int, message_id: int, data: dict, db: Session = Depends(get_db)):
    username = _identite(data.get("session_token", ""), db)
    classe, discussion = _classe_et_discussion(db, classe_id)
    _membre(db, discussion.id, username)
    message = db.query(ClasseDiscussionMessage).filter_by(id=message_id, discussion_id=discussion.id).first()
    if message is None:
        raise HTTPException(status_code=404, detail="Message introuvable.")
    if bool(getattr(message, "supprime_pour_tous", 0)):
        raise HTTPException(status_code=410, detail="Ce message a déjà été supprimé pour tout le monde.")
    if message.auteur_username != username:
        raise HTTPException(status_code=403, detail="Tu peux uniquement modifier tes propres messages.")
    if message.piece_url:
        raise HTTPException(status_code=400, detail="Les messages avec pièce jointe ne peuvent pas être modifiés.")
    cree = message.created_at or datetime.now(timezone.utc)
    if cree.tzinfo is None:
        cree = cree.replace(tzinfo=timezone.utc)
    if datetime.now(timezone.utc) - cree > timedelta(minutes=15):
        raise HTTPException(status_code=403, detail="Le délai de modification de 15 minutes est dépassé.")
    contenu = str(data.get("contenu") or "").strip()
    if not contenu or len(contenu) > MAX_MESSAGE:
        raise HTTPException(status_code=400, detail=f"Le message doit contenir entre 1 et {MAX_MESSAGE} caractères.")
    message.contenu = contenu
    message.modifie = 1
    message.modifie_le = datetime.now(timezone.utc)
    db.commit()
    db.refresh(message)
    payload = _serialiser_message(db, classe.id, message)
    await manager.diffuser_discussion(discussion.id, {"type": "message_updated", "message": payload})
    return {"success": True, "message": payload}


@router.delete("/api/classes/{classe_id}/discussion/messages/{message_id}/pour-moi")
async def masquer_message_discussion(classe_id: int, message_id: int, data: dict, db: Session = Depends(get_db)):
    username = _identite(data.get("session_token", ""), db)
    _, discussion = _classe_et_discussion(db, classe_id)
    _membre(db, discussion.id, username)
    message = db.query(ClasseDiscussionMessage).filter_by(id=message_id, discussion_id=discussion.id).first()
    if message is None:
        raise HTTPException(status_code=404, detail="Message introuvable.")
    existe = db.query(ClasseDiscussionMessageMasque.id).filter_by(message_id=message_id, username=username).first()
    if not existe:
        db.add(ClasseDiscussionMessageMasque(message_id=message_id, username=username))
        db.commit()
    return {"success": True, "message_id": message_id, "supprime_pour_moi": True}


@router.delete("/api/classes/{classe_id}/discussion/messages/{message_id}/pour-tous")
async def supprimer_message_discussion_pour_tous(
    classe_id: int, message_id: int, data: dict, db: Session = Depends(get_db)
):
    """Retrait global : auteur ou administrateur/propriétaire du groupe uniquement."""
    username = _identite(data.get("session_token", ""), db)
    classe, discussion = _classe_et_discussion(db, classe_id)
    membre = _membre(db, discussion.id, username)
    message = db.query(ClasseDiscussionMessage).filter_by(
        id=message_id, discussion_id=discussion.id
    ).first()
    if message is None:
        raise HTTPException(status_code=404, detail="Message introuvable.")

    est_admin_groupe = membre.role in {"owner", "admin"}
    est_auteur = message.auteur_username == username
    if not est_auteur and not est_admin_groupe:
        raise HTTPException(status_code=403, detail="Seul l'auteur ou un administrateur du groupe peut supprimer ce message pour tout le monde.")

    if not bool(getattr(message, "supprime_pour_tous", 0)):
        # Tombstone conservé pour que tous les membres voient que le message a été retiré.
        # Les données et références de média sont effacées du message côté serveur.
        message.contenu = ""
        message.piece_url = None
        message.piece_type = None
        message.piece_nom = None
        message.piece_mime = None
        message.piece_taille = None
        message.supprime_pour_tous = 1
        db.query(ClasseDiscussionMessageMasque).filter_by(message_id=message_id).delete(synchronize_session=False)
        db.query(ClasseDiscussionMention).filter_by(message_id=message_id).delete(synchronize_session=False)
        db.commit()
        db.refresh(message)

    payload = _serialiser_message(db, classe.id, message)
    await manager.diffuser_discussion(discussion.id, {"type": "message_deleted", "message": payload})
    return {"success": True, "message": payload, "supprime_pour_tous": True}


@router.get("/api/classes/{classe_id}/discussion/membres")
async def lister_membres(classe_id: int, session_token: str, q: str = "", db: Session = Depends(get_db)):
    username = _identite(session_token, db)
    classe, discussion = _classe_et_discussion(db, classe_id)
    _membre(db, discussion.id, username)
    membres = db.query(ClasseDiscussionMembre).filter_by(discussion_id=discussion.id, actif=1).all()
    terme = (q or "").strip().lstrip("@").lower()
    resultat = _serialiser_membres(db, classe.id, membres)
    if terme:
        resultat = [m for m in resultat if terme in m["username"].lower() or terme in m["nom"].lower()]
    resultat.sort(key=lambda x: (0 if x["role"] == "owner" else 1 if x["role"] == "admin" else 2, x["nom"].lower()))
    return {"membres": resultat[:30]}


@router.get("/api/classes/{classe_id}/discussion/mentions")
async def lister_mentions(classe_id: int, session_token: str, db: Session = Depends(get_db)):
    username = _identite(session_token, db)
    classe, discussion = _classe_et_discussion(db, classe_id)
    _membre(db, discussion.id, username)
    rows = db.query(ClasseDiscussionMention, ClasseDiscussionMessage).join(
        ClasseDiscussionMessage, ClasseDiscussionMessage.id == ClasseDiscussionMention.message_id
    ).filter(
        ClasseDiscussionMention.username == username,
        ClasseDiscussionMention.lu == 0,
        ClasseDiscussionMessage.discussion_id == discussion.id,
    ).order_by(ClasseDiscussionMention.id.asc()).all()
    noms = _identites_comptes(db, {msg.auteur_username for _, msg in rows})
    return {"mentions": [{
        "id": mention.id, "message_id": msg.id, "auteur": msg.auteur_username,
        "auteur_nom": noms.get(msg.auteur_username, msg.auteur_username),
        "extrait": msg.contenu[:180], "created_at": msg.created_at.isoformat() if msg.created_at else None,
    } for mention, msg in rows]}


@router.post("/api/classes/{classe_id}/discussion/mentions/{mention_id}/lue")
async def marquer_mention_lue(classe_id: int, mention_id: int, data: dict, db: Session = Depends(get_db)):
    username = _identite(data.get("session_token", ""), db)
    classe, discussion = _classe_et_discussion(db, classe_id)
    _membre(db, discussion.id, username)
    mention = db.query(ClasseDiscussionMention).join(
        ClasseDiscussionMessage, ClasseDiscussionMessage.id == ClasseDiscussionMention.message_id
    ).filter(
        ClasseDiscussionMention.id == mention_id,
        ClasseDiscussionMention.username == username,
        ClasseDiscussionMessage.discussion_id == discussion.id,
    ).first()
    if mention is None:
        raise HTTPException(status_code=404, detail="Mention introuvable.")
    mention.lu = 1
    db.commit()
    count = db.query(ClasseDiscussionMention).join(
        ClasseDiscussionMessage, ClasseDiscussionMessage.id == ClasseDiscussionMention.message_id
    ).filter(ClasseDiscussionMention.username == username, ClasseDiscussionMention.lu == 0,
             ClasseDiscussionMessage.discussion_id == discussion.id).count()
    return {"success": True, "mentions_non_lues": count}


@router.get("/api/classes/{classe_id}/discussion/photo")
async def obtenir_photo_discussion(
    classe_id: int, request: Request, ticket: str, db: Session = Depends(get_db),
):
    """Diffuse la photo du groupe via un ticket individuel réservé aux membres."""
    _, discussion = _classe_et_discussion(db, classe_id)
    autorisation = verifier_ticket_media(
        db, ticket, resource_type="discussion_photo", resource_id=discussion.id,
        container_id=classe_id, purpose="read",
    )
    _membre(db, discussion.id, autorisation.username)
    source_url = _url_media_discussion_sans_filigrane(str(discussion.photo_url or ""))
    parsed = urlparse(source_url)
    from media_assets import extraire_reference_cloudinary
    reference = extraire_reference_cloudinary(source_url)
    public_id = reference[1] if reference else ""
    if (parsed.scheme != "https" or parsed.hostname != "res.cloudinary.com"
            or parsed.port not in (None, 443) or not CLOUDINARY_CLOUD_NAME
            or parsed.path.strip("/").split("/", 1)[0] != CLOUDINARY_CLOUD_NAME
            or "/image/upload/" not in parsed.path
            or not (public_id.startswith("grind_discussion_media/") or public_id.startswith("grind_posts/"))):
        raise HTTPException(status_code=404, detail="Photo de discussion indisponible.")

    headers = {"Accept": "image/*", "Accept-Encoding": "identity"}
    range_header = request.headers.get("range")
    if range_header and re.fullmatch(r"bytes=(?:\d+-\d*|-\d+)", range_header.strip()):
        headers["Range"] = range_header.strip()
    client = httpx.AsyncClient(timeout=httpx.Timeout(45.0, connect=10.0), follow_redirects=False)
    upstream = None
    current_url = source_url
    try:
        for numero_redirection in range(5):
            upstream = await client.send(client.build_request("GET", current_url, headers=headers), stream=True)
            if upstream.status_code not in (301, 302, 303, 307, 308):
                break
            location = upstream.headers.get("location")
            await upstream.aclose()
            upstream = None
            if not location or numero_redirection == 4:
                break
            destination = urljoin(current_url, location)
            cible = urlparse(destination)
            hote = (cible.hostname or "").lower()
            domaine_cloudinary = hote == "cloudinary.com" or hote.endswith(".cloudinary.com")
            if cible.scheme != "https" or not domaine_cloudinary:
                break
            current_url = destination
        if upstream is None or upstream.status_code not in (200, 206):
            status = upstream.status_code if upstream is not None else 0
            if upstream is not None:
                await upstream.aclose()
                upstream = None
            await client.aclose()
            raise HTTPException(status_code=502 if status >= 500 or status == 0 else 404, detail="Photo de discussion indisponible.")
        response_headers = {
            "Cache-Control": "private, no-store",
            "X-Content-Type-Options": "nosniff",
            "Accept-Ranges": "bytes",
        }
        for key in ("content-length", "content-range", "etag"):
            if upstream.headers.get(key):
                response_headers[key.title()] = upstream.headers[key]

        async def flux_photo():
            try:
                async for chunk in upstream.aiter_bytes():
                    yield chunk
            finally:
                await upstream.aclose()
                await client.aclose()

        return StreamingResponse(
            flux_photo(), status_code=upstream.status_code,
            media_type=upstream.headers.get("content-type") or "image/jpeg",
            headers=response_headers,
        )
    except HTTPException:
        if upstream is not None:
            await upstream.aclose()
        await client.aclose()
        raise
    except httpx.HTTPError:
        if upstream is not None:
            await upstream.aclose()
        await client.aclose()
        raise HTTPException(status_code=502, detail="Photo de discussion indisponible.")


@router.post("/api/classes/{classe_id}/discussion/photo")
async def modifier_photo(classe_id: int, request: Request, data: dict, db: Session = Depends(get_db)):
    username = _identite(data.get("session_token", ""), db)
    classe, discussion = _classe_et_discussion(db, classe_id)
    membre = _membre(db, discussion.id, username)
    _exiger_admin(membre)
    url = str(data.get("photo_url") or "").strip()
    parsed = urlparse(url)
    if url:
        if not (parsed.scheme == "https" and parsed.hostname == "res.cloudinary.com"
                and parsed.port in (None, 443) and CLOUDINARY_CLOUD_NAME
                and parsed.path.strip("/").split("/", 1)[0] == CLOUDINARY_CLOUD_NAME
                and "/image/upload/" in parsed.path):
            raise HTTPException(status_code=400, detail="La photo doit provenir du stockage image GRIND.")
        from media_assets import verifier_proprietaire_media
        asset = verifier_proprietaire_media(db, username=username, url=url)
        if not str(asset.mime_type or "").lower().startswith("image/"):
            raise HTTPException(status_code=415, detail="La photo du groupe doit être une image.")
        if int(asset.size_bytes or 0) <= 0 or int(asset.size_bytes or 0) > 25 * 1024 * 1024:
            raise HTTPException(status_code=413, detail="La photo du groupe dépasse 25 Mo.")
        from media_assets import extraire_reference_cloudinary
        reference = extraire_reference_cloudinary(url)
        public_id = reference[1] if reference else ""
        if not (public_id.startswith("grind_discussion_media/") or public_id.startswith("grind_posts/")):
            raise HTTPException(status_code=400, detail="Cette image ne provient pas d'un espace média GRIND autorisé.")
    discussion.photo_url = url or None
    db.commit()
    photo_url_privee = None
    if discussion.photo_url:
        ticket_photo = creer_ticket_media(
            db, username=username, resource_type="discussion_photo", resource_id=discussion.id,
            container_id=classe.id, purpose="read", duree=3600,
        )
        db.commit()
        photo_url_privee = (
            f"{str(request.base_url).rstrip('/')}/api/classes/{classe.id}/discussion/photo?ticket={ticket_photo}"
        )
    manager.planifier_diffusion_discussion(discussion.id, {"type": "group_update", "photo_changed": True})
    return {"success": True, "photo_url": photo_url_privee}


@router.post("/api/classes/{classe_id}/discussion/admins")
async def ajouter_admin(classe_id: int, data: dict, db: Session = Depends(get_db)):
    username = _identite(data.get("session_token", ""), db)
    classe, discussion = _classe_et_discussion(db, classe_id)
    acteur = _membre(db, discussion.id, username)
    if acteur.role != "owner":
        raise HTTPException(status_code=403, detail="Seul le propriétaire du groupe peut nommer un administrateur.")
    cible_username = str(data.get("username") or "").strip()
    cible = db.query(ClasseDiscussionMembre).filter_by(discussion_id=discussion.id, username=cible_username).first()
    if cible is None or cible.actif != 1 or cible.banni == 1:
        raise HTTPException(status_code=404, detail="Cette personne n'est pas membre actif du groupe.")
    if cible.role == "owner":
        raise HTTPException(status_code=400, detail="Le propriétaire ne peut pas être remplacé ici.")
    cible.role = "admin"
    db.commit()
    await manager.diffuser_discussion(discussion.id, {"type": "member_update", "username": cible.username, "role": "admin"})
    return {"success": True}


@router.delete("/api/classes/{classe_id}/discussion/admins/{cible_username}")
async def retirer_admin(classe_id: int, cible_username: str, session_token: str, db: Session = Depends(get_db)):
    username = _identite(session_token, db)
    classe, discussion = _classe_et_discussion(db, classe_id)
    acteur = _membre(db, discussion.id, username)
    if acteur.role != "owner":
        raise HTTPException(status_code=403, detail="Seul le propriétaire peut retirer un administrateur.")
    cible = db.query(ClasseDiscussionMembre).filter_by(discussion_id=discussion.id, username=cible_username).first()
    if cible is None or cible.actif != 1 or cible.role != "admin":
        raise HTTPException(status_code=404, detail="Administrateur introuvable.")
    cible.role = "membre"
    db.commit()
    await manager.diffuser_discussion(discussion.id, {"type": "member_update", "username": cible.username, "role": "membre"})
    return {"success": True}


@router.patch("/api/classes/{classe_id}/discussion/membres/{cible_username}/restriction")
async def restreindre_membre(classe_id: int, cible_username: str, data: dict, db: Session = Depends(get_db)):
    username = _identite(data.get("session_token", ""), db)
    classe, discussion = _classe_et_discussion(db, classe_id)
    acteur = _membre(db, discussion.id, username)
    _exiger_admin(acteur)
    cible = db.query(ClasseDiscussionMembre).filter_by(discussion_id=discussion.id, username=cible_username).first()
    if cible is None or cible.actif != 1:
        raise HTTPException(status_code=404, detail="Membre actif introuvable.")
    if cible.role == "owner" or (cible.role == "admin" and acteur.role != "owner"):
        raise HTTPException(status_code=403, detail="Tu ne peux pas restreindre ce rôle.")
    forever = bool(data.get("permanent", False))
    try:
        minutes = int(data.get("minutes") or 0)
    except (TypeError, ValueError):
        minutes = 0
    if not forever and minutes not in (15, 60, 360, 1440, 10080):
        raise HTTPException(status_code=400, detail="Choisis une durée autorisée ou une restriction jusqu'à levée manuelle.")
    from datetime import timedelta
    cible.restreint = 1
    cible.restriction_jusqua = None if forever else datetime.now(timezone.utc) + timedelta(minutes=minutes)
    db.commit()
    await manager.diffuser_discussion(discussion.id, {"type": "member_restriction", "username": cible.username,
        "restreint": True, "restriction_jusqua": cible.restriction_jusqua.isoformat() if cible.restriction_jusqua else None})
    return {"success": True, "restriction_jusqua": cible.restriction_jusqua.isoformat() if cible.restriction_jusqua else None}


@router.delete("/api/classes/{classe_id}/discussion/membres/{cible_username}/restriction")
async def lever_restriction(classe_id: int, cible_username: str, session_token: str, db: Session = Depends(get_db)):
    username = _identite(session_token, db)
    classe, discussion = _classe_et_discussion(db, classe_id)
    acteur = _membre(db, discussion.id, username)
    _exiger_admin(acteur)
    cible = db.query(ClasseDiscussionMembre).filter_by(discussion_id=discussion.id, username=cible_username).first()
    if cible is None or cible.actif != 1:
        raise HTTPException(status_code=404, detail="Membre actif introuvable.")
    cible.restreint = 0
    cible.restriction_jusqua = None
    db.commit()
    await manager.diffuser_discussion(discussion.id, {"type": "member_restriction", "username": cible.username, "restreint": False})
    return {"success": True}


@router.delete("/api/classes/{classe_id}/discussion/membres/{cible_username}")
async def retirer_membre(classe_id: int, cible_username: str, session_token: str, db: Session = Depends(get_db)):
    username = _identite(session_token, db)
    classe, discussion = _classe_et_discussion(db, classe_id)
    acteur = _membre(db, discussion.id, username)
    _exiger_admin(acteur)
    cible = db.query(ClasseDiscussionMembre).filter_by(discussion_id=discussion.id, username=cible_username).first()
    if cible is None:
        raise HTTPException(status_code=404, detail="Membre introuvable.")
    if cible.role == "owner" or (cible.role == "admin" and acteur.role != "owner"):
        raise HTTPException(status_code=403, detail="Tu ne peux pas retirer ce membre.")
    cible.actif = 0
    cible.banni = 1
    db.commit()
    await manager.retirer_connexions_discussion(discussion.id, cible_username)
    await manager.diffuser_discussion(discussion.id, {"type": "member_removed", "username": cible_username})
    return {"success": True}


@router.post("/api/classes/discussions/rejoindre")
async def rejoindre_discussion(data: dict, db: Session = Depends(get_db)):
    username = _identite(data.get("session_token", ""), db)
    code = str(data.get("code_invitation") or "").strip()
    # Verrouille la ligne du groupe pendant le contrôle de capacité afin que
    # deux adhésions simultanées ne dépassent pas les 200 places sur MySQL.
    discussion = db.query(ClasseDiscussion).filter_by(code_invitation=code).with_for_update().first()
    if discussion is None:
        raise HTTPException(status_code=404, detail="Lien de discussion invalide.")
    classe = db.get(Classe, discussion.classe_id)
    if classe is None:
        raise HTTPException(status_code=404, detail="Classe associée introuvable.")
    membre = db.query(ClasseDiscussionMembre).filter_by(discussion_id=discussion.id, username=username).first()
    if membre and membre.actif == 1:
        return {"success": True, "classe_id": classe.id, "discussion_id": discussion.id, "deja_membre": True}
    if membre and membre.banni == 1:
        raise HTTPException(status_code=403, detail="Tu as été exclu de cette discussion. Contacte un administrateur du groupe.")
    count = db.query(ClasseDiscussionMembre).filter_by(discussion_id=discussion.id, actif=1).count()
    if sanction_active(db, discussion.owner_username) is not None:
        raise HTTPException(status_code=403, detail="Cette discussion est temporairement suspendue.")
    if count >= MAX_MEMBRES_DISCUSSION:
        raise HTTPException(status_code=400, detail="Cette discussion a atteint sa limite de 200 membres.")
    if membre:
        membre.actif = 1
    else:
        db.add(ClasseDiscussionMembre(discussion_id=discussion.id, username=username, role="membre", actif=1, banni=0))

    notification_adhesion = None
    if discussion.owner_username != username:
        notification_adhesion = NotificationGrind(
            destinataire_username=discussion.owner_username,
            acteur_username=username,
            type="nouveau_membre_classe",
            resource_type="classe_discussion",
            resource_id=discussion.id,
            classe_id=classe.id,
            extrait=discussion.nom[:240],
        )
        db.add(notification_adhesion)
    db.commit()
    await manager.diffuser_discussion(discussion.id, {"type": "member_joined", "username": username, "nom": _nom_compte(db, username)})
    if notification_adhesion is not None:
        db.refresh(notification_adhesion)
        await manager.notifier_utilisateur(discussion.owner_username, {
            "type": "persistante", "id": f"notification-{notification_adhesion.id}",
            "notificationId": notification_adhesion.id, "eventType": "nouveau_membre_classe",
            "acteur": username, "acteur_nom": _nom_compte(db, username),
            "resource_type": "classe_discussion", "resource_id": discussion.id,
            "classe_id": classe.id, "classe_nom": classe.nom,
            "discussion_nom": discussion.nom, "extrait": discussion.nom, "lu": False,
        })
        await envoyer_notifications_push(db, [notification_adhesion])
    return {"success": True, "classe_id": classe.id, "discussion_id": discussion.id}


@router.post("/api/classes/{classe_id}/discussion/rejoindre-classe")
async def rejoindre_classe_depuis_discussion(classe_id: int, data: dict, db: Session = Depends(get_db)):
    username = _identite(data.get("session_token", ""), db)
    # Verrouille la classe pour sérialiser les adhésions et respecter le plafond de 200 membres.
    classe = db.query(Classe).filter_by(id=classe_id).with_for_update().first()
    if classe is None:
        raise HTTPException(status_code=404, detail="Classe introuvable.")
    discussion = assurer_discussion(db, classe)
    _membre(db, discussion.id, username)
    deja = db.query(ClasseMembre).filter_by(classe_id=classe.id, username=username).first()
    if deja:
        return {"success": True, "deja_membre": True, "classe_id": classe.id}
    if sanction_active(db, classe.createur_username) is not None:
        raise HTTPException(status_code=403, detail="Cette classe est suspendue.")
    count = db.query(ClasseMembre).filter_by(classe_id=classe.id).count()
    if count >= MAX_MEMBRES_CLASSE:
        raise HTTPException(status_code=400, detail="La classe réelle a atteint sa limite de 200 membres. La discussion reste accessible.")

    assurer_prof_et_sieges(db, classe)
    siege = prochain_siege(db, classe.id)
    # Aucun siège n'est requis pour adhérer : les membres supplémentaires
    # restent membres de la classe, même lorsque les 9 pupitres élèves sont occupés.
    db.add(ClasseMembre(classe_id=classe.id, username=username, role="membre", siege_index=siege))
    db.flush()
    assurer_discussion(db, classe)
    notification_adhesion = None
    if classe.createur_username != username:
        notification_adhesion = NotificationGrind(
            destinataire_username=classe.createur_username,
            acteur_username=username,
            type="nouveau_membre_classe",
            resource_type="classe",
            resource_id=classe.id,
            classe_id=classe.id,
            extrait=classe.nom[:240],
        )
        db.add(notification_adhesion)
    db.commit()
    if notification_adhesion is not None:
        db.refresh(notification_adhesion)
        await manager.notifier_utilisateur(classe.createur_username, {
            "type": "persistante", "id": f"notification-{notification_adhesion.id}",
            "notificationId": notification_adhesion.id, "eventType": "nouveau_membre_classe",
            "acteur": username, "acteur_nom": _nom_compte(db, username),
            "resource_type": "classe", "resource_id": classe.id,
            "classe_id": classe.id, "classe_nom": classe.nom,
            "extrait": classe.nom, "lu": False,
        })
        await envoyer_notifications_push(db, [notification_adhesion])
    return {"success": True, "classe_id": classe.id, "deja_membre": False}


@router.post("/api/classes/{classe_id}/discussion/proprietaire")
async def transferer_proprietaire(classe_id: int, data: dict, db: Session = Depends(get_db)):
    username = _identite(data.get("session_token", ""), db)
    classe, discussion = _classe_et_discussion(db, classe_id)
    actuel = _membre(db, discussion.id, username)
    if actuel.role != "owner":
        raise HTTPException(status_code=403, detail="Seul le propriétaire actuel peut transférer le groupe.")
    cible_username = str(data.get("username") or "").strip()
    cible = db.query(ClasseDiscussionMembre).filter_by(
        discussion_id=discussion.id, username=cible_username
    ).first()
    if cible is None or cible.actif != 1 or cible.banni == 1 or cible.username == username:
        raise HTTPException(status_code=400, detail="Choisis un autre membre actif de cette discussion.")
    cible.role = "owner"
    actuel.role = "admin"
    discussion.owner_username = cible.username
    db.commit()
    await manager.diffuser_discussion(discussion.id, {"type": "owner_changed", "username": cible.username})
    return {"success": True, "owner_username": cible.username}


@router.post("/api/classes/{classe_id}/discussion/invitation/renouveler")
async def renouveler_invitation(classe_id: int, data: dict, db: Session = Depends(get_db)):
    username = _identite(data.get("session_token", ""), db)
    classe, discussion = _classe_et_discussion(db, classe_id)
    membre = _membre(db, discussion.id, username)
    _exiger_admin(membre)
    discussion.code_invitation = secrets.token_urlsafe(18)
    db.commit()
    await manager.diffuser_discussion(discussion.id, {"type": "invitation_changed"})
    return {"success": True, "code_invitation": discussion.code_invitation}


@router.post("/api/classes/{classe_id}/discussion/quitter")
async def quitter_discussion(classe_id: int, data: dict, db: Session = Depends(get_db)):
    username = _identite(data.get("session_token", ""), db)
    classe, discussion = _classe_et_discussion(db, classe_id)
    membre = _membre(db, discussion.id, username)
    if membre.role == "owner":
        raise HTTPException(status_code=400, detail="Le propriétaire doit transférer le groupe avant de le quitter.")
    membre.actif = 0
    db.commit()
    await manager.retirer_connexions_discussion(discussion.id, username)
    return {"success": True}
