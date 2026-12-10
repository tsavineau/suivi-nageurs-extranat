import unittest
from unittest.mock import patch

from flask import Flask

import scraper
from models import Nageur, TempsQualification, db


DISCOVERY_HTML = """
<select name="idclt">
  <option value="mtr_perfs.php?idsai=2027&idclt=100">Championnats de France N1 des Maîtres en grand bassin</option>
  <option value="mtr_perfs.php?idsai=2027&idclt=99">Championnats de France N2 des Maîtres en grand bassin</option>
  <option value="mtr_perfs.php?idsai=2027&idclt=98">Championnats de France N1 des Maîtres en petit bassin</option>
  <option value="mtr_perfs.php?idsai=2027&idclt=97">Championnats de France N2 des Maîtres en petit bassin</option>
</select>
"""

GRID_HTML = """
<table>
  <thead>
    <tr><th colspan="2">Temps à réaliser exclusivement en bassin de 50 mètres</th></tr>
  </thead>
  <tbody>
    <tr><td>Catégorie</td><td>C1</td></tr>
    <tr><td>50 Nage Libre</td><td>00:30.00</td></tr>
  </tbody>
</table>
"""

BASSIN_BLOCKS_HTML = """
<table>
  <thead>
    <tr><th colspan="2">Temps à réaliser exclusivement en bassin de 50 mètres</th></tr>
  </thead>
  <tbody>
    <tr><td>Épreuve</td><td>C1</td></tr>
    <tr><td>50 Nage Libre</td><td>00:27.00</td></tr>
  </tbody>
  <thead>
    <tr><th colspan="2">Temps à réaliser exclusivement en bassin de 25 mètres</th></tr>
  </thead>
  <tbody>
    <tr><td>Épreuve</td><td>C1</td></tr>
    <tr><td>50 Nage Libre</td><td>00:28.00</td></tr>
  </tbody>
</table>
"""


class FakeResponse:
    def __init__(self, text, status_code=200):
        self.text = text
        self.status_code = status_code


class ScraperSeasonGridTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = Flask(__name__)
        cls.app.config["SQLALCHEMY_DATABASE_URI"] = "sqlite://"
        cls.app.config["SQLALCHEMY_TRACK_MODIFICATIONS"] = False
        db.init_app(cls.app)

    def setUp(self):
        self.app_context = self.app.app_context()
        self.app_context.push()
        db.drop_all()
        db.create_all()

    def tearDown(self):
        db.session.remove()
        self.app_context.pop()

    def test_discovers_season_specific_ids_from_option_labels(self):
        with patch(
            "scraper.requests.get",
            return_value=FakeResponse(DISCOVERY_HTML),
        ):
            idclt_par_type = scraper._decouvrir_idclt_par_type("2027")

        self.assertEqual(
            idclt_par_type,
            {"84": "100", "86": "99", "85": "98", "87": "97"},
        )

    def test_50m_qualification_types_ignore_25m_blocks(self):
        soup = scraper.BeautifulSoup(BASSIN_BLOCKS_HTML, "html.parser")

        for type_qualif in ("84", "86"):
            with self.subTest(type_qualif=type_qualif):
                with patch("scraper._requete_page_ffn", return_value=soup):
                    donnees = scraper._scraper_grille_qualification(
                        "2027", type_qualif, "100", "1"
                    )

                self.assertEqual(len(donnees), 1)
                self.assertEqual(donnees[0].temps, "00:27.00")
                self.assertEqual(donnees[0].bassin, 50)

        with patch("scraper._requete_page_ffn", return_value=soup):
            donnees_25m = scraper._scraper_grille_qualification(
                "2027", "85", "98", "1"
            )

        self.assertEqual({item.bassin for item in donnees_25m}, {25, 50})

    def test_scrapes_all_genres_and_persists_stable_type_codes(self):
        requetes_grilles = []

        def reponse_pour_requete(_url, params, **_kwargs):
            if "idclt" not in params:
                return FakeResponse(DISCOVERY_HTML)
            requetes_grilles.append(params)
            return FakeResponse(GRID_HTML)

        with patch("scraper.requests.get", side_effect=reponse_pour_requete):
            result = scraper.scraper_et_enregistrer_temps("2027", "84", "2")

        self.assertEqual(len(requetes_grilles), 8)
        self.assertEqual(
            {(item["idclt"], item["idsex"]) for item in requetes_grilles},
            {
                (idclt, genre)
                for idclt in ("100", "99", "98", "97")
                for genre in ("1", "2")
            },
        )
        self.assertEqual(len(result.donnees), 1)
        self.assertEqual(result.donnees[0].type_qualif, "84")
        self.assertEqual(result.donnees[0].genre, "2")
        self.assertEqual(
            {
                (item.type_qualif, item.genre)
                for item in TempsQualification.query.all()
            },
            {
                (type_qualif, genre)
                for type_qualif in ("84", "85", "86", "87")
                for genre in ("1", "2")
            },
        )

        with patch(
            "scraper.requests.get",
            side_effect=AssertionError("Les grilles en cache ne doivent pas être rechargées."),
        ):
            cached_result = scraper.scraper_et_enregistrer_temps("2027", "84", "2")

        self.assertEqual(len(cached_result.donnees), 1)
        self.assertEqual(cached_result.erreurs, [])

    def test_keeps_successes_and_retries_only_the_failed_grid(self):
        grille_en_echec = ("100", "2")
        premiere_serie = []

        def premiere_reponse(_url, params, **_kwargs):
            if "idclt" not in params:
                return FakeResponse(DISCOVERY_HTML)
            premiere_serie.append(params)
            if (params["idclt"], params["idsex"]) == grille_en_echec:
                return FakeResponse("", status_code=500)
            return FakeResponse(GRID_HTML)

        with self.assertLogs("scraper", level="WARNING") as logs:
            with patch("scraper.requests.get", side_effect=premiere_reponse):
                first_result = scraper.scraper_et_enregistrer_temps("2027", "84", "1")

        self.assertEqual(len(premiere_serie), 8)
        self.assertEqual(len(first_result.donnees), 1)
        self.assertEqual(len(first_result.erreurs), 1)
        self.assertIn("HTTP 500", logs.output[0])
        self.assertEqual(TempsQualification.query.count(), 7)

        seconde_serie = []

        def seconde_reponse(_url, params, **_kwargs):
            seconde_serie.append(params)
            if "idclt" not in params:
                return FakeResponse(DISCOVERY_HTML)
            return FakeResponse(GRID_HTML)

        with patch("scraper.requests.get", side_effect=seconde_reponse):
            second_result = scraper.scraper_et_enregistrer_temps("2027", "84", "1")

        self.assertEqual(len(seconde_serie), 2)
        self.assertEqual(seconde_serie[-1]["idclt"], "100")
        self.assertEqual(seconde_serie[-1]["idsex"], "2")
        self.assertEqual(second_result.erreurs, [])
        self.assertEqual(TempsQualification.query.count(), 8)

    def test_purge_removes_every_season_without_removing_swimmers(self):
        db.session.add_all(
            [
                TempsQualification(
                    annee="2025",
                    type_qualif="84",
                    genre="1",
                    epreuve="50 NL",
                    bassin=50,
                    categorie="C1",
                    temps="00:30.00",
                    temps_en_sec=30.0,
                ),
                TempsQualification(
                    annee="2027",
                    type_qualif="85",
                    genre="2",
                    epreuve="100 NL",
                    bassin=25,
                    categorie="C2",
                    temps="01:05.00",
                    temps_en_sec=65.0,
                ),
                Nageur(
                    licence=123456,
                    nom_prenom="DUPONT Jean",
                    annee_naissance=1980,
                    genre="H",
                ),
            ]
        )
        db.session.commit()

        deleted_count = scraper.vider_grilles_qualification()

        self.assertEqual(deleted_count, 2)
        self.assertEqual(TempsQualification.query.count(), 0)
        self.assertEqual(Nageur.query.count(), 1)


if __name__ == "__main__":
    unittest.main()
