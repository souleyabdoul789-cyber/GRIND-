"""Capacité d'adhésion à la classe et placement visuel des élèves.

Une classe accepte jusqu'à 200 membres (professeur compris). La scène ne
dispose que de 9 pupitres élèves : l'absence de pupitre ne bloque pas
l'adhésion. Le vocal LiveKit applique séparément sa limite simultanée de 10.
"""

from models import ClasseMembre

MAX_MEMBRES_CLASSE = 200
NB_SIEGES_ELEVES = 9


<<<<<<< HEAD
def professeur_designe(classe):
    """Professeur officiellement affecté, sans confondre ce rôle avec le propriétaire."""
    assigne = getattr(classe, "enseignant_assigne_username", None)
    legacy = getattr(classe, "prof_username", None)
    return assigne or (legacy if legacy and legacy != classe.createur_username else None)


def professeur_de_service(classe, session_connections=None, canal_id=None):
    """Professeur présent dans la salle ; à défaut, le propriétaire assure l'intérim."""
    designe = professeur_designe(classe)
    if designe and isinstance(session_connections, dict) and canal_id is not None:
        sockets = session_connections.get(canal_id, {}).get(designe)
        if sockets:
            return designe
    return classe.createur_username


def professeur_actuel(classe, membres=None):
    membres = membres if membres is not None else []
    candidat = professeur_designe(classe)
    if candidat and any(m.username == candidat for m in membres):
        return candidat
    # Sans professeur désigné (ou s'il n'est plus membre), le propriétaire
    # assure provisoirement la fonction pédagogique sans perdre la propriété.
    return classe.createur_username
=======
def professeur_actuel(classe, membres=None):
    membres = membres if membres is not None else []
    candidat = getattr(classe, "prof_username", None)
    if candidat and any(m.username == candidat for m in membres):
        return candidat
    ancien_prof = next((m.username for m in membres if m.role == "prof"), None)
    return ancien_prof or classe.createur_username
>>>>>>> origin/main


def assurer_prof_et_sieges(db, classe, membres=None):
    """Répare progressivement les placements sans limiter l'adhésion à la classe.

    `membres` peut être préchargé par lots par les routes de liste pour éviter
    une requête SQL supplémentaire par classe.
    """
    membres = list(membres) if membres is not None else db.query(ClasseMembre).filter_by(classe_id=classe.id).order_by(ClasseMembre.id.asc()).all()
    prof = professeur_actuel(classe, membres)
    if getattr(classe, "prof_username", None) != prof:
        classe.prof_username = prof

    prof_membre = next((m for m in membres if m.username == prof), None)
    if prof_membre is None and membres:
        prof = classe.createur_username
        prof_membre = next((m for m in membres if m.username == prof), None)
        classe.prof_username = prof

    if prof_membre is not None:
        prof_membre.role = "prof"
        prof_membre.siege_index = None

    occupes = set()
    for membre in membres:
        if membre.username == prof:
            continue
        index = membre.siege_index
        if index is not None and 0 <= index < NB_SIEGES_ELEVES and index not in occupes:
            occupes.add(index)
        else:
            membre.siege_index = None

    for membre in membres:
        if membre.username == prof:
            continue
        if membre.siege_index is None:
            libre = next((i for i in range(NB_SIEGES_ELEVES) if i not in occupes), None)
            if libre is not None:
                membre.siege_index = libre
                occupes.add(libre)
        if membre.role == "prof":
            membre.role = "membre"

    return membres


def prochain_siege(db, classe_id: int) -> int | None:
    # La session GRIND utilise autoflush=False : pousser d'abord les sièges
    # attribués en mémoire par assurer_prof_et_sieges pour éviter un doublon
    # lorsqu'un ancien groupe est réparé puis qu'un élève le rejoint.
    db.flush()
    pris = {
        row[0]
        for row in db.query(ClasseMembre.siege_index).filter(
            ClasseMembre.classe_id == classe_id,
            ClasseMembre.siege_index.isnot(None),
        ).all()
    }
    return next((i for i in range(NB_SIEGES_ELEVES) if i not in pris), None)
