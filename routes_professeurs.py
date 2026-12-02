"""Professeurs, invitations de classe et image partagée de la salle.

Les droits sont décidés ici côté serveur : la recherche de professeurs est
publique aux comptes connectés, mais seule la personne autorisée à gérer la
classe peut envoyer une invitation ou modifier ses ressources.
"""
from datetime import datetime, timedelta, timezone
import json
from urllib.parse import urlparse

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy import func, or_
from sqlalchemy.orm import Session

from auth_grind import verifier_session
from database import get_db
from discussion_service import assurer_discussion
from models import (
    Classe, ClasseMembre, CompteGrind, InvitationClasse,
    NotificationGrind,
)
from moderation import sanction_active
from classe_salle_service import (
    MAX_MEMBRES_CLASSE, assurer_prof_et_sieges, prochain_siege, professeur_designe,
)
from push_notifications import envoyer_notifications_push
from ws_manager import manager

router = APIRouter()


# ------------------------------------------------------------- utilitaires

def _identite(token: str, db: Session) -> str:
    username = verifier_session(token, db)
    if not username:
        raise HTTPException(status_code=401, detail="Session GRIND invalide ou expirée.")
    return username


def _nom_compte(compte: CompteGrind | None) -> str:
    if not compte:
        return "Utilisateur GRIND"
    return " ".join(x for x in [compte.prenom, compte.nom] if x).strip() or compte.username


def _matieres_prof(compte: CompteGrind) -> list[str]:
    try:
        value = json.loads(compte.professeur_matieres or "[]")
    except (TypeError, ValueError):
        value = []
    return value if isinstance(value, list) else []


def _classe(classe_id: int, db: Session, verrouiller: bool = False) -> Classe:
    q = db.query(Classe).filter(Classe.id == classe_id)
    if verrouiller:
        q = q.with_for_update()
    classe = q.first()
    if classe is None:
        raise HTTPException(status_code=404, detail="Classe introuvable.")
    if sanction_active(db, classe.createur_username) is not None:
        raise HTTPException(status_code=403, detail="Cette classe est temporairement suspendue.")
    return classe


def _est_gestionnaire(username: str, classe: Classe) -> bool:
    return username == classe.createur_username or username == professeur_designe(classe)


def _notifier(db: Session, *, destinataire: str, acteur: str, type_: str,
              classe: Classe, invitation: InvitationClasse, extrait: str):
    ligne = NotificationGrind(
        destinataire_username=destinataire,
        acteur_username=acteur,
        type=type_,
        resource_type="classe_invitation",
        resource_id=invitation.id,
        classe_id=classe.id,
        extrait=(extrait or classe.nom)[:240],
    )
    db.add(ligne)
    return ligne


async def _diffuser_notification(db: Session, ligne: NotificationGrind, classe: Classe):
    db.refresh(ligne)
    acteur = db.get(CompteGrind, ligne.acteur_username)
    payload = {
        "type": "persistante",
        "id": f"notification-{ligne.id}",
        "notificationId": ligne.id,
        "eventType": ligne.type,
        "acteur": ligne.acteur_username,
        "acteur_nom": _nom_compte(acteur),
        "resource_type": ligne.resource_type,
        "resource_id": ligne.resource_id,
        "classe_id": classe.id,
        "classe_nom": classe.nom,
        "extrait": ligne.extrait,
        "lu": False,
    }
    await manager.notifier_utilisateur(ligne.destinataire_username, payload)
    try:
        await envoyer_notifications_push(db, [ligne])
    except Exception:
        # Les push sont best-effort ; l'invitation persistante reste disponible.
        pass


def _ajouter_membre(db: Session, classe: Classe, username: str, role: str):
    # Une ancienne invitation de membre peut être acceptée après l'affectation
    # de ce même compte comme professeur : ne jamais rétrograder l'enseignant.
    if username == professeur_designe(classe):
        role = "prof"
    membre = db.query(ClasseMembre).filter_by(classe_id=classe.id, username=username).first()
    if membre:
        membre.role = role
        if role == "prof":
            membre.siege_index = None
        return membre
    count = db.query(ClasseMembre.id).filter_by(classe_id=classe.id).count()
    if count >= MAX_MEMBRES_CLASSE:
        raise HTTPException(status_code=409, detail="Cette classe a atteint sa limite de 200 membres.")
    assurer_prof_et_sieges(db, classe)
    seat = None if role == "prof" else prochain_siege(db, classe.id)
    membre = ClasseMembre(classe_id=classe.id, username=username, role=role, siege_index=seat)
    db.add(membre)
    db.flush()
    assurer_discussion(db, classe)
    return membre


# ------------------------------------------------------------- répertoire professeur

@router.get("/api/professeurs/recherche")
async def rechercher_professeurs(
    session_token: str, q: str = "", matiere: str = "", db: Session = Depends(get_db),
):
    _identite(session_token, db)
    query = db.query(CompteGrind).filter(CompteGrind.type_compte == "professeur")
    terme = " ".join((q or "").split()).strip()[:64]
    sujet = " ".join((matiere or "").split()).strip()[:64]
    if terme:
        like = f"%{terme}%"
        query = query.filter(or_(
            CompteGrind.username.ilike(like),
            CompteGrind.prenom.ilike(like),
            CompteGrind.nom.ilike(like),
        ))
    if sujet:
        # Les matières sont stockées en JSON privé. Le filtre SQL évite de
        # tronquer le répertoire avant d'appliquer le filtre demandé.
        query = query.filter(CompteGrind.professeur_matieres.ilike(f"%{sujet}%"))
    lignes = query.order_by(CompteGrind.username.asc()).all()
    rows = []
    for compte in lignes:
        matieres = _matieres_prof(compte)
        rows.append({
            "username": compte.username,
            "nom": _nom_compte(compte),
            "matieres": matieres,
        })
    return {"professeurs": rows}


@router.get("/api/classes/{classe_id}/utilisateurs/recherche")
async def rechercher_utilisateurs_classe(
    classe_id: int, session_token: str, q: str = "", db: Session = Depends(get_db),
):
    """Répertoire de comptes visible uniquement par les gestionnaires de la classe."""
    username = _identite(session_token, db)
    classe = _classe(classe_id, db)
    if not _est_gestionnaire(username, classe):
        raise HTTPException(status_code=403, detail="Tu ne peux pas rechercher des invités pour cette classe.")

    terme = " ".join((q or "").split()).strip().lstrip("@")[:64]
    query = db.query(CompteGrind).filter(
        or_(
            CompteGrind.type_compte.is_(None),
            CompteGrind.type_compte.in_(("eleve", "professeur")),
        ),
        func.lower(CompteGrind.username) != username.lower(),
    )
    if terme:
        # Chaque partie d'un nom complet peut correspondre au prénom, au nom
        # ou au nom de profil, sans obliger l'utilisateur à connaître le format.
        for mot in terme.split():
            like = f"%{mot}%"
            query = query.filter(or_(
                CompteGrind.username.ilike(like),
                CompteGrind.prenom.ilike(like),
                CompteGrind.nom.ilike(like),
            ))

    candidats = query.order_by(CompteGrind.username.asc()).limit(30).all()
    membres = {
        ligne[0] for ligne in db.query(ClasseMembre.username)
        .filter_by(classe_id=classe.id).all()
    }
    invitations = {
        ligne.invite_username: ligne
        for ligne in db.query(InvitationClasse).filter_by(
            classe_id=classe.id, statut="en_attente",
        ).all()
    }

    utilisateurs = []
    for compte in candidats:
        invitation = invitations.get(compte.username)
        est_membre = compte.username in membres
        utilisateurs.append({
            "username": compte.username,
            "nom": _nom_compte(compte),
            "type_compte": getattr(compte, "type_compte", None) or "eleve",
            "statut": "deja_membre" if est_membre else ("deja_invite" if invitation else "disponible"),
            "invitation_id": invitation.id if invitation and not est_membre else None,
            "invitation_type": invitation.type if invitation and not est_membre else None,
            "matieres": _matieres_prof(compte) if getattr(compte, "type_compte", None) == "professeur" else [],
        })
    return {"utilisateurs": utilisateurs}


# ------------------------------------------------------------- invitations

@router.post("/api/classes/{classe_id}/professeur/inviter")
async def inviter_professeur(classe_id: int, data: dict, db: Session = Depends(get_db)):
    username = _identite(data.get("session_token", ""), db)
    classe = _classe(classe_id, db, verrouiller=True)
    if username != classe.createur_username:
        raise HTTPException(status_code=403, detail="Seul le propriétaire de la classe peut inviter un professeur.")
    cible = (data.get("username") or "").strip().lstrip("@").lower()
    if not cible or cible == username.lower():
        raise HTTPException(status_code=400, detail="Choisis un autre compte professeur.")
    compte = db.query(CompteGrind).filter(func.lower(CompteGrind.username) == cible).first()
    if compte is None or compte.type_compte != "professeur":
        raise HTTPException(status_code=404, detail="Ce compte professeur est introuvable.")
    assigne = professeur_designe(classe)
    if assigne:
        raise HTTPException(status_code=409, detail="Un professeur est déjà affecté à cette classe.")
    pending = db.query(InvitationClasse).filter_by(
        classe_id=classe.id, type="professeur", statut="en_attente"
    ).with_for_update().first()
    if pending:
        if pending.invite_username == compte.username:
            return {"success": True, "invitation_id": pending.id, "deja_envoyee": True}
        raise HTTPException(status_code=409, detail="Une invitation professeur est déjà en attente.")
    membre = db.query(ClasseMembre.id).filter_by(classe_id=classe.id, username=compte.username).first()
    if membre:
        raise HTTPException(status_code=409, detail="Ce professeur est déjà membre de la classe.")
    invitation = InvitationClasse(
        classe_id=classe.id, invitant_username=username,
        invite_username=compte.username, type="professeur", statut="en_attente",
    )
    db.add(invitation)
    db.flush()
    ligne = _notifier(
        db, destinataire=compte.username, acteur=username,
        type_="invitation_professeur", classe=classe, invitation=invitation,
        extrait=f"Invitation comme professeur · {classe.nom}",
    )
    db.commit()
    await _diffuser_notification(db, ligne, classe)
    return {"success": True, "invitation_id": invitation.id, "destinataire": compte.username}


@router.post("/api/classes/{classe_id}/invitations")
async def inviter_membres_classe(classe_id: int, data: dict, db: Session = Depends(get_db)):
    username = _identite(data.get("session_token", ""), db)
    classe = _classe(classe_id, db, verrouiller=True)
    if not _est_gestionnaire(username, classe):
        raise HTTPException(status_code=403, detail="Seul le propriétaire ou le professeur affecté peut inviter des membres.")
    cibles = data.get("usernames")
    if not isinstance(cibles, list):
        cibles = [data.get("username")]
    nettoyes = list(dict.fromkeys(
        str(x or "").strip().lstrip("@").lower() for x in cibles
        if str(x or "").strip()
    ))[:30]
    if not nettoyes:
        raise HTTPException(status_code=400, detail="Sélectionne au moins un compte.")
    resultat, notifications = [], []
    for cible in nettoyes:
        if cible == username.lower():
            continue
        compte = db.query(CompteGrind).filter(func.lower(CompteGrind.username) == cible).first()
        if compte is None:
            resultat.append({"username": cible, "status": "introuvable"})
            continue
        membre = db.query(ClasseMembre.id).filter_by(classe_id=classe.id, username=compte.username).first()
        if membre:
            resultat.append({"username": compte.username, "status": "deja_membre"})
            continue
        existante = db.query(InvitationClasse).filter_by(
            classe_id=classe.id, invite_username=compte.username,
            type="membre", statut="en_attente",
        ).first()
        if existante:
            resultat.append({"username": compte.username, "status": "deja_invite"})
            continue
        invitation = InvitationClasse(
            classe_id=classe.id, invitant_username=username,
            invite_username=compte.username, type="membre", statut="en_attente",
        )
        db.add(invitation)
        db.flush()
        notifications.append(_notifier(
            db, destinataire=compte.username, acteur=username,
            type_="invitation_classe", classe=classe, invitation=invitation,
            extrait=f"Invitation à rejoindre · {classe.nom}",
        ))
        resultat.append({"username": compte.username, "status": "envoyee", "invitation_id": invitation.id})
    db.commit()
    for ligne in notifications:
        await _diffuser_notification(db, ligne, classe)
    return {"success": True, "resultats": resultat}


@router.get("/api/classes/{classe_id}/invitations/emises")
async def lister_invitations_emises(classe_id: int, session_token: str, db: Session = Depends(get_db)):
    username = _identite(session_token, db)
    classe = _classe(classe_id, db)
    if not _est_gestionnaire(username, classe):
        raise HTTPException(status_code=403, detail="Tu ne peux pas consulter les invitations de cette classe.")
    lignes = db.query(InvitationClasse).filter_by(
        classe_id=classe_id, statut="en_attente"
    ).order_by(InvitationClasse.created_at.desc()).limit(60).all()
    comptes = {c.username: c for c in db.query(CompteGrind).filter(
        CompteGrind.username.in_([x.invite_username for x in lignes])
    ).all()} if lignes else {}
    return {"invitations": [{
        "id": x.id, "type": x.type, "username": x.invite_username,
        "nom": _nom_compte(comptes.get(x.invite_username)),
        "statut": x.statut,
    } for x in lignes]}


@router.get("/api/classes/invitations/recues")
async def lister_invitations_recues(session_token: str, db: Session = Depends(get_db)):
    username = _identite(session_token, db)
    lignes = db.query(InvitationClasse).filter_by(
        invite_username=username, statut="en_attente"
    ).order_by(InvitationClasse.created_at.desc()).limit(50).all()
    classes = {c.id: c for c in db.query(Classe).filter(Classe.id.in_([x.classe_id for x in lignes])).all()} if lignes else {}
    comptes = {c.username: c for c in db.query(CompteGrind).filter(
        CompteGrind.username.in_([x.invitant_username for x in lignes])
    ).all()} if lignes else {}
    return {"invitations": [{
        "id": x.id, "type": x.type, "statut": x.statut,
        "classe_id": x.classe_id, "classe_nom": classes[x.classe_id].nom if x.classe_id in classes else "Classe indisponible",
        "invitant_username": x.invitant_username,
        "invitant_nom": _nom_compte(comptes.get(x.invitant_username)),
        "created_at": x.created_at.isoformat() if x.created_at else None,
    } for x in lignes]}


@router.post("/api/classes/invitations/{invitation_id}/repondre")
async def repondre_invitation_classe(invitation_id: int, data: dict, db: Session = Depends(get_db)):
    username = _identite(data.get("session_token", ""), db)
    action = (data.get("action") or "").strip().lower()
    if action not in {"accepter", "refuser"}:
        raise HTTPException(status_code=400, detail="Réponse invalide.")
    invitation = db.query(InvitationClasse).filter_by(
        id=invitation_id, invite_username=username
    ).with_for_update().first()
    if invitation is None:
        raise HTTPException(status_code=404, detail="Invitation introuvable.")
    if invitation.statut != "en_attente":
        raise HTTPException(status_code=409, detail="Cette invitation a déjà reçu une réponse.")
    classe = _classe(invitation.classe_id, db, verrouiller=True)
    if action == "refuser":
        invitation.statut = "refusee"
        db.commit()
        acteur = db.get(CompteGrind, username)
        proprietaire = classe.createur_username
        ligne = NotificationGrind(
            destinataire_username=proprietaire, acteur_username=username,
            type="invitation_refusee", resource_type="classe_invitation",
            resource_id=invitation.id, classe_id=classe.id,
            extrait=f"Invitation refusée · {classe.nom}",
        )
        db.add(ligne)
        db.commit()
        await _diffuser_notification(db, ligne, classe)
        return {"success": True, "statut": "refusee"}

    if invitation.type == "professeur":
        if professeur_designe(classe):
            raise HTTPException(status_code=409, detail="Un professeur a déjà été affecté à cette classe.")
        compte = db.get(CompteGrind, username)
        if compte is None or compte.type_compte != "professeur":
            raise HTTPException(status_code=403, detail="Seul un compte professeur peut accepter ce rôle.")
        # L'ancien responsable reste propriétaire, mais le professeur accepté
        # reçoit le rôle pédagogique et le siège du bureau.
        ancien_prof = classe.prof_username or classe.createur_username
        ancien_membre = db.query(ClasseMembre).filter_by(
            classe_id=classe.id, username=ancien_prof
        ).first()
        if ancien_membre is not None and ancien_prof != username:
            ancien_membre.role = "membre"
            ancien_membre.siege_index = prochain_siege(db, classe.id)
        _ajouter_membre(db, classe, username, "prof")
        classe.enseignant_assigne_username = username
        classe.prof_username = username
        assurer_prof_et_sieges(db, classe)
    else:
        _ajouter_membre(db, classe, username, "membre")
    invitation.statut = "acceptee"
    invitation.updated_at = datetime.now(timezone.utc)
    discussion = assurer_discussion(db, classe)
    notif = NotificationGrind(
        destinataire_username=classe.createur_username,
        acteur_username=username,
        type="invitation_acceptee",
        resource_type="classe_invitation", resource_id=invitation.id,
        classe_id=classe.id, extrait=f"Invitation acceptée · {classe.nom}",
    )
    db.add(notif)
    db.commit()
    await manager.diffuser_discussion(discussion.id, {
        "type": "member_joined", "username": username,
        "nom": _nom_compte(db.get(CompteGrind, username)),
    })
    await _diffuser_notification(db, notif, classe)
    return {"success": True, "statut": "acceptee", "classe_id": classe.id, "nom": classe.nom}


@router.post("/api/classes/invitations/{invitation_id}/annuler")
async def annuler_invitation_classe(invitation_id: int, data: dict, db: Session = Depends(get_db)):
    username = _identite(data.get("session_token", ""), db)
    invitation = db.query(InvitationClasse).filter_by(id=invitation_id).with_for_update().first()
    if invitation is None:
        raise HTTPException(status_code=404, detail="Invitation introuvable.")
    classe = _classe(invitation.classe_id, db, verrouiller=True)
    # Le propriétaire peut gérer toutes les invitations de sa classe ;
    # le professeur affecté peut annuler celles qu'il a lui-même envoyées.
    if invitation.invitant_username != username and classe.createur_username != username:
        raise HTTPException(status_code=403, detail="Seul l'invitant ou le propriétaire peut annuler cette invitation.")
    if invitation.statut != "en_attente":
        raise HTTPException(status_code=409, detail="Cette invitation ne peut plus être annulée.")
    invitation.statut = "annulee"
    invitation.updated_at = datetime.now(timezone.utc)
    db.commit()
    return {"success": True, "statut": "annulee"}


@router.post("/api/classes/{classe_id}/professeur/retirer")
async def retirer_professeur_classe(classe_id: int, data: dict, db: Session = Depends(get_db)):
    username = _identite(data.get("session_token", ""), db)
    classe = _classe(classe_id, db, verrouiller=True)
    if username != classe.createur_username:
        raise HTTPException(status_code=403, detail="Seul le propriétaire peut retirer le professeur affecté.")
    ancien = professeur_designe(classe)
    if not ancien:
        return {"success": True, "deja_sans_professeur": True}
    membre = db.query(ClasseMembre).filter_by(classe_id=classe.id, username=ancien).first()
    if membre:
        membre.role = "membre"
        membre.siege_index = prochain_siege(db, classe.id)
    classe.enseignant_assigne_username = None
    classe.prof_username = classe.createur_username
    assurer_prof_et_sieges(db, classe)
    invitations = db.query(InvitationClasse).filter_by(
        classe_id=classe.id, type="professeur", statut="en_attente"
    ).all()
    for ligne in invitations:
        ligne.statut = "annulee"
    db.commit()
    await manager.relay(-classe.id, username, {
        "type": "prof-change", "nouveau_prof": classe.createur_username,
        "ancien_prof": ancien, "owner_username": classe.createur_username,
    })
    return {"success": True, "professeur_retire": ancien}


# ------------------------------------------------------------- image de salle

@router.post("/api/classes/{classe_id}/image")
async def modifier_image_classe(classe_id: int, data: dict, db: Session = Depends(get_db)):
    username = _identite(data.get("session_token", ""), db)
    classe = _classe(classe_id, db, verrouiller=True)
    membre = db.query(ClasseMembre.id).filter_by(classe_id=classe_id, username=username).first()
    if not membre:
        raise HTTPException(status_code=403, detail="Tu ne fais pas partie de cette classe.")
    professeur = professeur_designe(classe)
    # Sans professeur affecté, chaque membre peut proposer une nouvelle image
    # avec un délai partagé de cinq minutes. Une fois affecté, seul ce professeur
    # peut la remplacer (le propriétaire n'a pas de passe-droit).
    autorise = (username == professeur) if professeur else bool(membre)
    if not autorise:
        raise HTTPException(status_code=403, detail="Seul le professeur affecté peut modifier l'image de la classe.")
    url = str(data.get("image_url") or "").strip()
    parsed = urlparse(url)
    if (len(url) > 512 or parsed.scheme != "https" or parsed.hostname != "res.cloudinary.com"
            or "/image/upload/" not in parsed.path
            or "/grind_discussion_media/" not in parsed.path):
        raise HTTPException(status_code=400, detail="Image invalide : utilise une image GRIND hébergée sur Cloudinary.")
    from media_assets import verifier_proprietaire_media
    asset = verifier_proprietaire_media(db, username=username, url=url)
    if asset.resource_type != "image" or not str(asset.public_id).startswith("grind_discussion_media/"):
        raise HTTPException(status_code=400, detail="Le fichier choisi n'est pas une image de classe valide.")
    maintenant = datetime.now(timezone.utc)
    derniere = classe.image_updated_at
    if derniere and derniere.tzinfo is None:
        derniere = derniere.replace(tzinfo=timezone.utc)
    if not professeur and derniere and maintenant - derniere < timedelta(minutes=5):
        attente = max(1, 300 - int((maintenant - derniere).total_seconds()))
        raise HTTPException(status_code=429, detail=f"Attends {attente} secondes avant de changer l'image.")
    classe.image_url = url
    classe.image_updated_at = maintenant
    db.commit()
    await manager.relay(-classe.id, username, {
        "type": "class-image-update", "classe_id": classe.id, "image_url": url,
        "image_updated_at": maintenant.isoformat(),
    })
    return {"success": True, "image_url": url, "image_updated_at": maintenant.isoformat()}


@router.get("/api/classes/{classe_id}/image")
async def lire_image_classe(classe_id: int, session_token: str, db: Session = Depends(get_db)):
    username = _identite(session_token, db)
    classe = _classe(classe_id, db)
    membre = db.query(ClasseMembre.id).filter_by(classe_id=classe_id, username=username).first()
    if not membre:
        raise HTTPException(status_code=403, detail="Tu ne fais pas partie de cette classe.")
    return {"classe_id": classe.id, "image_url": classe.image_url,
            "image_updated_at": classe.image_updated_at.isoformat() if classe.image_updated_at else None}
