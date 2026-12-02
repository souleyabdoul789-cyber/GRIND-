import unittest
from collections import Counter

from avatar_catalogue import CATALOGUE, NOUVEAUX_ACCESSOIRES, CATEGORIES_ACCESSOIRES, item_existe, item_est_gratuit


class AvatarCatalogueTests(unittest.TestCase):
    def test_46_nouveautes_gratuites(self):
        self.assertEqual(len(NOUVEAUX_ACCESSOIRES), 46)
        self.assertEqual(sum(bool(x.get("nouveau")) for x in CATALOGUE), 46)
        self.assertEqual(len(CATALOGUE), 63)
        self.assertTrue(all(x["gratuit"] and x["prix_g"] == 0 for x in NOUVEAUX_ACCESSOIRES))

    def test_identifiants_uniques(self):
        ids = [x["id"] for x in CATALOGUE]
        self.assertEqual(len(ids), len(set(ids)))

    def test_repartition_exacte(self):
        self.assertEqual(Counter(x["categorie"] for x in NOUVEAUX_ACCESSOIRES), {
            "cheveux": 6, "vetement": 8, "chaussures": 5, "gants": 4,
            "chapeau": 7, "lunettes": 5, "collier": 4,
            "visage_accessoire": 2, "boucles": 2, "poignet": 1, "sac": 2,
        })

    def test_anciens_prix_conserves(self):
        attendu = {
            "cheveux_long": 500, "vetement_veste": 1000, "chapeau_casquette": 800,
            "lunettes_rondes": 600, "chaussures_montantes": 700,
            "gants_cuir": 500, "gants_sport": 500, "or": 10000,
        }
        par_id = {x["id"]: x for x in CATALOGUE}
        for item_id, prix in attendu.items():
            self.assertFalse(par_id[item_id]["gratuit"])
            self.assertEqual(par_id[item_id]["prix_g"], prix)
            self.assertFalse(item_est_gratuit(item_id))

    def test_categories_et_identifiants_valides(self):
        self.assertEqual(set(CATEGORIES_ACCESSOIRES), {"collier", "visage_accessoire", "boucles", "poignet", "sac"})
        for item in NOUVEAUX_ACCESSOIRES:
            self.assertTrue(item_existe(item["id"], item["categorie"]))
            self.assertTrue(item["description"])


if __name__ == "__main__":
    unittest.main()
