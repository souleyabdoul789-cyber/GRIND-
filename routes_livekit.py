"""
routes_livekit.py — jetons d'accès pour la vraie salle audio à N personnes.

Notre WebRTC fait main (étape précédente) ne marchait bien qu'à deux —
au-delà, il faudrait que chacun ouvre une connexion séparée vers tous
les autres, ingérable sur un téléphone. LiveKit joue le rôle de relais
central (SFU) : chacun n'ouvre qu'UNE connexion, vers leur serveur, qui
redistribue à tout le monde dans la salle — jusqu'à 10 personnes sans
souci chez nous.

Le principe reste le même que Cloudinary/TURN : le secret ne sort
jamais d'ici, le client reçoit juste un jeton signé, à durée limitée,
qui ne donne accès qu'à LA classe dont il est membre.
"""

import os
import re
import time
import jwt
import httpx
from urllib.parse import urlsplit
from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel
from sqlalchemy.orm import Session

from database import get_db
from auth_grind import verifier_session
from models import ClasseMembre, Classe
from moderation import sanction_active
from ws_manager import manager
from classe_salle_service import professeur_de_service

router = APIRouter()

LIVEKIT_API_KEY = os.getenv("LIVEKIT_API_KEY")
LIVEKIT_API_SECRET = os.getenv("LIVEKIT_API_SECRET")
LIVEKIT_URL = os.getenv("LIVEKIT_URL")

DUREE_JETON_SECONDES = 600  # 10 min : limite l’usage d’un ancien jeton après changement de droits
MAX_PARTICIPANTS_VOCAL = 10
VERSION_SALLE_VOCALE = "v2"  # nouveau nom pour appliquer RoomConfiguration aux salles créées auparavant


def _livekit_websocket_url() -> str:
    """Retourne une URL ws(s) utilisable directement par Room.connect."""
    url = (LIVEKIT_URL or "").strip().rstrip("/")
    if not url:
        raise HTTPException(status_code=503, detail="Adresse du serveur audio absente")
    if url.startswith("https://"):
        return "wss://" + url[len("https://"):]
    if url.startswith("http://"):
        return "ws://" + url[len("http://"):]
    if url.startswith(("wss://", "ws://")):
        return url
    if "://" not in url:
        return "wss://" + url
    raise HTTPException(status_code=503, detail="Adresse du serveur audio invalide")


def _livekit_http_base() -> str:
    """Convertit l'URL LiveKit en HTTP(S) pour les appels Twirp serveur."""
    url = _livekit_websocket_url()
    if url.startswith("wss://"):
        return "https://" + url[len("wss://"):]
    if url.startswith("ws://"):
        return "http://" + url[len("ws://"):]
    raise HTTPException(status_code=503, detail="Adresse du serveur audio invalide")


def nom_salle_vocale_classe(classe_id: int) -> str:
    return f"classe-{classe_id}-vocal-{VERSION_SALLE_VOCALE}"


class LiveKitTokenRequest(BaseModel):
    session_token: str
    classe_id: int


class LiveKitClientDiagnostic(BaseModel):
    session_token: str
    classe_id: int
    phase: str
    error_name: str = ""
    error_message: str = ""
    error_reason: str = ""
    error_status: int | None = None
    url_origin: str = ""
    sdk_version: str = ""


class LiveKitModerationRequest(BaseModel):
    session_token: str
    mute: bool


@router.post("/api/livekit/token")
async def obtenir_jeton_livekit(data: LiveKitTokenRequest, db: Session = Depends(get_db)):
    username = verifier_session(data.session_token, db)
    if username is None:
        raise HTTPException(status_code=401, detail="Session GRIND invalide ou expirée")

    # On vérifie que la personne est bien membre de CETTE classe avant de
    # lui donner un accès — sinon n'importe qui avec un compte GRIND
    # pourrait rejoindre l'audio de n'importe quelle classe en devinant l'id.
    est_membre = db.query(ClasseMembre).filter(
        ClasseMembre.classe_id == data.classe_id, ClasseMembre.username == username
    ).first()
    if not est_membre:
        raise HTTPException(status_code=403, detail="Tu n'es pas membre de cette classe")

    classe = db.get(Classe, data.classe_id)
    if classe is not None and sanction_active(db, classe.createur_username) is not None:
        raise HTTPException(status_code=403, detail="Cette classe est suspendue")

    if not all([LIVEKIT_API_KEY, LIVEKIT_API_SECRET, LIVEKIT_URL]):
        raise HTTPException(status_code=500, detail="LiveKit non configuré côté serveur")

    salle = nom_salle_vocale_classe(data.classe_id)
    maintenant = int(time.time())
    charge = {
        "iss": LIVEKIT_API_KEY,
        "sub": username,
        "iat": maintenant,
        "nbf": maintenant,
        "exp": maintenant + DUREE_JETON_SECONDES,
        "name": username,
        # Limite appliquée par LiveKit à la création de cette nouvelle salle.
        "roomConfig": {"maxParticipants": MAX_PARTICIPANTS_VOCAL},
        "video": {
            "room": salle,
            "roomJoin": True,
            "canPublish": est_membre.micro_autorise is None or bool(est_membre.micro_autorise),
            "canSubscribe": True,
            "canPublishData": True,
        },
    }
    jeton = jwt.encode(charge, LIVEKIT_API_SECRET, algorithm="HS256")
    url_client = _livekit_websocket_url()
    parsed_url = urlsplit(url_client)
    hote = parsed_url.hostname or "invalid-host"
    print(
        f"[LIVEKIT_TOKEN_ISSUED] class={data.classe_id} room={salle} "
        f"host={hote} scheme={parsed_url.scheme} "
        f"can_publish={charge['video']['canPublish']} ttl={DUREE_JETON_SECONDES}",
        flush=True,
    )

    return {"token": jeton, "url": url_client, "room": salle}


@router.post("/api/livekit/client-diagnostic")
async def enregistrer_diagnostic_livekit(
    data: LiveKitClientDiagnostic, db: Session = Depends(get_db)
):
    username = verifier_session(data.session_token, db)
    if username is None:
        raise HTTPException(status_code=401, detail="Session GRIND invalide ou expirée")

    membre = db.query(ClasseMembre.id).filter_by(
        classe_id=data.classe_id, username=username
    ).first()
    if membre is None:
        raise HTTPException(status_code=403, detail="Tu ne fais pas partie de cette classe")

    phases_autorisees = {
        "class-state", "class-websocket", "token", "room-connect", "room-disconnected"
    }
    phase = str(data.phase or "").lower()
    if phase not in phases_autorisees:
        phase = "other"

    nom_erreur = re.sub(r"[^a-zA-Z0-9_.-]", "", str(data.error_name or ""))[:80]
    raison = re.sub(r"[^a-zA-Z0-9_.-]", "", str(data.error_reason or ""))[:100]
    message = re.sub(r"\\s+", " ", str(data.error_message or "")).strip()
    message = re.sub(r"(?i)(access[_ -]?token|session[_ -]?token|authorization|api[_ -]?secret|credential)\\s*[:=]\\s*[^ ,;]+", r"\\1=[redacted]", message)
    message = re.sub(r"(?i)(wss?|https?)://[^ ]+", "[url]", message)[:240]

    try:
        parsed_origin = urlsplit(str(data.url_origin or ""))
        hote = parsed_origin.hostname or ""
        scheme = parsed_origin.scheme if parsed_origin.scheme in {"wss", "ws", "https", "http"} else ""
    except ValueError:
        hote, scheme = "", ""
    hote = re.sub(r"[^a-zA-Z0-9.-]", "", hote)[:120]
    sdk = re.sub(r"[^a-zA-Z0-9@._+-]", "", str(data.sdk_version or ""))[:60]

    print(
        f"[LIVEKIT_CLIENT_DIAGNOSTIC] class={data.classe_id} phase={phase} "
        f"name={nom_erreur or '-'} reason={raison or '-'} status={data.error_status} "
        f"host={hote or '-'} scheme={scheme or '-'} sdk={sdk or '-'} "
        f"message={message or '-'}",
        flush=True,
    )
    return {"success": True}


def _jeton_admin_livekit(salle: str) -> str:
    maintenant = int(time.time())
    charge = {
        "iss": LIVEKIT_API_KEY,
        "sub": "GRIND-CLASS-MODERATION",
        "iat": maintenant,
        "nbf": maintenant,
        "exp": maintenant + 60,
        "video": {"room": salle, "roomAdmin": True},
    }
    return jwt.encode(charge, LIVEKIT_API_SECRET, algorithm="HS256")


async def _lister_participants_vocal(salle: str) -> list[dict]:
    """Interroge LiveKit directement ; une salle pas encore créée est vide."""
    base = _livekit_http_base()
    endpoint = f"{base}/twirp/livekit.RoomService/ListParticipants"
    try:
        async with httpx.AsyncClient(timeout=8) as client:
            response = await client.post(
                endpoint,
                json={"room": salle},
                headers={"Authorization": f"Bearer {_jeton_admin_livekit(salle)}"},
            )
    except httpx.HTTPError as exc:
        raise HTTPException(status_code=502, detail="Impossible de vérifier les places de la salle audio.") from exc

    try:
        donnees = response.json()
    except ValueError:
        donnees = {}

    if response.status_code == 404 and donnees.get("code") == "not_found":
        return []
    if response.status_code >= 400:
        raise HTTPException(status_code=502, detail="Le service audio n'a pas pu confirmer les places disponibles.")

    participants = donnees.get("participants")
    if not isinstance(participants, list):
        raise HTTPException(status_code=502, detail="Le service audio a renvoyé un état de salle invalide.")
    return participants


@router.post("/api/livekit/classes/{classe_id}/capacite")
async def capacite_vocale_classe(classe_id: int, data: dict, db: Session = Depends(get_db)):
    """Donne le nombre de places audio libres au membre de la classe uniquement."""
    username = verifier_session(data.get("session_token", ""), db)
    if username is None:
        raise HTTPException(status_code=401, detail="Session GRIND invalide ou expirée")

    classe = db.get(Classe, classe_id)
    if classe is None:
        raise HTTPException(status_code=404, detail="Classe introuvable")
    membre = db.query(ClasseMembre.id).filter_by(
        classe_id=classe_id, username=username
    ).first()
    if membre is None:
        raise HTTPException(status_code=403, detail="Tu ne fais pas partie de cette classe")
    if sanction_active(db, classe.createur_username) is not None:
        raise HTTPException(status_code=403, detail="Cette classe est suspendue")
    if not all([LIVEKIT_API_KEY, LIVEKIT_API_SECRET, LIVEKIT_URL]):
        raise HTTPException(status_code=503, detail="LiveKit non configuré côté serveur")

    participants = await _lister_participants_vocal(nom_salle_vocale_classe(classe_id))
    nombre = len(participants)
    restantes = max(0, MAX_PARTICIPANTS_VOCAL - nombre)
    return {
        "participants": nombre,
        "maximum": MAX_PARTICIPANTS_VOCAL,
        "places_restantes": restantes,
        "complet": restantes == 0,
    }


@router.post("/api/livekit/classes/{classe_id}/micro/{cible}")
async def moderer_micro_classe(
    classe_id: int, cible: str, data: LiveKitModerationRequest, db: Session = Depends(get_db)
):
    """Coupe/rétablit la publication audio d'un élève via l'API LiveKit serveur."""
    username = verifier_session(data.session_token, db)
    if username is None:
        raise HTTPException(status_code=401, detail="Session GRIND invalide ou expirée")

    classe = db.get(Classe, classe_id)
    if classe is None:
        raise HTTPException(status_code=404, detail="Classe introuvable")
    professeur = professeur_de_service(classe, manager.session_connections, -classe_id)
    if username != professeur:
        raise HTTPException(status_code=403, detail="Seul le professeur actuel peut gérer les micros")
    if cible == username:
        raise HTTPException(status_code=400, detail="Le professeur ne peut pas modérer son propre micro")
    membre = db.query(ClasseMembre).filter_by(classe_id=classe_id, username=cible).first()
    if membre is None:
        raise HTTPException(status_code=404, detail="Cet élève ne fait pas partie de la classe")
    if not all([LIVEKIT_API_KEY, LIVEKIT_API_SECRET, LIVEKIT_URL]):
        raise HTTPException(status_code=503, detail="La modération audio LiveKit n'est pas configurée")

    base = _livekit_http_base()
    endpoint = f"{base}/twirp/livekit.RoomService/UpdateParticipant"
    permission = {
        "canSubscribe": True,
        "canPublish": not data.mute,
        "canPublishData": True,
    }
    payload = {
        "room": nom_salle_vocale_classe(classe_id),
        "identity": cible,
        "permission": permission,
    }
    try:
        async with httpx.AsyncClient(timeout=12) as client:
            response = await client.post(
                endpoint, json=payload, headers={"Authorization": f"Bearer {_jeton_admin_livekit(nom_salle_vocale_classe(classe_id))}"}
            )
    except httpx.HTTPError as exc:
        raise HTTPException(status_code=502, detail="Impossible de joindre le service audio LiveKit") from exc
    if response.status_code >= 400:
        raise HTTPException(status_code=502, detail="LiveKit n'a pas pu appliquer la modération audio")

    # La restriction doit survivre à une reconnexion : le prochain jeton
    # LiveKit reprendra ce droit depuis la base, au lieu de le réactiver.
    membre.micro_autorise = 0 if data.mute else 1
    db.commit()
    await manager.envoyer_session(-classe_id, cible, {
        "type": "micro-permission", "autorise": not data.mute,
    })
    return {"success": True, "username": cible, "micro_coupe": data.mute}
