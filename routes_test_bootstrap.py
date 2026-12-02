"""Provisioning ponctuel d'un compte démo, réservé à l'environnement de test.

Le endpoint reste inerte tant que GRIND_TEST_BOOTSTRAP_TOKEN n'est pas défini.
Il ne peut créer qu'un compte fixe et ne révèle jamais de mot de passe déjà existant.
Ne pas copier ce module vers la branche de production.
"""
import os
import secrets
import string
from datetime import datetime, timezone

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy.orm import Session

from auth_grind import hacher_mot_de_passe
from database import get_db
from models import CompteGrind, Profil

router = APIRouter()
USERNAME = "grind_demo_test"


@router.get("/api/test/bootstrap")
def creer_compte_demo(token: str = Query(..., min_length=32), db: Session = Depends(get_db)):
    attendu = os.getenv("GRIND_TEST_BOOTSTRAP_TOKEN", "")
    if not attendu or not secrets.compare_digest(token, attendu):
        raise HTTPException(status_code=404, detail="Not found")

    if db.query(CompteGrind).filter_by(username=USERNAME).first():
        return {"created": False, "username": USERNAME, "message": "Le compte de démonstration existe déjà."}

    alphabet = string.ascii_letters + string.digits
    mot_de_passe = "Grind-" + "".join(secrets.choice(alphabet) for _ in range(18)) + "!"
    maintenant = datetime.now(timezone.utc)
    compte = CompteGrind(
        username=USERNAME,
        password_hash=hacher_mot_de_passe(mot_de_passe),
        gsociety_username="__GRIND_NATIVE__",
        cgu_version="test",
        cgu_acceptees_le=maintenant,
        email=None,
        email_canonique=None,
        email_verifie=1,
        email_verifie_le=maintenant,
        prenom="Compte",
        nom="Démonstration",
        type_compte="eleve",
        professeur_age=None,
        professeur_matieres="[]",
        pin_active=0,
        pin_echecs=0,
        bienvenue_vue=1,
    )
    profil = Profil(
        username=USERNAME,
        age=17,
        pays="Niger",
        niveau="Terminale",
        difficultes="[]",
        filiere="générale",
        etablissement="Établissement de démonstration",
    )
    db.add(compte)
    db.add(profil)
    try:
        db.commit()
    except Exception:
        db.rollback()
        raise
    return {
        "created": True,
        "username": USERNAME,
        "password": mot_de_passe,
        "message": "Compte de test créé. Change ce mot de passe après tes essais si nécessaire.",
    }
