import logging
import re
import unicodedata
from dataclasses import dataclass
from datetime import datetime
from urllib.parse import parse_qs, urlparse

import requests
from bs4 import BeautifulSoup
from models import db, TempsQualification, Nageur
from constants import nettoyer_epreuve
from sqlalchemy.dialects.sqlite import insert

logger = logging.getLogger(__name__)

TYPE_QUALIF_LABELS = {
    "84": "N1 - Bassin 50m",
    "85": "N1 - Bassin 25m",
    "86": "N2 - Bassin 50m",
    "87": "N2 - Bassin 25m",
}
GENRES = ("1", "2")
GENRE_LABELS = {"1": "Messieurs", "2": "Dames"}


class ErreurScrapingFFN(Exception):
    pass


@dataclass
class ResultatScrapingGrille:
    donnees: list[TempsQualification]
    erreurs: list[str]

# ==========================================
# 1. FONCTIONS UTILITAIRES / HELPER
# ==========================================

def convertir_en_secondes(temps_str: str) -> float | None:
    if not temps_str or temps_str.strip() in ['--', '-', '']:
        return None
    clean = temps_str.strip()
    parts = clean.split(':')
    try:
        if len(parts) == 2:
            return int(parts[0]) * 60 + float(parts[1])
        elif len(parts) == 1:
            return float(parts[0])
    except ValueError:
        return None
    return None

# Extrait le libellé court (C1, C2,...,C14) à partir de la catégorie brute scrapée
def extraire_libelle_court_categorie(cat_brute: str) -> str:
    
    if not cat_brute:
        return ""
    
    clean = cat_brute.strip()
    
    # Cas particulier des C14
    if "90 ans" in clean or "90ans" in clean:
        return "C14"
    
    # Recherche 'C' suivi d'un ou plusieurs chiffres (ex: C1, C12)
    match = re.search(r'\b(C\d+)\b', clean, re.IGNORECASE)
    
    if match:
        return match.group(1).upper()
    
    # Si aucun motif n'est trouvé, on nettoie simplement le texte d'origine
    return clean

# Extraction des infos (nom, prénom, genre, année de naissance à partir de la donnée brute HTML scrapée)
def extraire_infos_nageur(td_nageur):

    infos = {
        "nom_prenom": None,
        "annee_naissance": None,
        "genre": None,
        "licence": None
    }

    if not td_nageur or "Championnats de France" in td_nageur.text:
        return infos

    # 1. Extraction du genre via la classe de l'icône <i>
    icone_genre = td_nageur.find('i')
    if icone_genre:
        classes = icone_genre.get('class', [])
        classes_str = ' '.join(classes) if isinstance(classes, list) else str(classes)
        
        if 'fa-venus' in classes_str:
            infos["genre"] = "F"
        elif 'fa-mars' in classes_str:
            infos["genre"] = "H"

    # 2. Extraction du numéro de licence dans le dernier <span> (format [XXXXXX])
    spans = td_nageur.find_all('span')
    
    for span in spans:
        texte_span = span.text.strip()
        
        # Recherche du numéro de licence entre crochets [1234567]
        match_licence = re.search(r'\[(\d+)\]', texte_span)
        if match_licence:
            # Conversion en entier (ex: "0123456" -> 123456)
            infos["licence"] = int(match_licence.group(1))
            continue

        # Extraction du nom/prénom et de l'année de naissance
        # Exemple de texte : "1. DUPONT Jean (1985 / 41 ans)" ou "DUPONT Jean (1985 / 41 ans)"
        match_nom_annee = re.search(r'^(?:\d+\.\s*)?(.+?)\s*\((?:ans\s*)?(\d{4})', texte_span)
        if match_nom_annee:
            infos["nom_prenom"] = match_nom_annee.group(1).strip()
            infos["annee_naissance"] = int(match_nom_annee.group(2))
        elif not infos["nom_prenom"] and not texte_span.startswith('['):
            # Fallback si le format entre parenthèses diffère légèrement
            # On nettoie le numéro de classement éventuel ("1. ")
            clean_text = re.sub(r'^\d+\.\s*', '', texte_span)
            infos["nom_prenom"] = clean_text

    return infos

# ==========================================
# 2. SCRAPING DES GRILLES DE TEMPS DE QUALIF
# ==========================================

def _requete_page_ffn(url: str, params: dict[str, str], description: str):
    headers = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"}
    try:
        response = requests.get(url, params=params, headers=headers, timeout=10)
    except requests.RequestException as exc:
        raise ErreurScrapingFFN(f"Échec de la requête FFN pour {description}: {exc}") from exc

    if response.status_code != 200:
        raise ErreurScrapingFFN(
            f"FFN a répondu HTTP {response.status_code} pour {description}."
        )

    return BeautifulSoup(response.text, 'html.parser')


def _type_qualif_metier(libelle: str) -> str | None:
    normalise = unicodedata.normalize("NFKD", libelle)
    normalise = "".join(
        caractere for caractere in normalise
        if not unicodedata.combining(caractere)
    )
    normalise = re.sub(r"\s+", " ", normalise).casefold()

    niveau = re.search(r"\bn([12])\b", normalise)
    if not niveau:
        return None

    if "grand bassin" in normalise:
        bassin = "50"
    elif "petit bassin" in normalise:
        bassin = "25"
    else:
        return None

    type_metier = {
        ("1", "50"): "84",
        ("1", "25"): "85",
        ("2", "50"): "86",
        ("2", "25"): "87",
    }
    return type_metier[(niveau.group(1), bassin)]


def _decouvrir_idclt_par_type(annee: str) -> dict[str, str]:
    url = "https://ffn.extranat.fr/webffn/mtr_perfs.php"
    soup = _requete_page_ffn(
        url,
        {"idact": "mtr", "go": "clt_tps", "idsai": str(annee)},
        f"la découverte des grilles pour la saison {annee}",
    )
    select_idclt = soup.find("select", attrs={"name": "idclt"})
    if select_idclt is None:
        raise ErreurScrapingFFN(
            f"FFN n'a pas fourni la liste des grilles pour la saison {annee}."
        )

    idclt_par_type = {}
    for option in select_idclt.find_all("option"):
        idclt = parse_qs(
            urlparse(option.get("value", "")).query
        ).get("idclt", [None])[0]
        type_metier = _type_qualif_metier(option.get_text(" ", strip=True))
        if not idclt or not type_metier:
            continue
        if type_metier in idclt_par_type:
            raise ErreurScrapingFFN(
                f"FFN a fourni plusieurs grilles pour le type {type_metier} en {annee}."
            )
        idclt_par_type[type_metier] = idclt

    types_attendus = set(TYPE_QUALIF_LABELS)
    if (
        set(idclt_par_type) != types_attendus
        or len(set(idclt_par_type.values())) != len(types_attendus)
    ):
        raise ErreurScrapingFFN(
            f"La liste des grilles FFN est incomplète ou ambiguë pour la saison {annee}."
        )

    return idclt_par_type


def _scraper_grille_qualification(
    annee: str,
    type_qualif: str,
    idclt: str,
    genre: str,
) -> list[TempsQualification]:
    url = "https://ffn.extranat.fr/webffn/mtr_perfs.php"
    soup = _requete_page_ffn(
        url,
        {
            "idact": "mtr",
            "go": "clt_tps",
            "idsai": str(annee),
            "idclt": idclt,
            "idsex": genre,
        },
        f"{TYPE_QUALIF_LABELS[type_qualif]} ({GENRE_LABELS[genre]}) en {annee}",
    )
    tbodies = soup.find_all(['thead', 'tbody'])
    if not tbodies:
        raise ErreurScrapingFFN(
            f"FFN n'a pas renvoyé de tableau pour {TYPE_QUALIF_LABELS[type_qualif]} "
            f"({GENRE_LABELS[genre]}) en {annee}."
        )

    objets_temps = []
    bassin_courant = 25 if type_qualif in ("85", "87") else 50
    bloc_bassin_50 = False

    for tbody in tbodies:
        texte_tbody = tbody.text.strip()
        if "exclusivement en bassin de 50" in texte_tbody:
            bassin_courant = 50
            bloc_bassin_50 = True
        elif "exclusivement en bassin de 25" in texte_tbody:
            bassin_courant = 25
            bloc_bassin_50 = False

        if type_qualif in ("84", "86") and not bloc_bassin_50:
            continue

        lignes = tbody.find_all('tr')
        if not lignes:
            continue

        cellules_entete = lignes[0].find_all(['td', 'th'])
        categories_du_tbody = [
            extraire_libelle_court_categorie(cellule.text)
            for cellule in cellules_entete[1:]
            if cellule.text.strip()
        ]

        for ligne in lignes[1:]:
            cellules = ligne.find_all('td')
            if not cellules:
                continue

            nom_epreuve_brut = cellules[0].text.strip()
            mots_cles = ["Nage Libre", "Dos", "Brasse", "Papillon", "4 Nages"]
            if not any(mot in nom_epreuve_brut for mot in mots_cles):
                continue

            nom_epreuve_clean = nettoyer_epreuve(nom_epreuve_brut)
            for idx, cell in enumerate(cellules[1:]):
                valeur_temps = cell.text.strip()
                cat_nom = (
                    categories_du_tbody[idx]
                    if idx < len(categories_du_tbody)
                    else f"C{idx + 1}"
                )
                objets_temps.append(
                    TempsQualification(
                        annee=str(annee),
                        type_qualif=type_qualif,
                        genre=genre,
                        epreuve=nom_epreuve_clean,
                        bassin=bassin_courant,
                        categorie=cat_nom,
                        temps=valeur_temps,
                        temps_en_sec=convertir_en_secondes(valeur_temps),
                    )
                )

    if not objets_temps:
        raise ErreurScrapingFFN(
            f"FFN n'a fourni aucune performance pour {TYPE_QUALIF_LABELS[type_qualif]} "
            f"({GENRE_LABELS[genre]}) en {annee}."
        )

    return objets_temps


def scraper_et_enregistrer_temps(
    annee: str,
    type_qualif: str,
    genre: str,
    force_refresh: bool = False,
) -> ResultatScrapingGrille:
    annee = str(annee)
    type_qualif = str(type_qualif)
    genre = str(genre)
    if type_qualif not in TYPE_QUALIF_LABELS:
        raise ValueError(f"Type de qualification invalide : {type_qualif}")
    if genre not in GENRES:
        raise ValueError(f"Genre invalide : {genre}")

    stmt = db.select(TempsQualification).filter_by(annee=annee)
    donnees_en_base = db.session.execute(stmt).scalars().all()
    par_grille = {}
    for item in donnees_en_base:
        par_grille.setdefault((item.type_qualif, item.genre), []).append(item)

    cles_grilles = {
        (type_code, genre_code)
        for type_code in TYPE_QUALIF_LABELS
        for genre_code in GENRES
    }
    if not force_refresh and all(par_grille.get(cle) for cle in cles_grilles):
        return ResultatScrapingGrille(par_grille[(type_qualif, genre)], [])

    try:
        idclt_par_type = _decouvrir_idclt_par_type(annee)
    except ErreurScrapingFFN as exc:
        logger.warning("Échec de découverte des grilles FFN pour %s: %s", annee, exc)
        return ResultatScrapingGrille(
            par_grille.get((type_qualif, genre), []),
            [str(exc)],
        )

    nouvelles_donnees = []
    erreurs = []
    for type_code, idclt in idclt_par_type.items():
        for genre_code in GENRES:
            cle = (type_code, genre_code)
            if not force_refresh and par_grille.get(cle):
                continue

            try:
                nouvelles_donnees.extend(
                    _scraper_grille_qualification(annee, type_code, idclt, genre_code)
                )
            except ErreurScrapingFFN as exc:
                logger.warning("Échec du scraping FFN pour %s en %s: %s", cle, annee, exc)
                erreurs.append(str(exc))

    if nouvelles_donnees:
        valeurs = [
            {
                'annee': item.annee,
                'type_qualif': item.type_qualif,
                'genre': item.genre,
                'epreuve': item.epreuve,
                'bassin': item.bassin,
                'categorie': item.categorie,
                'temps': item.temps,
                'temps_en_sec': item.temps_en_sec,
            }
            for item in nouvelles_donnees
        ]

        try:
            with db.session.no_autoflush:
                stmt = insert(TempsQualification).values(valeurs)
                stmt_upsert = stmt.on_conflict_do_update(
                    index_elements=['annee', 'categorie', 'genre', 'epreuve', 'type_qualif', 'bassin'],
                    set_={
                        'temps': stmt.excluded.temps,
                        'temps_en_sec': stmt.excluded.temps_en_sec,
                    },
                )
                db.session.execute(stmt_upsert)
                db.session.commit()
        except Exception:
            db.session.rollback()
            raise

    stmt_selection = db.select(TempsQualification).filter_by(
        annee=annee,
        type_qualif=type_qualif,
        genre=genre,
    )
    donnees_selection = list(db.session.execute(stmt_selection).scalars().all())
    return ResultatScrapingGrille(donnees_selection, erreurs)


def vider_grilles_qualification() -> int:
    try:
        resultat = db.session.execute(db.delete(TempsQualification))
        db.session.commit()
    except Exception:
        db.session.rollback()
        raise

    return resultat.rowcount or 0

# ==========================================
# 3. SCRAPING DES QUALIFIÉS D'UN CLUB
# ==========================================
def obtenir_qualifies_club(annee: str = None, id_club: str = "375"):
    
    if annee is None:
        annee = str(datetime.now().year)
    
    url = f"https://ffn.extranat.fr/webffn/mtr_perfs.php?idact=mtr&go=clt&idsai={annee}&idtrt=str&idrch_id={id_club}"
    headers = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
    }

    try:
        response = requests.get(url, headers=headers, timeout=10)
        if response.status_code != 200:
            print(f"Erreur HTTP {response.status_code}")
            return []

        soup = BeautifulSoup(response.text, 'html.parser')
        table = soup.find('table')
        
        if not table:
            print("Aucun tableau de résultats trouvé sur la page.")
            return []

        qualifies = []
        lignes = table.find_all('tr')

        for ligne in lignes:
            cellules = ligne.find_all('td')
            if not cellules:
                continue

            td_nageur = cellules[0]
            texte_td = td_nageur.text.strip()
            
            # Ignorer la ligne si elle contient l'intitulé des championnats
            if "Championnats de France" in texte_td:
                continue

            # On vérifie que la cellule contient bien les éléments d'un nageur
            if td_nageur.find('span'):
                nageur_info = extraire_infos_nageur(td_nageur)
                
                # Sécurité supplémentaire : ignorer si aucun nom n'est extrait ou s'il s'agit d'un titre
                if not nageur_info["nom_prenom"] or "Championnats de France" in nageur_info["nom_prenom"]:
                    continue

                qualifies.append({
                    "nom_prenom": nageur_info["nom_prenom"],
                    "annee_naissance": nageur_info["annee_naissance"],
                    "genre": nageur_info["genre"],
                    "licence": nageur_info["licence"]
                })

        return qualifies

    except Exception as e:
        print(f"Erreur lors du scraping des qualifiés : {e}")
        return []
    
# Enregistrement des nageurs en base de donnée    
def enregistrer_nageurs_bdd(liste_nageurs: list) -> int:

    if not liste_nageurs:
        return 0

    valeurs = []
    for n in liste_nageurs:
        if n.get("licence") is None:
            continue

        valeurs.append({
            'licence': int(n['licence']),  # S'assure du format entier
            'nom_prenom': n['nom_prenom'],
            'annee_naissance': n['annee_naissance'],
            'genre': n['genre']
        })

    if not valeurs:
        return 0

    try:
        with db.session.no_autoflush:
            stmt = insert(Nageur).values(valeurs)
            
            stmt_upsert = stmt.on_conflict_do_update(
                index_elements=['licence'],
                set_={
                    'nom_prenom': stmt.excluded.nom_prenom,
                    'annee_naissance': stmt.excluded.annee_naissance,
                    'genre': stmt.excluded.genre
                }
            )
            db.session.execute(stmt_upsert)
            db.session.commit()
            return len(valeurs)

    except Exception as e:
        db.session.rollback()
        print(f"Erreur d'enregistrement BDD : {e}")
        return 0