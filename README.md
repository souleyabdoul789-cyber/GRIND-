# GRIND Backend 4.0.0

API FastAPI. Point d'entrée ASGI : `main:app`.

Installer les dépendances de `requirements.txt`, configurer les variables d'environnement déjà utilisées par le déploiement (notamment `DATABASE_URL`, Cloudinary, Google OAuth, LiveKit/TURN et Firebase/FCM), puis démarrer avec la commande de déploiement habituelle du service. Aucun fichier `.env` ni secret n'est inclus.

Le démarrage conserve la migration additive de colonnes et la création des nouvelles tables. Sauvegarder la base SQL avant le premier démarrage 4.0.0. Voir le README racine de la livraison pour le détail des rôles, invitations, image de classe et PIN.
