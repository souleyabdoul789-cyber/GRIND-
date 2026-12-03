"""
routes_moderation.py — signalements, administration, équipe, certification, annonces.

Comme partout dans GRIND : l'identité vient de la session (auth_grind), jamais
d'un champ envoyé par le client. Les DROITS viennent du rôle stocké en base
(compte.role) : "admin", "associe", "controleur", "annonceur" ou "supprimeur" — voir moderation.py. Le seul
moyen de devenir admin est la clé d'administration (routes_compte.py).

Toutes les routes reçoivent le session_token dans le corps de la requête
(POST), pas dans l'URL : un jeton n'a rien à faire dans un historique de
navigation ou un journal de serveur.
"""

from datetime import datetime, timedelta, timezone
import hashlib
import hmac
from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Request
from sqlalchemy import or_
from sqlalchemy.orm import Session

from database import get_db
from auth_grind import verifier_session
from moderation import (
    ADMIN_USERNAME,
    CGU_VERSION,
    NOM_ADMIN_PAR_DEFAUT,
    ROLE_ADMIN,
    ROLE_ASSOCIE,
    ROLE_ANNONCEUR,
    ROLE_SUPPRIMEUR,
    ROLES_EQUIPE,
    SUSPENSION_COURTE_MAX_JOURS,
    PERMISSIONS,
    a_permission,
    role_de,
    sanction_active,
    usernames_sanctionnes,
    detail_sanction,
    bloques_par,
    badge_de,
)
from limiteur import trop_d_echecs, noter_echec
from schemas import (
    SessionRequest,
    SignalementCreate,
    AdminListeSignalements,
    AdminTraiter,
    AdminRechercheUtilisateurs,
    AdminSupprimerCompte,
    AdminSanctionner,
    AdminLever,
    AdminNom,
    AdminEquipeNommer,
    AdminDossierSuppression,
    AdminCertifier,
    AdminAnnoncePublier,
    AdminAnnonceSupprimer,
    BlocageAction,
    ExamenEtat,
    ExamenDemander,
    AdminExamens,
    AdminExamenDossier,
    AdminExamenTraiter,
    AdminSupprimerContenu,
    AdminToutSupprimer,
    AdminSupprimerClasse,
)
from models import (
    CompteGrind,
    Post,
    PostLike,
    PostCommentaire,
    Signalement,
    Sanction,
    Annonce,
    SupportConversation,
    Examen,
    Blocage,
    Classe,
    ClasseMembre,
    ClasseFeuille,
    ClasseFeuillePermission,
    ClasseTableau,
    ClasseDiscussion,
    ClasseDiscussionMembre,
    ClasseDiscussionMessage,
    ClasseDiscussionMention,
    NotificationGrind,
    LibraryDocument,
)
from routes_posts import _serialiser as serialiser_post
from ws_manager import manager
from push_notifications import envoyer_push_a_tous
from account_purge import purger_compte
from post_media_cleanup import supprimer_post_et_documents_associes

router = APIRouter()

MOTIFS = ("inapproprie", "harcelement", "spam", "danger", "autre")
TYPES_CIBLE = ("post", "commentaire", "profil")
MAX_SIGNALEMENTS_PAR_JOUR = 20


# ------------------------------------------------------------------ identités et droits

def _identite(session_token: str, db: Session) -> str:
    username = verifier_session(session_token, db)
    if username is None:
        raise HTTPException(status_code=401, detail="Session GRIND invalide ou expirée — reconnecte-toi")
    return username


def _acteur(session_token: str, db: Session, permission: str | None = None):
    """Identité + rôle d'un membre de l'équipe. 403 pour tout autre compte."""
    username = _identite(session_token, db)
    role = role_de(db, username)
    if role is None:
        raise HTTPException(status_code=403, detail="Réservé à l'équipe d'administration")
    if permission and not a_permission(role, permission):
        raise HTTPException(status_code=403, detail="Ton rôle ne permet pas cette action")
    return username, role


def _iso(dt):
    return dt.isoformat() if dt else None


def _extrait(texte: str | None, limite: int = 300) -> str | None:
    if texte is None:
        return None
    return texte if len(texte) <= limite else texte[:limite] + "…"


def _nom_affichable(compte: CompteGrind) -> str:
    if compte.role == ROLE_ADMIN:
        return compte.nom_affiche or NOM_ADMIN_PAR_DEFAUT
    return compte.nom_affiche or compte.username


# ------------------------------------------------------------------ statut du compte

@router.post("/api/moderation/moi")
async def mon_statut(data: SessionRequest, db: Session = Depends(get_db)):
    username = _identite(data.session_token, db)
    compte = db.get(CompteGrind, username)
    role = role_de(db, username)
    return {
        "username": username,
        "role": role,
        "est_equipe": role is not None,
        "nom_affiche": compte.nom_affiche if compte else None,
        "certifie": bool(compte.certifie) if compte else False,
        "permissions": sorted(PERMISSIONS.get(role, [])),
        "cgu_version": CGU_VERSION,
        # le compte admin n'est pas un élève : il n'a pas de CGU à accepter
        "cgu_a_accepter": role != ROLE_ADMIN and compte is not None and compte.cgu_version != CGU_VERSION,
    }


@router.post("/api/moderation/accepter-cgu")
async def accepter_cgu(data: SessionRequest, db: Session = Depends(get_db)):
    username = _identite(data.session_token, db)
    compte = db.get(CompteGrind, username)
    compte.cgu_version = CGU_VERSION
    compte.cgu_acceptees_le = datetime.now(timezone.utc)
    db.commit()
    return {"success": True}


# ------------------------------------------------------------------ signaler (élèves)

def _resoudre_cible(type_cible: str, cible_id: str, db: Session):
    """Renvoie (auteur du contenu, extrait) ou lève 404/400."""
    if type_cible == "post":
        try:
            post = db.get(Post, int(cible_id))
        except ValueError:
            raise HTTPException(status_code=400, detail="Identifiant invalide")
        if post is None:
            raise HTTPException(status_code=404, detail="Ce post n'existe plus")
        extrait = _extrait(post.contenu)
        if post.media_url:
            extrait = (extrait or "") + f"  [{post.media_type or 'média'} joint]"
        return post.auteur_username, extrait

    if type_cible == "commentaire":
        try:
            commentaire = db.get(PostCommentaire, int(cible_id))
        except ValueError:
            raise HTTPException(status_code=400, detail="Identifiant invalide")
        if commentaire is None:
            raise HTTPException(status_code=404, detail="Ce commentaire n'existe plus")
        return commentaire.username, _extrait(commentaire.contenu)

    compte = db.get(CompteGrind, cible_id)
    if compte is None:
        raise HTTPException(status_code=404, detail="Ce profil n'existe pas")
    # Pour un signalement de compte, l'administration reçoit aussi un aperçu de ses derniers contenus.
    derniers = db.query(Post).filter(Post.auteur_username == compte.username).order_by(Post.created_at.desc()).limit(3).all()
    apercu = " | ".join(_extrait(p.contenu, 100) or "[média]" for p in derniers) if derniers else None
    return compte.username, (f"Derniers contenus : {apercu}" if apercu else None)


@router.post("/api/moderation/signaler")
async def signaler(data: SignalementCreate, db: Session = Depends(get_db)):
    username = _identite(data.session_token, db)

    if data.type_cible not in TYPES_CIBLE:
        raise HTTPException(status_code=400, detail="Type de contenu invalide")
    if data.motif not in MOTIFS:
        raise HTTPException(status_code=400, detail="Motif invalide")
    details = (data.details or "").strip()
    if len(details) > 500:
        raise HTTPException(status_code=400, detail="Précisions trop longues (500 caractères maximum)")

    auteur, extrait = _resoudre_cible(data.type_cible, data.cible_id, db)
    if auteur == username:
        raise HTTPException(status_code=400, detail="Tu ne peux pas signaler ton propre contenu")

    # Même personne, même contenu, signalement encore ouvert : on ne double pas.
    deja = db.query(Signalement).filter(
        Signalement.signaleur_username == username,
        Signalement.type_cible == data.type_cible,
        Signalement.cible_id == data.cible_id,
        Signalement.statut == "ouvert",
    ).first()
    if deja:
        return {"success": True, "message": "Tu avais déjà signalé ce contenu — l'administration s'en occupe"}

    # Garde-fou contre les signalements en rafale (abus du bouton).
    hier = datetime.now(timezone.utc) - timedelta(hours=24)
    nb_recents = db.query(Signalement).filter(
        Signalement.signaleur_username == username,
        Signalement.created_at > hier,
    ).count()
    if nb_recents >= MAX_SIGNALEMENTS_PAR_JOUR:
        raise HTTPException(status_code=429, detail="Trop de signalements aujourd'hui — réessaie demain")

    db.add(Signalement(
        signaleur_username=username,
        type_cible=data.type_cible,
        cible_id=data.cible_id,
        cible_username=auteur,
        motif=data.motif,
        details=details or None,
        extrait=extrait,
    ))
    db.commit()
    return {"success": True, "message": "Merci — ton signalement a été transmis à l'administration"}


# ------------------------------------------------------------------ annonces (lecture pour tous)

def _serialiser_annonce(a: Annonce, db: Session) -> dict:
    auteur = db.get(CompteGrind, a.auteur_username)
    return {
        "id": a.id,
        "titre": a.titre,
        "contenu": a.contenu,
        "created_at": _iso(a.created_at),
        "auteur": _nom_affichable(auteur) if auteur else NOM_ADMIN_PAR_DEFAUT,
        "auteur_username": a.auteur_username,
        # Une annonce non-administrative n'a pu être publiée que par un annonceur
        # autorisé à cet instant. Conserver cette attribution après retrait du rôle.
        "role": auteur.role if auteur and auteur.role in (ROLE_ADMIN, ROLE_ASSOCIE, ROLE_ANNONCEUR) else ROLE_ANNONCEUR,
        "media_url": a.media_url,
        "media_type": a.media_type,
        "document_url": a.document_url,
        "document_name": a.document_name,
        "document_type": a.document_type,
        "important": bool(a.important),
        "epinglee": bool(a.epinglee),
    }


@router.post("/api/annonces")
async def lister_annonces(data: SessionRequest, db: Session = Depends(get_db)):
    _identite(data.session_token, db)
    annonces = db.query(Annonce).order_by(Annonce.important.desc(), Annonce.epinglee.desc(), Annonce.created_at.desc()).limit(30).all()
    return {"annonces": [_serialiser_annonce(a, db) for a in annonces]}


# ------------------------------------------------------------------ équipe : bureau, aperçu, nom

@router.post("/api/admin/apercu")
async def apercu(data: SessionRequest, db: Session = Depends(get_db)):
    _, role = _acteur(data.session_token, db)
    droits = PERMISSIONS.get(role, set())
    # Ne jamais exposer les statistiques d'autres services à un rôle spécialisé.
    return {
        "nb_signalements_ouverts": db.query(Signalement).filter(Signalement.statut == "ouvert").count() if "signalements" in droits else 0,
        "nb_comptes": db.query(CompteGrind).filter(CompteGrind.username != ADMIN_USERNAME).count() if "utilisateurs" in droits else 0,
        "nb_certifies": db.query(CompteGrind).filter(CompteGrind.certifie == 1).count() if "certification" in droits else 0,
        "nb_equipe": db.query(CompteGrind).filter(CompteGrind.role.in_(ROLES_EQUIPE)).count() if "equipe" in droits else 0,
        "nb_annonces": db.query(Annonce).count() if "annonces" in droits else 0,
        "nb_support_attente": db.query(SupportConversation).filter(
            SupportConversation.statut == "ouvert", SupportConversation.attente_equipe == 1
        ).count() if "support" in droits else 0,
        "nb_examens_attente": db.query(Examen).filter(Examen.statut == "en_attente").count() if "examens" in droits else 0,
    }


@router.post("/api/admin/nom")
async def definir_nom(data: AdminNom, db: Session = Depends(get_db)):
    username, role = _acteur(data.session_token, db, "annonces")
    if role != ROLE_ADMIN:
        raise HTTPException(status_code=403, detail="Seul le compte officiel GRIND peut définir le nom d'administration.")
    nom = data.nom_affiche.strip()
    if not (2 <= len(nom) <= 40):
        raise HTTPException(status_code=400, detail="Le nom doit faire entre 2 et 40 caractères")
    compte = db.get(CompteGrind, username)
    compte.nom_affiche = nom
    db.commit()
    return {"success": True, "nom_affiche": nom}


# ------------------------------------------------------------------ signalements

def _contenu_actuel(sig: Signalement, db: Session) -> dict:
    """Ce que l'administration voit : le contenu tel qu'il est maintenant
    (ou l'extrait gardé au moment du signalement s'il a été supprimé)."""
    info = {"existe": False, "texte": sig.extrait, "media_url": None, "media_type": None}
    try:
        if sig.type_cible == "post":
            post = db.get(Post, int(sig.cible_id))
            if post:
                info.update(existe=True, texte=post.contenu, media_url=post.media_url, media_type=post.media_type)
        elif sig.type_cible == "commentaire":
            commentaire = db.get(PostCommentaire, int(sig.cible_id))
            if commentaire:
                info.update(existe=True, texte=commentaire.contenu)
        else:
            info.update(existe=db.get(CompteGrind, sig.cible_id) is not None)
    except ValueError:
        pass
    return info


def _serialiser_signalement(sig: Signalement, db: Session) -> dict:
    nb_ouverts_cible = db.query(Signalement).filter(
        Signalement.type_cible == sig.type_cible,
        Signalement.cible_id == sig.cible_id,
        Signalement.statut == "ouvert",
    ).count()
    nb_total_auteur = db.query(Signalement).filter(Signalement.cible_username == sig.cible_username).count()
    sanction = sanction_active(db, sig.cible_username)
    role_auteur = role_de(db, sig.cible_username)
    return {
        "id": sig.id,
        "signaleur": sig.signaleur_username,
        "type_cible": sig.type_cible,
        "cible_id": sig.cible_id,
        "auteur": sig.cible_username,
        "motif": sig.motif,
        "details": sig.details,
        "contenu": _contenu_actuel(sig, db),
        "statut": sig.statut,
        "decision": sig.decision,
        "note_admin": sig.note_admin,
        "traite_par": sig.traite_par,
        "traite_le": _iso(sig.traite_le),
        "created_at": _iso(sig.created_at),
        "nb_signalements_ce_contenu": nb_ouverts_cible,
        "nb_signalements_auteur": nb_total_auteur,
        "auteur_sanctionne": sanction.type if sanction else None,
        "auteur_role": role_auteur,
    }


@router.post("/api/admin/signalements")
async def lister_signalements(data: AdminListeSignalements, db: Session = Depends(get_db)):
    _acteur(data.session_token, db, "signalements")
    if data.statut not in ("ouvert", "traite", "tous"):
        raise HTTPException(status_code=400, detail="Statut invalide")

    requete = db.query(Signalement)
    if data.statut != "tous":
        requete = requete.filter(Signalement.statut == data.statut)
    signalements = requete.order_by(Signalement.created_at.desc()).limit(100).all()

    nb_ouverts = db.query(Signalement).filter(Signalement.statut == "ouvert").count()
    return {
        "nb_ouverts": nb_ouverts,
        "signalements": [_serialiser_signalement(s, db) for s in signalements],
    }


# ------------------------------------------------------------------ sanctions

def _verifier_droit_de_sanction(role: str, type_sanction: str, duree_jours):
    """Qui peut infliger quoi : le contrôleur ne suspend que brièvement, le
    bannissement est réservé aux associés et à l'administrateur."""
    if type_sanction == "bannissement":
        if not a_permission(role, "bannissement"):
            raise HTTPException(status_code=403, detail="Le bannissement est réservé aux associés et à l'administrateur")
        return
    if a_permission(role, "suspension"):
        return
    if not a_permission(role, "suspension_courte"):
        raise HTTPException(status_code=403, detail="Ton rôle ne permet pas de suspendre")
    if duree_jours is None or duree_jours > SUSPENSION_COURTE_MAX_JOURS:
        raise HTTPException(
            status_code=403,
            detail=f"Un contrôleur peut suspendre {SUSPENSION_COURTE_MAX_JOURS} jours au maximum",
        )


def _verifier_cible(db: Session, role_acteur: str, username_cible: str):
    role_cible = role_de(db, username_cible)
    if role_cible == ROLE_ADMIN:
        raise HTTPException(status_code=400, detail="L'administrateur ne peut pas être sanctionné")
    if role_cible is not None and role_acteur != ROLE_ADMIN:
        raise HTTPException(status_code=403, detail="Seul l'administrateur peut sanctionner un membre de l'équipe")


def _creer_sanction(db: Session, acteur: str, role: str, username: str, type_sanction: str, duree_jours, motif: str,
                    examen_possible: bool = False) -> Sanction:
    if db.get(CompteGrind, username) is None:
        raise HTTPException(status_code=404, detail="Compte introuvable")
    if type_sanction not in ("suspension", "bannissement"):
        raise HTTPException(status_code=400, detail="Type de sanction invalide")

    fin = None
    if type_sanction == "suspension":
        if duree_jours is None or not (1 <= duree_jours <= 365):
            raise HTTPException(status_code=400, detail="Durée de suspension : entre 1 et 365 jours")
        fin = datetime.now(timezone.utc) + timedelta(days=duree_jours)

    _verifier_droit_de_sanction(role, type_sanction, duree_jours)
    _verifier_cible(db, role, username)

    sanction = Sanction(
        username=username, type=type_sanction, motif=motif, jusqu_a=fin, par=acteur,
        examen_possible=1 if examen_possible else 0,
    )
    db.add(sanction)
    return sanction


def _supprimer_contenu(sig: Signalement, db: Session) -> bool:
    if sig.type_cible == "post":
        try:
            post_id = int(sig.cible_id)
        except ValueError:
            return False
        post = db.get(Post, post_id)
        if post is None:
            return False
        supprimer_post_et_documents_associes(db, post)
        return True
    if sig.type_cible == "commentaire":
        try:
            commentaire = db.get(PostCommentaire, int(sig.cible_id))
        except ValueError:
            return False
        if commentaire is None:
            return False
        db.delete(commentaire)
        return True
    return False


@router.post("/api/admin/signalements/{signalement_id}/traiter")
async def traiter_signalement(signalement_id: int, data: AdminTraiter, db: Session = Depends(get_db)):
    acteur, role = _acteur(data.session_token, db, "signalements")

    sig = db.get(Signalement, signalement_id)
    if sig is None:
        raise HTTPException(status_code=404, detail="Signalement introuvable")
    if sig.statut != "ouvert":
        raise HTTPException(status_code=400, detail="Ce signalement est déjà traité")
    if data.action not in ("ignorer", "supprimer", "suspendre", "bannir"):
        raise HTTPException(status_code=400, detail="Action invalide")
    note = (data.note or "").strip() or None

    if data.action == "supprimer" and sig.type_cible == "profil":
        raise HTTPException(
            status_code=400,
            detail="Un profil ne se supprime pas : suspends ou bannis le compte",
        )

    decision = data.action
    if data.action in ("suspendre", "bannir"):
        motif = f"Signalement n°{sig.id} ({sig.motif})" + (f" — {note}" if note else "")
        _creer_sanction(
            db, acteur, role, sig.cible_username,
            "suspension" if data.action == "suspendre" else "bannissement",
            data.duree_jours, motif, bool(data.examen_possible),
        )

    supprime = False
    if data.action == "supprimer" or (data.action in ("suspendre", "bannir") and data.supprimer_contenu):
        supprime = _supprimer_contenu(sig, db)
        if supprime and data.action != "supprimer":
            decision += "+suppression"

    # Tous les signalements ouverts sur le MÊME contenu sont réglés d'un coup.
    maintenant = datetime.now(timezone.utc)
    lies = db.query(Signalement).filter(
        Signalement.type_cible == sig.type_cible,
        Signalement.cible_id == sig.cible_id,
        Signalement.statut == "ouvert",
    ).all()
    for s in lies:
        s.statut = "traite"
        s.decision = decision
        s.note_admin = note
        s.traite_par = acteur
        s.traite_le = maintenant
    db.commit()

    return {"success": True, "traites": len(lies), "contenu_supprime": supprime}


# ------------------------------------------------------------------ registre des comptes

@router.post("/api/admin/utilisateurs")
async def chercher_utilisateurs(data: AdminRechercheUtilisateurs, db: Session = Depends(get_db)):
    _acteur(data.session_token, db, "utilisateurs")

    requete = db.query(CompteGrind).filter(CompteGrind.username != ADMIN_USERNAME)
    q = (data.q or "").strip()
    if q:
        requete = requete.filter(CompteGrind.username.like(f"%{q}%"))
    comptes = requete.order_by(CompteGrind.created_at.desc()).limit(50).all()

    resultat = []
    for c in comptes:
        sanction = sanction_active(db, c.username)
        resultat.append({
            "username": c.username,
            "created_at": _iso(c.created_at),
            "role": c.role if c.role in ROLES_EQUIPE else None,
            "certifie": bool(c.certifie),
            "nb_signalements": db.query(Signalement).filter(Signalement.cible_username == c.username).count(),
            "sanction": {
                "type": sanction.type,
                "motif": sanction.motif,
                "jusqu_a": _iso(sanction.jusqu_a),
            } if sanction else None,
        })
    return {"utilisateurs": resultat}


@router.post("/api/admin/comptes/supprimer")
async def supprimer_compte_definitivement(data: AdminSupprimerCompte, background_tasks: BackgroundTasks, db: Session = Depends(get_db)):
    """Suppression définitive réservée au compte administrateur officiel."""
    acteur, role = _acteur(data.session_token, db, "utilisateurs")
    if role != ROLE_ADMIN:
        raise HTTPException(status_code=403, detail="Seul l'administrateur GRIND peut supprimer définitivement un compte.")

    cible = (data.username or "").strip()
    confirmation = (data.confirmation_username or "").strip()
    if not cible:
        raise HTTPException(status_code=400, detail="Compte cible manquant.")
    if cible == ADMIN_USERNAME or cible == acteur:
        raise HTTPException(status_code=403, detail="Le compte administrateur officiel ne peut jamais être supprimé.")
    if confirmation != cible:
        raise HTTPException(status_code=400, detail="La confirmation doit correspondre exactement au nom du compte.")
    if db.get(CompteGrind, cible) is None:
        raise HTTPException(status_code=404, detail="Compte GRIND introuvable.")

    classes_supprimees = [row[0] for row in db.query(Classe.id).filter(Classe.createur_username == cible).all()]
    discussions_classes_supprimees = db.query(ClasseDiscussion.id).join(
        Classe, Classe.id == ClasseDiscussion.classe_id
    ).filter(Classe.createur_username == cible).all()
    discussions_a_transferer = db.query(ClasseDiscussion.id).filter(ClasseDiscussion.owner_username == cible).all()
    discussions_supprimees_ids = [row[0] for row in discussions_classes_supprimees]
    discussions_ids = list(dict.fromkeys(discussions_supprimees_ids + [row[0] for row in discussions_a_transferer]))
    try:
        urls_media = purger_compte(db, cible)
        db.commit()
    except Exception:
        db.rollback()
        raise HTTPException(status_code=500, detail="La suppression a échoué ; aucune modification partielle n'a été validée.")

    # Révoque les connexions actives après validation de la transaction.
    manager.disconnect_notif(cible)
    # Les canaux audio/WebRTC des classes supprimées sont fermés pour tous les participants.
    for classe_id in classes_supprimees:
        canal_id = -classe_id
        for membre, websocket in list(manager.session_connections.get(canal_id, {}).items()):
            try:
                await websocket.close(code=1008, reason="Classe supprimée par l'administration")
            except Exception:
                pass
            manager.disconnect_session(canal_id, membre)
    # Dans les classes conservées, seule la connexion du compte supprimé est révoquée.
    for classe_id, membres in list(manager.session_connections.items()):
        if cible in membres:
            manager.disconnect_session(classe_id, cible)
    for discussion_id in discussions_supprimees_ids:
        await manager.fermer_discussion(discussion_id)
    for discussion_id, membres in list(manager.discussion_connections.items()):
        if cible in membres:
            await manager.retirer_connexions_discussion(discussion_id, cible)

    # Les fichiers Cloudinary sont détruits seulement après validation SQL.
    # Une URL encore référencée par un autre compte est préservée.
    from models_proviseur import ProviseurCandidature
    urls_a_supprimer = []
    for url in dict.fromkeys(urls_media):
        if not url:
            continue
        encore_utilise = (
            db.query(Post.id).filter(or_(Post.media_url == url, Post.document_url == url, Post.medias_json.like(f"%{url}%"))).first()
            or db.query(PostCommentaire.id).filter(or_(PostCommentaire.media_url == url, PostCommentaire.document_url == url)).first()
            or db.query(LibraryDocument.id).filter(LibraryDocument.fichier_url == url).first()
            or db.query(ClasseDiscussionMessage.id).filter(ClasseDiscussionMessage.piece_url == url).first()
            or db.query(ClasseDiscussion.photo_url).filter(ClasseDiscussion.photo_url == url).first()
            or db.query(ProviseurCandidature.id).filter(ProviseurCandidature.logo_url == url).first()
            or db.query(Annonce.id).filter(or_(Annonce.media_url == url, Annonce.document_url == url)).first()
        )
        if not encore_utilise:
            urls_a_supprimer.append(url)
    from media import supprimer_assets_cloudinary
    if urls_a_supprimer:
        background_tasks.add_task(supprimer_assets_cloudinary, urls_a_supprimer)
    return {"success": True, "username": cible, "nettoyage_medias_programme": len(urls_a_supprimer)}


@router.post("/api/admin/sanctionner")
async def sanctionner(data: AdminSanctionner, db: Session = Depends(get_db)):
    acteur, role = _acteur(data.session_token, db, "utilisateurs")
    motif = data.motif.strip()
    if not motif:
        raise HTTPException(status_code=400, detail="Indique un motif")
    _creer_sanction(db, acteur, role, data.username, data.type, data.duree_jours, motif, bool(data.examen_possible))
    db.commit()
    return {"success": True}


@router.post("/api/admin/lever-sanction")
async def lever_sanction(data: AdminLever, db: Session = Depends(get_db)):
    _acteur(data.session_token, db, "lever_sanction")
    maintenant = datetime.now(timezone.utc)
    actives = db.query(Sanction).filter(
        Sanction.username == data.username,
        Sanction.levee_le.is_(None),
    ).all()
    for s in actives:
        s.levee_le = maintenant
    db.commit()
    return {"success": True, "levees": len(actives)}


# ------------------------------------------------------------------ équipe (admin uniquement)

@router.post("/api/admin/equipe")
async def lister_equipe(data: SessionRequest, db: Session = Depends(get_db)):
    _acteur(data.session_token, db, "equipe")
    membres = db.query(CompteGrind).filter(CompteGrind.role.in_(ROLES_EQUIPE)).order_by(CompteGrind.username).all()
    return {
        "equipe": [{"username": m.username, "role": m.role, "certifie": bool(m.certifie)} for m in membres]
    }


@router.post("/api/admin/equipe/nommer")
async def nommer_membre(data: AdminEquipeNommer, db: Session = Depends(get_db)):
    _, role_acteur = _acteur(data.session_token, db, "equipe")
    if data.role not in ROLES_EQUIPE:
        raise HTTPException(status_code=400, detail="Rôle invalide : choisis un rôle d’équipe autorisé.")
    if role_acteur != ROLE_ADMIN and data.role in ("associe", ROLE_ANNONCEUR, ROLE_SUPPRIMEUR):
        raise HTTPException(status_code=403, detail="Seul le compte officiel GRIND peut nommer un associé, un annonceur ou un responsable des retraits.")
    compte = db.get(CompteGrind, data.username.strip())
    if compte is None or compte.username == ADMIN_USERNAME:
        raise HTTPException(status_code=404, detail="Compte GRIND introuvable")
    if sanction_active(db, compte.username) is not None:
        raise HTTPException(status_code=400, detail="Ce compte est sanctionné : impossible de le nommer")
    compte.role = data.role
    db.commit()
    return {"success": True}


@router.post("/api/admin/equipe/retirer")
async def retirer_membre(data: AdminLever, db: Session = Depends(get_db)):
    _, role_acteur = _acteur(data.session_token, db, "equipe")
    compte = db.get(CompteGrind, data.username.strip())
    if compte is None or compte.role not in ROLES_EQUIPE:
        raise HTTPException(status_code=404, detail="Ce compte n'est pas dans l'équipe")
    if role_acteur != ROLE_ADMIN and compte.role in ("associe", ROLE_ANNONCEUR, ROLE_SUPPRIMEUR):
        raise HTTPException(status_code=403, detail="Seul le compte officiel GRIND peut retirer un associé, un annonceur ou un responsable des retraits.")
    compte.role = None
    db.commit()
    return {"success": True}


# ------------------------------------------------------------------ certification

@router.post("/api/admin/certifier")
async def certifier(data: AdminCertifier, db: Session = Depends(get_db)):
    _acteur(data.session_token, db, "certification")
    compte = db.get(CompteGrind, data.username.strip())
    if compte is None or compte.username == ADMIN_USERNAME:
        raise HTTPException(status_code=404, detail="Compte GRIND introuvable")
    compte.certifie = 1 if data.certifie else 0
    db.commit()
    return {"success": True, "certifie": bool(data.certifie)}


# ------------------------------------------------------------------ annonces (administration et annonceurs habilités)

@router.post("/api/admin/annonces/publier")
async def publier_annonce(data: AdminAnnoncePublier, db: Session = Depends(get_db)):
    username, role = _acteur(data.session_token, db, "annonces")
    if role not in (ROLE_ADMIN, ROLE_ASSOCIE, ROLE_ANNONCEUR):
        raise HTTPException(status_code=403, detail="La publication d’annonces est réservée à l’administration et aux annonceurs habilités.")
    if role != ROLE_ADMIN and (data.important or data.epinglee):
        raise HTTPException(status_code=403, detail="Seul l’administrateur peut définir une annonce comme importante ou épinglée.")
    titre = (data.titre or "").strip()
    contenu = (data.contenu or "").strip()
    if not (3 <= len(titre) <= 120):
        raise HTTPException(status_code=400, detail="Le titre doit faire entre 3 et 120 caractères")
    if len(contenu) > 3000:
        raise HTTPException(status_code=400, detail="Le texte ne peut pas dépasser 3 000 caractères")
    if not contenu and not data.media_url and not data.document_url:
        raise HTTPException(status_code=400, detail="Ajoute un texte, une photo, une vidéo ou un document.")
    if data.media_type not in (None, "image", "video"):
        raise HTTPException(status_code=400, detail="Type de média non pris en charge.")
    media_url = (data.media_url or "").strip() or None
    document_url = (data.document_url or "").strip() or None
    if media_url and (not media_url.startswith("https://res.cloudinary.com/") or "/grind_posts/" not in media_url or data.media_type not in ("image", "video")):
        raise HTTPException(status_code=400, detail="Le média doit provenir du stockage GRIND sécurisé et posséder un type valide.")
    if not media_url and data.media_type:
        raise HTTPException(status_code=400, detail="Un type de média est fourni sans fichier associé.")
    document_name = (data.document_name or "").strip() or None
    document_type = (data.document_type or "").strip() or None
    if document_url:
        if not document_url.startswith("https://res.cloudinary.com/") or "/grind_documents/" not in document_url:
            raise HTTPException(status_code=400, detail="Le document doit provenir de l'espace de stockage GRIND.")
        if document_type not in ("application/pdf", "application/vnd.openxmlformats-officedocument.wordprocessingml.document"):
            raise HTTPException(status_code=400, detail="Seuls les documents PDF et DOCX sont acceptés.")
        if not document_name or len(document_name) > 180:
            raise HTTPException(status_code=400, detail="Nom de document invalide.")
        extension = document_name.lower().rsplit(".", 1)[-1] if "." in document_name else ""
        extension_attendue = "pdf" if document_type == "application/pdf" else "docx"
        if extension != extension_attendue:
            raise HTTPException(status_code=400, detail="L'extension du document ne correspond pas à son type.")
    elif document_name or document_type:
        raise HTTPException(status_code=400, detail="Les métadonnées de document exigent un fichier associé.")
    annonce = Annonce(
        auteur_username=username, titre=titre, contenu=contenu,
        media_url=media_url, media_type=data.media_type,
        document_url=document_url, document_name=document_name,
        document_type=document_type, important=1 if data.important else 0,
        epinglee=1 if data.epinglee else 0,
    )
    db.add(annonce); db.commit(); db.refresh(annonce)
    payload = _serialiser_annonce(annonce, db)
    await manager.notifier_annonce(payload, exclure=username)
    await envoyer_push_a_tous(
        db, f"Annonce GRIND : {titre}", (contenu or "Une nouvelle annonce est disponible.")[:240],
        {"event_type": "annonce", "annonce_id": annonce.id, "important": annonce.important},
        exclure=username,
    )
    return {"success": True, "annonce": payload}


@router.post("/api/admin/annonces/supprimer")
async def supprimer_annonce(data: AdminAnnonceSupprimer, db: Session = Depends(get_db)):
    username, role = _acteur(data.session_token, db, "annonces")
    annonce = db.get(Annonce, data.annonce_id)
    if annonce is None:
        raise HTTPException(status_code=404, detail="Annonce introuvable")
    if role != ROLE_ADMIN and annonce.auteur_username != username:
        raise HTTPException(status_code=403, detail="Un annonceur peut uniquement retirer ses propres annonces.")
    db.delete(annonce)
    db.commit()
    return {"success": True}


# ------------------------------------------------------------------ blocage : « ne plus voir ses contenus »

@router.post("/api/moderation/bloquer")
async def bloquer(data: BlocageAction, db: Session = Depends(get_db)):
    username = _identite(data.session_token, db)
    cible = data.username.strip()
    if cible == username:
        raise HTTPException(status_code=400, detail="Tu ne peux pas te bloquer toi-même")
    if cible == ADMIN_USERNAME or db.get(CompteGrind, cible) is None:
        raise HTTPException(status_code=404, detail="Compte introuvable")
    deja = db.query(Blocage).filter(Blocage.bloqueur_username == username, Blocage.bloque_username == cible).first()
    if deja is None:
        db.add(Blocage(bloqueur_username=username, bloque_username=cible))
        db.commit()
    return {"success": True}


@router.post("/api/moderation/debloquer")
async def debloquer(data: BlocageAction, db: Session = Depends(get_db)):
    username = _identite(data.session_token, db)
    db.query(Blocage).filter(
        Blocage.bloqueur_username == username, Blocage.bloque_username == data.username.strip()
    ).delete()
    db.commit()
    return {"success": True}


@router.post("/api/moderation/bloques")
async def lister_bloques(data: SessionRequest, db: Session = Depends(get_db)):
    username = _identite(data.session_token, db)
    return {"bloques": sorted(bloques_par(db, username))}


# ------------------------------------------------------------------ examen d'une sanction (côté personne sanctionnée)

def _ip(request: Request) -> str:
    transmis = request.headers.get("x-forwarded-for", "")
    if transmis:
        return transmis.split(",")[0].strip()
    return request.client.host if request.client else "inconnue"


def _sanction_par_jeton(db: Session, username: str, jeton: str, request: Request) -> Sanction:
    """La personne sanctionnée n'a plus de session : elle se présente avec le jeton reçu à sa
    connexion. Il ne sert qu'à l'examen. Les essais ratés sont freinés comme pour les mots de passe."""
    ip = _ip(request)
    if trop_d_echecs(ip):
        raise HTTPException(status_code=429, detail="Trop de tentatives — réessaie dans quelques minutes")
    sanction = sanction_active(db, username)
    attendu = sanction.jeton_examen_hash if sanction else None
    donne = hashlib.sha256((jeton or "").encode()).hexdigest()
    if sanction is None or not attendu or not hmac.compare_digest(donne, attendu):
        noter_echec(ip)
        raise HTTPException(status_code=401, detail="Accès refusé — reconnecte-toi")
    return sanction


@router.post("/api/examen/etat")
async def examen_etat(data: ExamenEtat, request: Request, db: Session = Depends(get_db)):
    sanction = _sanction_par_jeton(db, data.username, data.jeton_examen, request)
    return detail_sanction(db, sanction)


@router.post("/api/examen/demander")
async def examen_demander(data: ExamenDemander, request: Request, db: Session = Depends(get_db)):
    sanction = _sanction_par_jeton(db, data.username, data.jeton_examen, request)
    if not sanction.examen_possible:
        raise HTTPException(status_code=403, detail="Aucun examen n'est possible pour cette décision")
    if db.query(Examen).filter(Examen.sanction_id == sanction.id).first() is not None:
        raise HTTPException(status_code=400, detail="Une demande d'examen a déjà été envoyée pour cette décision")
    message = (data.message or "").strip()
    if not (10 <= len(message) <= 1000):
        raise HTTPException(status_code=400, detail="Explique ta demande en 10 à 1000 caractères")
    db.add(Examen(sanction_id=sanction.id, username=sanction.username, message=message))
    db.commit()
    return detail_sanction(db, sanction)


# ------------------------------------------------------------------ examens (côté administration)

def _serialiser_examen(ex: Examen, db: Session) -> dict:
    sanction = db.get(Sanction, ex.sanction_id)
    return {
        "id": ex.id,
        "username": ex.username,
        "badge": badge_de(db, ex.username),
        "message": ex.message,
        "statut": ex.statut,
        "note_admin": ex.note_admin,
        "traite_par": ex.traite_par,
        "traite_le": _iso(ex.traite_le),
        "created_at": _iso(ex.created_at),
        "sanction": {
            "type": sanction.type,
            "motif": sanction.motif,
            "jusqu_a": _iso(sanction.jusqu_a),
            "par": sanction.par,
            "levee": sanction.levee_le is not None,
        } if sanction else None,
    }


@router.post("/api/admin/examens")
async def lister_examens(data: AdminExamens, db: Session = Depends(get_db)):
    _acteur(data.session_token, db, "examens")
    if data.statut not in ("en_attente", "traite", "tous"):
        raise HTTPException(status_code=400, detail="Statut invalide")
    requete = db.query(Examen)
    if data.statut == "en_attente":
        requete = requete.filter(Examen.statut == "en_attente")
    elif data.statut == "traite":
        requete = requete.filter(Examen.statut != "en_attente")
    examens = requete.order_by(Examen.created_at.desc()).limit(100).all()
    return {"examens": [_serialiser_examen(e, db) for e in examens]}


@router.post("/api/admin/examens/dossier")
async def dossier_examen(data: AdminExamenDossier, db: Session = Depends(get_db)):
    """Le dossier complet : tout ce que la personne a publié (comme le verraient les utilisateurs),
    ses commentaires, ses classes et les signalements dont elle a fait l'objet. Les contenus restent
    visibles ici même s'ils sont masqués pour les autres pendant la sanction."""
    _acteur(data.session_token, db, "examens")
    ex = db.get(Examen, data.examen_id)
    if ex is None:
        raise HTTPException(status_code=404, detail="Examen introuvable")

    posts = db.query(Post).filter(Post.auteur_username == ex.username).order_by(Post.created_at.desc()).limit(100).all()
    commentaires = (
        db.query(PostCommentaire).filter(PostCommentaire.username == ex.username)
        .order_by(PostCommentaire.created_at.desc()).limit(100).all()
    )
    classes = db.query(Classe).filter(Classe.createur_username == ex.username).order_by(Classe.created_at.desc()).all()
    signalements = (
        db.query(Signalement).filter(Signalement.cible_username == ex.username)
        .order_by(Signalement.created_at.desc()).limit(30).all()
    )
    return {
        "examen": _serialiser_examen(ex, db),
        "posts": [serialiser_post(p, db) for p in posts],
        "commentaires": [
            {"id": c.id, "post_id": c.post_id, "contenu": c.contenu, "created_at": _iso(c.created_at)}
            for c in commentaires
        ],
        "classes": [
            {
                "id": c.id,
                "nom": c.nom,
                "nb_membres": db.query(ClasseMembre).filter(ClasseMembre.classe_id == c.id).count(),
                "created_at": _iso(c.created_at),
            }
            for c in classes
        ],
        "signalements": [
            {
                "id": s.id, "type_cible": s.type_cible, "motif": s.motif, "details": s.details,
                "extrait": s.extrait, "statut": s.statut, "created_at": _iso(s.created_at),
            }
            for s in signalements
        ],
    }


@router.post("/api/admin/examens/traiter")
async def traiter_examen(data: AdminExamenTraiter, db: Session = Depends(get_db)):
    acteur, _ = _acteur(data.session_token, db, "examens")
    ex = db.get(Examen, data.examen_id)
    if ex is None:
        raise HTTPException(status_code=404, detail="Examen introuvable")
    if ex.statut != "en_attente":
        raise HTTPException(status_code=400, detail="Cet examen est déjà traité")
    if data.decision not in ("accepter", "refuser"):
        raise HTTPException(status_code=400, detail="Décision invalide")

    sanction = db.get(Sanction, ex.sanction_id)
    maintenant = datetime.now(timezone.utc)
    if data.decision == "accepter":
        # La sanction est levée : contenus et classes, qui n'avaient été que masqués, réapparaissent.
        if sanction is not None and sanction.levee_le is None:
            sanction.levee_le = maintenant
        ex.statut = "accepte"
    else:
        # Décision définitive : plus aucun examen possible pour cette sanction.
        if sanction is not None:
            sanction.examen_possible = 0
        ex.statut = "refuse"
    ex.note_admin = (data.note or "").strip() or None
    ex.traite_par = acteur
    ex.traite_le = maintenant
    db.commit()
    return {"success": True, "statut": ex.statut}


# ------------------------------------------------------------------ suppression encadrée (comptes déjà sanctionnés)

@router.post("/api/admin/suppression/comptes")
async def lister_comptes_sanctionnes(data: AdminRechercheUtilisateurs, db: Session = Depends(get_db)):
    _acteur(data.session_token, db, "suppression")
    noms_sanctionnes = usernames_sanctionnes(db)
    if not noms_sanctionnes:
        return {"utilisateurs": []}
    requete = db.query(CompteGrind).filter(
        CompteGrind.username != ADMIN_USERNAME,
        CompteGrind.username.in_(noms_sanctionnes),
    )
    q = (data.q or "").strip()
    if q:
        requete = requete.filter(CompteGrind.username.like(f"%{q}%"))
    comptes = requete.order_by(CompteGrind.created_at.desc()).limit(100).all()
    resultat = []
    for compte in comptes:
        if role_de(db, compte.username) is not None:
            continue
        sanction = sanction_active(db, compte.username)
        if sanction is None:
            continue
        resultat.append({
            "username": compte.username,
            "created_at": _iso(compte.created_at),
            "sanction": {
                "type": sanction.type,
                "motif": sanction.motif,
                "jusqu_a": _iso(sanction.jusqu_a),
            },
            "nb_publications": db.query(Post).filter(Post.auteur_username == compte.username).count(),
            "nb_commentaires": db.query(PostCommentaire).filter(PostCommentaire.username == compte.username).count(),
            "nb_classes": db.query(Classe).filter(Classe.createur_username == compte.username).count(),
        })
    return {"utilisateurs": resultat}


@router.post("/api/admin/suppression/dossier")
async def dossier_suppression(data: AdminDossierSuppression, db: Session = Depends(get_db)):
    _, role = _acteur(data.session_token, db, "suppression")
    cible = (data.username or "").strip()
    compte = db.get(CompteGrind, cible)
    if compte is None or cible == ADMIN_USERNAME:
        raise HTTPException(status_code=404, detail="Compte introuvable")
    _exiger_compte_sanctionne(db, role, cible)
    posts = db.query(Post).filter(Post.auteur_username == cible).order_by(Post.created_at.desc()).limit(100).all()
    commentaires = db.query(PostCommentaire).filter(PostCommentaire.username == cible).order_by(PostCommentaire.created_at.desc()).limit(100).all()
    classes = db.query(Classe).filter(Classe.createur_username == cible).order_by(Classe.created_at.desc()).all()
    return {
        "username": cible,
        "sanction_active": True,
        "posts": [serialiser_post(post, db) for post in posts],
        "commentaires": [
            {"id": commentaire.id, "post_id": commentaire.post_id, "contenu": commentaire.contenu, "created_at": _iso(commentaire.created_at)}
            for commentaire in commentaires
        ],
        "classes": [
            {
                "id": classe.id,
                "nom": classe.nom,
                "nb_membres": db.query(ClasseMembre).filter(ClasseMembre.classe_id == classe.id).count(),
                "created_at": _iso(classe.created_at),
            }
            for classe in classes
        ],
    }


# ------------------------------------------------------------------ nettoyage d'un dossier

def _supprimer_post(db: Session, post_id: int) -> bool:
    post = db.get(Post, post_id)
    if post is None:
        return False
    supprimer_post_et_documents_associes(db, post)
    return True


def _exiger_compte_sanctionne(db: Session, acteur_role: str, username: str):
    """Garde-fou : on ne vide un compte que s'il est déjà sous sanction."""
    _verifier_cible(db, acteur_role, username)
    if sanction_active(db, username) is None:
        raise HTTPException(status_code=400, detail="Ce compte n'est pas sanctionné")


@router.post("/api/admin/contenu/supprimer")
async def supprimer_contenu_admin(data: AdminSupprimerContenu, db: Session = Depends(get_db)):
    _, role = _acteur(data.session_token, db, "suppression")
    try:
        identifiant = int(data.cible_id)
    except ValueError:
        raise HTTPException(status_code=400, detail="Identifiant invalide")
    if data.type_cible == "post":
        post = db.get(Post, identifiant)
        if post is None:
            raise HTTPException(status_code=404, detail="Contenu introuvable")
        if role == ROLE_SUPPRIMEUR:
            _exiger_compte_sanctionne(db, role, post.auteur_username)
        ok = _supprimer_post(db, identifiant)
    elif data.type_cible == "commentaire":
        commentaire = db.get(PostCommentaire, identifiant)
        if commentaire is None:
            raise HTTPException(status_code=404, detail="Contenu introuvable")
        if role == ROLE_SUPPRIMEUR:
            _exiger_compte_sanctionne(db, role, commentaire.username)
        db.delete(commentaire)
        ok = True
    else:
        raise HTTPException(status_code=400, detail="Type de contenu invalide")
    if not ok:
        raise HTTPException(status_code=404, detail="Contenu introuvable")
    db.commit()
    return {"success": True}


@router.post("/api/admin/contenu/tout-supprimer")
async def tout_supprimer(data: AdminToutSupprimer, db: Session = Depends(get_db)):
    _, role = _acteur(data.session_token, db, "suppression")
    _exiger_compte_sanctionne(db, role, data.username)
    ids = [p.id for p in db.query(Post).filter(Post.auteur_username == data.username).all()]
    for post_id in ids:
        _supprimer_post(db, post_id)
    nb_commentaires = db.query(PostCommentaire).filter(PostCommentaire.username == data.username).delete()
    db.commit()
    return {"success": True, "posts": len(ids), "commentaires": nb_commentaires}


@router.post("/api/admin/classe/supprimer")
async def supprimer_classe_admin(data: AdminSupprimerClasse, db: Session = Depends(get_db)):
    _, role = _acteur(data.session_token, db, "suppression")
    classe = db.get(Classe, data.classe_id)
    if classe is None:
        raise HTTPException(status_code=404, detail="Classe introuvable")
    _exiger_compte_sanctionne(db, role, classe.createur_username)

    # Réutilise le cycle complet de suppression d'une classe : fermer son salon,
    # retirer les notifications et enfants du salon, puis les feuilles/tableaux.
    # Une simple suppression de la ligne Classe laisserait des relations actives.
    discussion = db.query(ClasseDiscussion).filter_by(classe_id=classe.id).first()
    if discussion is not None:
        await manager.fermer_discussion(discussion.id)
        db.query(NotificationGrind).filter_by(
            classe_id=classe.id,
            resource_type="classe_discussion_message",
        ).delete(synchronize_session=False)
        message_ids = [row[0] for row in db.query(ClasseDiscussionMessage.id).filter_by(
            discussion_id=discussion.id
        ).all()]
        if message_ids:
            db.query(ClasseDiscussionMention).filter(
                ClasseDiscussionMention.message_id.in_(message_ids)
            ).delete(synchronize_session=False)
        db.query(ClasseDiscussionMessage).filter_by(
            discussion_id=discussion.id
        ).delete(synchronize_session=False)
        db.query(ClasseDiscussionMembre).filter_by(
            discussion_id=discussion.id
        ).delete(synchronize_session=False)
        db.delete(discussion)

    db.query(ClasseFeuillePermission).filter_by(classe_id=classe.id).delete(synchronize_session=False)
    db.query(ClasseFeuille).filter_by(classe_id=classe.id).delete(synchronize_session=False)
    db.query(ClasseTableau).filter_by(classe_id=classe.id).delete(synchronize_session=False)
    db.query(ClasseMembre).filter_by(classe_id=classe.id).delete(synchronize_session=False)
    db.delete(classe)
    db.commit()
    return {"success": True}
