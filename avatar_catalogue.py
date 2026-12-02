"""Catalogue officiel des avatars GRIND; identifiants stables pour GRIND Store."""

def _item(item_id, categorie, nom, gratuit=True, prix_g=0, icone="fa-solid fa-shirt", description="", nouveau=False):
    return {"id": item_id, "categorie": categorie, "nom": nom, "gratuit": gratuit, "prix_g": prix_g, "icone": icone, "description": description, "nouveau": nouveau}

CATALOGUE = [
    _item("genre_neutre", "genre", "Neutre", True, 0, "fa-solid fa-user"),
    _item("genre_fille", "genre", "Fille", True, 0, "fa-solid fa-user"),
    _item("genre_garcon", "genre", "Garçon", True, 0, "fa-solid fa-user"),
    _item("corps_base", "corps", "Silhouette standard", True, 0, "fa-solid fa-person"),
    _item("visage_base", "visage", "Visage naturel", True, 0, "fa-solid fa-face-smile"),
    _item("cheveux_base", "cheveux", "Coupe courte", True, 0, "fa-solid fa-scissors"),
    _item("cheveux_long", "cheveux", "Cheveux longs", False, 500, "fa-solid fa-scissors"),
    _item("vetement_base", "vetement", "Tenue GRIND", True, 0, "fa-solid fa-shirt"),
    _item("vetement_veste", "vetement", "Veste classique", False, 1000, "fa-solid fa-shirt"),
    _item("chapeau_casquette", "chapeau", "Casquette GRIND", False, 800, "fa-solid fa-hat-cowboy"),
    _item("lunettes_rondes", "lunettes", "Lunettes rondes", False, 600, "fa-solid fa-glasses"),
    _item("chaussures_base", "chaussures", "Baskets simples", True, 0, "fa-solid fa-shoe-prints"),
    _item("chaussures_montantes", "chaussures", "Baskets montantes", False, 700, "fa-solid fa-shoe-prints"),
    _item("gants_cuir", "gants", "Gants en cuir", False, 500, "fa-solid fa-mitten"),
    _item("gants_sport", "gants", "Gants de sport", False, 500, "fa-solid fa-mitten"),
    _item("brand", "couleur_aura", "Aura GRIND", True, 0, "fa-solid fa-sparkles"),
    _item("or", "couleur_aura", "Aura dorée", False, 10000, "fa-solid fa-sparkles"),
]

NOUVEAUX_ACCESSOIRES = [
    _item("cheveux_afro", "cheveux", "Afro naturel", True, 0, "fa-solid fa-scissors", "Volume arrondi et texture bouclée.", True),
    _item("cheveux_boucles", "cheveux", "Boucles souples", True, 0, "fa-solid fa-scissors", "Boucles dessinées autour de la tête.", True),
    _item("cheveux_tresses", "cheveux", "Tresses latérales", True, 0, "fa-solid fa-scissors", "Deux tresses discrètes de chaque côté.", True),
    _item("cheveux_chignon", "cheveux", "Chignon", True, 0, "fa-solid fa-scissors", "Chignon haut et mèches latérales.", True),
    _item("cheveux_tresses_longues", "cheveux", "Longues tresses", True, 0, "fa-solid fa-scissors", "Tresses longues tombant sur les épaules.", True),
    _item("cheveux_carre", "cheveux", "Carré arrondi", True, 0, "fa-solid fa-scissors", "Coupe au carré avec contours doux.", True),
    _item("vetement_hoodie_brun", "vetement", "Sweat à capuche brun", True, 0, "fa-solid fa-shirt", "Sweat brun avec capuche et cordons.", True),
    _item("vetement_hoodie_violet", "vetement", "Sweat à capuche mauve", True, 0, "fa-solid fa-shirt", "Sweat mauve avec cordons.", True),
    _item("vetement_cardigan", "vetement", "Cardigan crème", True, 0, "fa-solid fa-shirt", "Cardigan clair avec boutons.", True),
    _item("vetement_veste_jean", "vetement", "Veste en jean", True, 0, "fa-solid fa-shirt", "Veste bleue avec coutures et poches.", True),
    _item("vetement_manteau", "vetement", "Manteau long", True, 0, "fa-solid fa-shirt", "Manteau sobre à col structuré.", True),
    _item("vetement_polo", "vetement", "Polo clair", True, 0, "fa-solid fa-shirt", "Polo avec col et patte de boutonnage.", True),
    _item("vetement_sweat_grind", "vetement", "Sweat GRIND", True, 0, "fa-solid fa-shirt", "Sweat avec emblème GRIND sur le torse.", True),
    _item("vetement_chemise", "vetement", "Chemise", True, 0, "fa-solid fa-shirt", "Chemise nette avec col.", True),
    _item("chaussures_baskets_blanches", "chaussures", "Baskets blanches", True, 0, "fa-solid fa-shoe-prints", "Baskets claires à semelle contrastée.", True),
    _item("chaussures_baskets_violettes", "chaussures", "Baskets mauves", True, 0, "fa-solid fa-shoe-prints", "Baskets mauves avec détails clairs.", True),
    _item("chaussures_bottes", "chaussures", "Bottes brunes", True, 0, "fa-solid fa-shoe-prints", "Bottes montantes à semelle épaisse.", True),
    _item("chaussures_classiques", "chaussures", "Chaussures classiques", True, 0, "fa-solid fa-shoe-prints", "Chaussures basses et élégantes.", True),
    _item("chaussures_running", "chaussures", "Baskets sport", True, 0, "fa-solid fa-shoe-prints", "Baskets sport avec bande latérale.", True),
    _item("gants_blancs", "gants", "Gants ivoire", True, 0, "fa-solid fa-mitten", "Gants clairs pour les deux mains.", True),
    _item("gants_brun", "gants", "Gants chocolat", True, 0, "fa-solid fa-mitten", "Gants bruns à finition mate.", True),
    _item("gants_violet", "gants", "Gants lavande", True, 0, "fa-solid fa-mitten", "Gants mauves assortis à l’identité GRIND.", True),
    _item("gants_mitaines", "gants", "Mitaines", True, 0, "fa-solid fa-mitten", "Mitaines laissant les doigts visibles.", True),
    _item("chapeau_bonnet", "chapeau", "Bonnet côtelé", True, 0, "fa-solid fa-hat-wizard", "Bonnet d’hiver souple.", True),
    _item("chapeau_beret", "chapeau", "Béret", True, 0, "fa-solid fa-hat-cowboy", "Béret incliné au style classique.", True),
    _item("chapeau_fedora", "chapeau", "Chapeau Fedora", True, 0, "fa-solid fa-hat-cowboy", "Chapeau à bord court et ruban.", True),
    _item("chapeau_paille", "chapeau", "Chapeau de paille", True, 0, "fa-solid fa-hat-cowboy", "Chapeau léger à large bord.", True),
    _item("chapeau_couronne", "chapeau", "Couronne", True, 0, "fa-solid fa-crown", "Petite couronne dorée.", True),
    _item("chapeau_casque_audio", "chapeau", "Casque audio", True, 0, "fa-solid fa-headphones", "Casque rembourré sur les oreilles.", True),
    _item("chapeau_bandeau", "chapeau", "Bandeau", True, 0, "fa-solid fa-bandage", "Bandeau textile sur le front.", True),
    _item("lunettes_rectangulaires", "lunettes", "Monture rectangulaire", True, 0, "fa-solid fa-glasses", "Monture fine et rectangulaire.", True),
    _item("lunettes_soleil", "lunettes", "Lunettes solaires", True, 0, "fa-solid fa-glasses", "Verres teintés et monture sombre.", True),
    _item("lunettes_ovales", "lunettes", "Monture ovale", True, 0, "fa-solid fa-glasses", "Verres ovales au contour léger.", True),
    _item("lunettes_etoile", "lunettes", "Lunettes étoilées", True, 0, "fa-solid fa-star", "Monture fantaisie en forme d’étoile.", True),
    _item("lunettes_monocle", "lunettes", "Monocle", True, 0, "fa-solid fa-glasses", "Monocle sur l’œil droit.", True),
    _item("collier_perles", "collier", "Collier de perles", True, 0, "fa-solid fa-gem", "Petites perles claires autour du cou.", True),
    _item("collier_medaille", "collier", "Médaille", True, 0, "fa-solid fa-gem", "Chaîne fine avec pendentif.", True),
    _item("collier_echarpe_brun", "collier", "Écharpe caramel", True, 0, "fa-solid fa-swatchbook", "Écharpe douce couleur caramel.", True),
    _item("collier_echarpe_violet", "collier", "Écharpe mauve", True, 0, "fa-solid fa-swatchbook", "Écharpe mauve coordonnée.", True),
    _item("visage_masque_tissu", "visage_accessoire", "Masque en tissu", True, 0, "fa-solid fa-mask-face", "Masque textile couvrant le nez et la bouche.", True),
    _item("visage_pansement", "visage_accessoire", "Pansement discret", True, 0, "fa-solid fa-bandage", "Petit pansement sur la joue.", True),
    _item("boucles_or", "boucles", "Puces dorées", True, 0, "fa-solid fa-gem", "Petites boucles dorées.", True),
    _item("boucles_fleurs", "boucles", "Boucles fleurs", True, 0, "fa-solid fa-spa", "Boucles florales mauves.", True),
    _item("poignet_montre", "poignet", "Montre classique", True, 0, "fa-solid fa-clock", "Montre avec bracelet et cadran.", True),
    _item("sac_dos", "sac", "Sac à dos", True, 0, "fa-solid fa-backpack", "Sac à dos avec bretelles visibles.", True),
    _item("sac_bandouliere", "sac", "Sac en bandoulière", True, 0, "fa-solid fa-bag-shopping", "Sac porté en travers du torse.", True),
]
CATALOGUE.extend(NOUVEAUX_ACCESSOIRES)

CATEGORIES_OBLIGATOIRES = ("genre", "corps", "visage", "cheveux", "vetement", "chaussures", "couleur_aura")
CATEGORIES_OPTIONNELLES = ("chapeau", "lunettes", "gants")
CATEGORIES_ACCESSOIRES = ("collier", "visage_accessoire", "boucles", "poignet", "sac")

def item_existe(item_id: str, categorie: str) -> bool:
    return any(i["id"] == item_id and i["categorie"] == categorie for i in CATALOGUE)

def item_est_gratuit(item_id: str) -> bool:
    item = next((i for i in CATALOGUE if i["id"] == item_id), None)
    return bool(item and item["gratuit"])

def obtenir_item(item_id: str):
    return next((i for i in CATALOGUE if i["id"] == item_id), None)
