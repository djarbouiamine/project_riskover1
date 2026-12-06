"""
planificateur.py - Etape 2 : le modele REMPLIT un plan JSON en choisissant dans le catalogue
semantique ; il n'ecrit jamais de SQL (catalogue.py l'ecrit et verifie chaque valeur).

    question
      -> cache : meme question + meme snapshot + meme catalogue -> meme plan -> meme chiffre
      -> double lecture : deux lecteurs remplissent le plan sans se voir
           une lecture = prompt (catalogue + regles + exemples) -> JSON -> compilation ;
           plan refuse (valeur inconnue...) -> le modele recoit la raison et se corrige
      -> les deux plans calculent-ils la meme chose ?
           oui -> plan retenu (et mis en cache)
           non -> on demande a l'utilisateur de choisir (aucun chiffre choisi en silence)
      -> hors catalogue -> la question ira au text-to-SQL libre, marquee « non verifie »

Un lecteur s'ecrit modele/variante[/think] :
    A = plan direct ; B = la question est d'abord reformulee (champ « lecture »), exemples
    dans un autre ordre. think : false / true (qwen3), low / medium / high (gpt-oss).

Usage (depuis rag_bancaire, tunnel ouvert) :
    python src/planificateur.py "Quelle est l'EAD brute des prets par continent ?"
    python src/planificateur.py "..." --simple          (une seule lecture)
    python src/planificateur.py "..." --sans-cache
    python src/planificateur.py --prompt B              (affiche le prompt, sans modele)
"""
from __future__ import annotations

import argparse
import concurrent.futures
import hashlib
import json
import re
import sys
import threading
import time
import unicodedata
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Dict, List, Optional

import requests

BASE_DIR = Path(__file__).resolve().parent.parent
if str(BASE_DIR) not in sys.path:
    sys.path.insert(0, str(BASE_DIR))

import config  # noqa: E402

try:
    from src import catalogue, guard, references, text2sql
    from src import catalogue_limyx as cat
    from src.check_sql import compare
except ImportError:  # lancement direct depuis src/
    import catalogue
    import catalogue_limyx as cat
    import guard
    import references
    import text2sql
    from check_sql import compare

MAX_CORRECTIONS = 2          # reponses corrigees apres la 1re (JSON illisible, plan refuse)
MAX_VALEURS_LISTEES = 40     # un axe avec plus de valeurs n'est pas liste dans le prompt
VARIANTES = ("A", "B")


# =============================================================================
#  1. Le format du plan (schema JSON pour la sortie structuree d'Ollama)
# =============================================================================
def schema_json(variante: str = "A") -> dict:
    """Schema du plan, construit depuis le catalogue : le modele ne peut ecrire que des noms
    qui existent. (Le schema aide ; la vraie garantie reste catalogue.compiler.)"""
    mesure = {"type": "string",
              "enum": [n for n, m in cat.MESURES.items() if not m.get("interne")]}
    axe = {"type": "string", "enum": list(cat.AXES)}
    props = {"lecture": {"type": "string"}} if variante == "B" else {}
    props.update({
        "hors_catalogue": {"type": "boolean"},
        "raison": {"type": "string"},
        "mesures": {"type": "array", "items": mesure},
        "axes": {"type": "array", "items": axe},
        "filtres": {"type": "array", "items": {
            "type": "object", "additionalProperties": False,
            "properties": {"axe": axe,
                           "op": {"type": "string",
                                  "enum": ["=", "<>", "vide", "renseigne", "contient"]},
                           "valeurs": {"type": "array", "items": {"type": "string"}}},
            "required": ["axe", "op", "valeurs"]}},
        "conditions": {"type": "array",
                       "items": {"type": "string", "enum": list(cat.CONDITIONS)}},
        "classement": {"anyOf": [{"type": "null"}, {
            "type": "object", "additionalProperties": False,
            "properties": {"mesure": mesure, "n": {"type": "integer"},
                           "ordre": {"type": "string", "enum": ["desc", "asc"]}},
            "required": ["mesure", "n", "ordre"]}]},
        "seuil": {"anyOf": [{"type": "null"}, {
            "type": "object", "additionalProperties": False,
            "properties": {"mesure": mesure,
                           "op": {"type": "string", "enum": sorted(catalogue.OPS_SEUIL)},
                           "valeur": {"type": "number"}},
            "required": ["mesure", "op", "valeur"]}]},
        "part_du_total": {"type": "boolean"},
        "synthese_classement": {"type": "boolean"},
        "compter": {"type": "boolean"},
        "moyenne_par": {"anyOf": [{"type": "null"}, {
            "type": "string", "enum": list(cat.AXES) + [catalogue.LIGNE]}]},
        "devise": {"anyOf": [{"type": "null"}, {"type": "string"}]},
    })
    requis = (["lecture"] if variante == "B" else []) + ["hors_catalogue", "mesures"]
    return {"type": "object", "properties": props, "required": requis,
            "additionalProperties": False}


def _json_plan(plan: dict, lecture: Optional[str] = None) -> str:
    """Plan en JSON compact, cles dans l'ordre du schema (comme le modele doit l'ecrire)."""
    d = {"lecture": lecture} if lecture is not None else {}
    d["hors_catalogue"] = bool(plan.get("hors_catalogue"))
    if plan.get("raison"):
        d["raison"] = plan["raison"]
    d["mesures"] = plan.get("mesures", [])
    for k in catalogue.CLES_PLAN[1:]:
        v = plan.get(k)
        if v not in (None, [], False, ""):
            d[k] = v
    return json.dumps(d, ensure_ascii=False)


# =============================================================================
#  2. Le prompt : catalogue + regles + exemples
# =============================================================================
def _f(axe, op, *valeurs):
    return {"axe": axe, "op": op, "valeurs": list(valeurs)}


# Exemples ecrits pour le prompt : AUCUN ne reprend une question des jeux de test (Ahmed, N,
# M) ; ils montrent chaque element du plan sur d'autres mesures, axes et valeurs.
EXEMPLES = [
    ("Quelle est l'EAD nette des titres pour chaque entité juridique ?",
     "EAD nette par entité juridique, titres (SECURITY) seulement.",
     {"mesures": ["ead_nette"], "axes": ["entite_juridique"],
      "filtres": [_f("type_instrument", "=", "SECURITY")]}),
    ("Quelles sont les trois régions de risque où l'exposition brute est la plus faible ?",
     "EAD brute par région du pays de risque, les 3 plus faibles.",
     {"mesures": ["ead_brute"], "axes": ["region_risque"],
      "classement": {"mesure": "ead_brute", "n": 3, "ordre": "asc"}}),
    ("Combien de pays de résidence dépassent 50 millions d'euros d'EAD nette ?",
     "Nombre de pays de résidence dont l'EAD nette dépasse 50 000 000 EUR.",
     {"mesures": ["ead_nette"], "axes": ["pays_residence"],
      "seuil": {"mesure": "ead_nette", "op": ">", "valeur": 50000000}, "compter": True}),
    ("Donne le montant hors bilan et le nombre de facilités accordées aux entreprises.",
     "Montant hors bilan et nombre d'instruments ; facilités (FACILITY) des contreparties "
     "de type entreprise (TK_CORP).",
     {"mesures": ["montant_hors_bilan", "nb_instruments"],
      "filtres": [_f("type_instrument", "=", "FACILITY"),
                  _f("type_contrepartie", "=", "TK_CORP")]}),
    ("Combien de contreparties actives de la section NACE K ont au moins une ligne "
     "d'exposition ?",
     "Nombre de contreparties actives du référentiel, section NACE K, ayant une exposition.",
     {"mesures": ["nb_contreparties"], "filtres": [_f("secteur_section", "=", "K")],
      "conditions": ["exposee"]}),
    ("Quelle part de l'EAD brute totale revient à chaque continent de risque ?",
     "EAD brute par continent du pays de risque, avec la part de chacun dans le total.",
     {"mesures": ["ead_brute"], "axes": ["continent_risque"], "part_du_total": True}),
    ("Pour le titre TK_SEC00003, donne l'EAD nette et le montant couvert par des sûretés.",
     "EAD nette et montant couvert par des sûretés de l'instrument TK_SEC00003.",
     {"mesures": ["ead_nette", "montant_suretes"],
      "filtres": [_f("instrument", "=", "TK_SEC00003")]}),
    ("Ensemble, les trois pays de risque où l'EAD brute est la plus forte pèsent combien "
     "dans le portefeuille ?",
     "Les 3 pays de risque à la plus forte EAD brute : leur total et sa part dans le total.",
     {"mesures": ["ead_brute"], "axes": ["pays_risque"],
      "classement": {"mesure": "ead_brute", "n": 3, "ordre": "desc"},
      "synthese_classement": True}),
    ("Pour TK_CP04321, donne l'EAD brute de tout son groupe (société mère et filiales).",
     "EAD brute de tout le groupe auquel appartient TK_CP04321 (tête et filiales).",
     {"mesures": ["ead_brute"], "filtres": [_f("groupe", "=", "TK_CP04321")]}),
    ("Top 5 des pays de résidence des débiteurs par montant de garanties allouées",
     "Montant alloué des garanties (GUARANTEE) par pays de résidence du débiteur, "
     "les 5 plus forts.",
     {"mesures": ["montant_alloue"], "axes": ["pays_residence"],
      "filtres": [_f("type_protection", "=", "GUARANTEE")],
      "classement": {"mesure": "montant_alloue", "n": 5, "ordre": "desc"}}),
    ("Combien de garants couvrent des débiteurs résidents en Italie ?",
     "Nombre de garants distincts de débiteurs résidant en Italie (IT).",
     {"mesures": ["nb_garants"], "filtres": [_f("pays_residence", "=", "IT")]}),
    ("Donne l'EAD brute des prêts exprimée en livres sterling.",
     "EAD brute des prêts (LOAN), montants convertis en GBP.",
     {"mesures": ["ead_brute"], "filtres": [_f("type_instrument", "=", "LOAN")],
      "devise": "GBP"}),
    ("Nombre de contreparties du référentiel sans code secteur",
     "Nombre de contreparties actives dont la classe NACE n'est pas renseignée.",
     {"mesures": ["nb_contreparties"], "filtres": [_f("secteur_classe", "vide")]}),
    ("Quelles divisions NACE ont plus de 100 lignes d'exposition sans garantie ?",
     "Nombre de lignes par division NACE, lignes sans garantie, seulement les divisions "
     "qui en ont plus de 100.",
     {"mesures": ["nb_lignes"], "axes": ["secteur_division"], "conditions": ["sans_garantie"],
      "seuil": {"mesure": "nb_lignes", "op": ">", "valeur": 100}}),
    ("Nombre de pays de résidence comptant au moins 10 contreparties exposées",
     "Nombre de pays de résidence dont le nombre de contreparties exposées est d'au moins 10.",
     {"mesures": ["nb_contreparties_exposees"], "axes": ["pays_residence"],
      "seuil": {"mesure": "nb_contreparties_exposees", "op": ">=", "valeur": 10},
      "compter": True}),
    ("EAD nette des contreparties dont le nom contient « Holding », hors Europe de l'Ouest",
     "EAD nette des contreparties dont le nom contient « Holding », région de résidence "
     "autre que WEU.",
     {"mesures": ["ead_nette"],
      "filtres": [_f("contrepartie", "contient", "Holding"),
                  _f("region_residence", "<>", "WEU")]}),
    ("Combien vaut une livre sterling en euros ?",
     "Taux de change de GBP vers EUR.",
     {"mesures": ["taux_change"],
      "filtres": [_f("devise_source", "=", "GBP"), _f("devise_cible", "=", "EUR")]}),
    ("Nombre de lignes et EAD brute par continent de résidence et par type de contrepartie",
     "Nombre de lignes et EAD brute, par continent de résidence et par type de contrepartie.",
     {"mesures": ["nb_lignes", "ead_brute"],
      "axes": ["continent_residence", "type_contrepartie"]}),
    ("Quel est le montant moyen au bilan d'un instrument, pour chaque type d'instrument ?",
     "Montant au bilan moyen par instrument, pour chaque type d'instrument.",
     {"mesures": ["montant_bilan"], "axes": ["type_instrument"], "moyenne_par": "instrument"}),
    ("Montant des garanties apportées par des garants résidant en Allemagne",
     "Montant alloué des garanties (GUARANTEE) dont le garant réside en Allemagne (DE).",
     {"mesures": ["montant_alloue"],
      "filtres": [_f("type_protection", "=", "GUARANTEE"), _f("pays_garant", "=", "DE")]}),
    ("Quel est le chiffre d'affaires moyen des entreprises clientes ?",
     "Chiffre d'affaires des contreparties : notion absente du catalogue.",
     {"hors_catalogue": True, "raison": "le chiffre d'affaires des contreparties n'est pas "
                                        "dans la base"}),
]

FORMAT_PLAN = """\
# LE PLAN : un objet JSON
- "hors_catalogue" : false ; true si la question sort du catalogue (règle 10), avec "raison".
- "mesures" : TOUS les chiffres demandés, d'une seule source.
- "axes" : SEULEMENT les regroupements demandés (« par X », « selon X », « pour chaque X »,
  « quels X... »), 3 au plus. Chaque axe ajoute une ligne par valeur : n'en mets aucun autre.
  Un complément qui dit QUEL attribut prendre n'est pas un axe de plus (« par région, d'après
  le pays de risque » -> region_risque seul).
- "filtres" : [{"axe": ..., "op": ..., "valeurs": [...]}]. op : "=" (l'une des valeurs),
  "<>" (aucune des valeurs), "vide" (non renseigné), "renseigne", "contient" (morceau du nom
  d'une contrepartie ou d'un garant). Plusieurs filtres se cumulent (ET). Chaque restriction
  de la question (type d'opération ou de protection, pays, secteur, devise...) devient un
  filtre ou une condition : sans filtre, le chiffre porte sur tout.
- "conditions" : conditions oui / non de la liste, seulement quand la question RESTREINT les
  lignes (« les prêts sans garantie », « les expositions qui ont une sûreté »). « Couvert par
  les sûretés et les garanties » après un montant ou un taux décrit la mesure de couverture
  (règle 2), ce n'est pas une condition.
- "classement" : {"mesure": ..., "n": N, "ordre": "desc" ou "asc"} pour « les N plus... »,
  « le plus... » (n = 1), « les moins... » (asc). L'axe classé est dans "axes". Les ex aequo
  sont gardés.
- "seuil" : {"mesure": ..., "op": ">", ">=", "<", "<=", "=" ou "<>", "valeur": nombre} :
  condition sur le chiffre de chaque groupe (il faut un axe).
- "part_du_total" : true pour « quelle part / quel pourcentage du total », de chaque groupe ou
  du sous-ensemble filtré.
- "synthese_classement" : true pour le poids cumulé des N premiers dans le total (une ligne :
  leur total, le total général, la part en %), avec "classement" et l'axe classé.
- "compter" : true pour « combien de X... » quand X est un axe et que la condition porte sur un
  chiffre de X (axe + seuil + compter).
- "moyenne_par" : pour une MOYENNE (« X moyen par Y », « en moyenne par Y ») : l'axe Y, ou
  "ligne" (par ligne, par exposition). Chaque mesure est calculée pour chaque Y puis moyennée ;
  le programme montre aussi le total et le nombre de Y. Y ne va pas dans "axes" (les axes
  restent les regroupements demandés). Sinon null.
- "devise" : devise de CONVERSION des montants (« exprimé en dollars », « converti en livres ») ;
  sinon null, les montants restent en euros.
Le programme ajoute seul le NOM de chaque valeur d'axe (nom de la contrepartie, du garant, du
pays, de l'entité...), la devise, le nombre de lignes, les composantes d'un ratio ou d'un
montant composé, le nombre de contreparties d'un groupe ou d'un nom.

# RÈGLES
1. « exposition », « EAD », « exposition nette » -> ead_nette ; « brute », « avant sûretés et
   garanties » -> ead_brute ; « exposition nette des débiteurs », « sans le risque reporté sur
   les garants » -> ead_nette_debiteurs.
2. Montant d'exposition couvert par des sûretés / par des garanties -> montant_suretes /
   montant_garanties (les deux s'ils sont demandés) ; couvert au total -> montant_couvert ;
   « taux de couverture », « part couverte en % » -> taux_couverture_pct.
3. Nombre de protections (sûretés, garanties) distinctes, montants alloués, garants, débiteurs
   couverts, risque transféré aux garants -> source protections ; « garanties » seules ->
   filtre type_protection = GUARANTEE, « sûretés » seules -> COLLATERAL, « protections » ou
   « sûretés et garanties » -> sans filtre. Elle a les MÊMES montants
   couverts (montant_alloue, avec filtre ou axe type_protection pour séparer sûretés et
   garanties) : si la question mêle montants couverts et nombres de protections, de garants
   ou de débiteurs, prends tout dans la source protections. Sur cette source,
   type_contrepartie, pays_residence... décrivent le DÉBITEUR couvert ; ce qui décrit le
   GARANT (« garants qui sont des banques », « garanties apportées par des garants
   allemands ») -> type_garant, pays_garant, garant.
4. Bilan : le MONTANT de la composante de bilan ou hors bilan d'une opération (ON_BALANCE_AMT,
   OFF_BALANCE_AMT) -> montant_bilan / montant_hors_bilan ; le rangement des TYPES
   d'instruments au bilan ou au hors-bilan (taxonomie) -> axe classe_bilan.
5. « combien de contreparties » (actives, du référentiel) -> nb_contreparties ; « contreparties
   ayant une exposition sur... » -> nb_contreparties_exposees ; nombre de prêts, de comptes,
   de titres, d'instruments -> nb_instruments. Pour COMPTER des X, prends la mesure nb_...,
   pas l'axe X (l'axe donnerait une ligne par X).
6. Pays, région, continent DE RÉSIDENCE de la contrepartie (« résidentes en », « contreparties
   françaises ») -> axes *_residence ; pays DE RISQUE -> axes *_risque.
7. Devise d'ORIGINE d'une opération (« libellée en ... ») -> filtre devise_origine ; montants
   à CONVERTIR (« exprimés en ... », « convertis en ... ») -> champ "devise".
8. « groupe », « consolidé », « tête de groupe », « filiales comprises » -> axe ou filtre groupe
   (valeur : une contrepartie du groupe) ; une contrepartie seule (« sans ses filiales ») ->
   contrepartie.
9. Valeurs : codes de la base (listes ci-dessus). Pays : code ISO à 2 lettres (Allemagne -> DE).
   NACE : section = lettre (C), division = 2 chiffres (10), groupe = 10.1, classe = 10.11.
   Contrepartie : TK_CP + 5 chiffres ; instrument : code court (TK_LN00001). Plusieurs valeurs
   dans un filtre donnent UN total pour l'ensemble ; mets aussi l'axe seulement si la question
   veut les valeurs une par une (« section par section », « pour chacun », « respectivement »).
10. Hors catalogue : si la question a besoin d'une notion ABSENTE (liste ci-dessous, ou toute
   notion sans mesure, axe ou condition), d'un autre snapshot ou d'une autre date, ou de
   mesures de deux sources, réponds {"hors_catalogue": true, "raison": "...", "mesures": []}.
   Ne remplace JAMAIS une notion absente par une notion voisine. Mais avant de conclure,
   cherche une COMBINAISON : « nombre de X par Y » = mesure nb_X + axe Y ; « combien de Y
   ont au moins N ... » = axe Y + seuil + compter. Le nom d'une contrepartie, d'un garant ou
   d'une entité n'est pas une notion absente : mets l'axe, le programme ajoute le nom.
"""

CONSIGNE_B = """\
Commence par "lecture" : la question reformulée en une phrase précise (chiffres demandés,
regroupement, filtres, classement), puis remplis le plan. La reformulation n'ajoute RIEN :
aucun regroupement, filtre ou chiffre que la question ne demande pas.
"""

_memo: Dict[tuple, object] = {}
_verrou = threading.RLock()        # reentrant : le prompt appelle valeurs_utilisees()


def _cle_base(db_path) -> tuple:
    p = Path(db_path or text2sql.DB_PATH)
    return str(p), p.stat().st_mtime if p.exists() else 0


def _memoriser(nom: str, db_path, calcul: Callable):
    cle = (nom,) + _cle_base(db_path)
    with _verrou:
        if cle not in _memo:
            _memo[cle] = calcul()
        return _memo[cle]


def valeurs_utilisees(db_path=None) -> Dict[str, list]:
    """Pour chaque axe a peu de valeurs : les codes UTILISES dans les donnees, avec leur
    libelle (calcule par le catalogue lui-meme, une fois par base)."""
    def calcul():
        premiere = {}
        for nom, m in cat.MESURES.items():
            premiere.setdefault(m["fait"], nom)
        out = {}
        con = text2sql.connect(db_path)
        try:
            for a, d in cat.AXES.items():
                if "instrument" == a or (d.get("etiquette") or ("",))[0] == "LM_REF_COUNTERPARTY":
                    continue                          # des milliers de codes
                fait = next(iter(d["par_fait"]))
                req = catalogue.compiler({"mesures": [premiere[fait]], "axes": [a]},
                                         db_path, verifier=False)
                lib = f"{a}_libelle" if d.get("etiquette") else "NULL"
                rows = con.execute(f"SELECT DISTINCT {a}, {lib} FROM ({req.sql}) "
                                   f"WHERE {a} IS NOT NULL").fetchmany(MAX_VALEURS_LISTEES + 1)
                if len(rows) <= MAX_VALEURS_LISTEES:
                    out[a] = sorted(rows, key=lambda r: str(r[0]))
        finally:
            con.close()
        return out
    return _memoriser("valeurs", db_path, calcul)


def _devises_conversion(db_path=None) -> List[str]:
    def calcul():
        con = text2sql.connect(db_path)
        try:
            return sorted(r[0] for r in con.execute(cat.DEVISES_CONVERSION))
        finally:
            con.close()
    return _memoriser("devises", db_path, calcul)


def texte_catalogue(db_path=None) -> str:
    lignes = ["# CATALOGUE", "", "## Mesures, par source (un plan n'utilise qu'UNE source)"]
    for fait, F in cat.FAITS.items():
        lignes.append(f"### Source « {fait} » : {F['libelle']}")
        for nom, m in cat.MESURES.items():
            if m["fait"] == fait and not m.get("interne"):   # interne : ajoutee par le code
                d = m.get("definition_modele") or m.get("definition", "")
                lignes.append(f"- {nom} : {m['libelle']}. {d}".rstrip())
    lignes += ["", "## Axes : regrouper (« par X ») ou filtrer [sources où l'axe existe]"]
    vals = valeurs_utilisees(db_path)
    for nom, a in cat.AXES.items():
        t = f"- {nom} [{', '.join(a['par_fait'])}] : {a['libelle']}"
        if a.get("etiquette"):
            t += " (+ nom affiché)"
        aide = a.get("aide", "")
        if aide:
            t += f" ; {aide}"
        v = vals.get(nom)
        if v and not all(str(c) in aide for c, _ in v):
            t += " ; valeurs : " + ", ".join(f"{c} ({l})" if l else str(c) for c, l in v)
        lignes.append(t)
    lignes += ["", "## Conditions oui / non (dans \"conditions\") [sources]"]
    for nom, c in cat.CONDITIONS.items():
        lignes.append(f"- {nom} [{', '.join(c['par_fait'])}] : {c['libelle']}")
    devises = _devises_conversion(db_path)
    lignes += ["", f"Conversion possible (champ \"devise\") vers : {', '.join(devises)}."]
    return "\n".join(lignes)


def _notions_absentes(db_path=None) -> str:
    regles = guard.rules_for(db_path or text2sql.DB_PATH) or {}
    lignes = [f"- {r['id'].replace('_', ' ').lower()} : {r['raison']}"
              for r in regles.get("hors_livraison", [])]
    return ("# NOTIONS ABSENTES de la base (-> hors_catalogue)\n" + "\n".join(lignes)
            if lignes else "")


def prompt_systeme(variante: str = "A", db_path=None) -> str:
    def calcul():
        exemples = EXEMPLES if variante == "A" else list(reversed(EXEMPLES))
        ex = "\n\n".join(f"Question : {q}\nPlan : "
                         + _json_plan(p, lecture if variante == "B" else None)
                         for q, lecture, p in exemples)
        morceaux = [
            "Tu traduis la question d'un analyste en PLAN JSON pour interroger les expositions "
            "de crédit d'une banque (base Limyx, un seul snapshot, montants en euros). Tu "
            "n'écris JAMAIS de SQL : tu CHOISIS des éléments du catalogue ci-dessous. Un "
            "programme écrit le SQL, vérifie chaque valeur et montre ton interprétation à "
            "l'analyste.",
            texte_catalogue(db_path), FORMAT_PLAN, _notions_absentes(db_path)]
        if variante == "B":
            morceaux.append(CONSIGNE_B)
        morceaux.append("# EXEMPLES\n" + ex)
        return "\n\n".join(m for m in morceaux if m)
    return _memoriser(f"prompt_{variante}", db_path, calcul)


def construire_messages(question: str, variante: str = "A", db_path=None) -> list:
    """Prompt systeme fixe (catalogue, regles, exemples) + la question. Les requetes de
    reference PROCHES (validees par un expert) sont ajoutees comme exemples."""
    exemples = ""
    for r in references.proches(question):
        exemples += (f"Question : {r['question']}\nPlan : "
                     + _json_plan({"hors_catalogue": False, **r["plan"]},
                                  r.get("interpretation") if variante == "B" else None)
                     + "\n\n")
    if exemples:
        exemples = "Questions proches déjà validées par un expert (exemples) :\n\n" + exemples
    return [{"role": "system", "content": prompt_systeme(variante, db_path)},
            {"role": "user", "content": f"{exemples}Question : {question.strip()}\nPlan :"}]


# =============================================================================
#  3. Une lecture : le modele remplit le plan, le catalogue le verifie
# =============================================================================
@dataclass
class Lecteur:
    modele: str
    variante: str = "A"
    think: object = None          # None = reglage du modele

    @classmethod
    def depuis_texte(cls, s: str) -> "Lecteur":
        """modele/variante[/think] ; le nom du modele peut lui-meme contenir des « / »."""
        morceaux = s.strip().split("/")
        think = None
        if len(morceaux) >= 3 and morceaux[-2].upper() in VARIANTES:
            think = text2sql._think_value(morceaux.pop())
        variante = "A"
        if len(morceaux) >= 2 and morceaux[-1].upper() in VARIANTES:
            variante = morceaux.pop().upper()
        return cls("/".join(morceaux), variante, think)

    def __str__(self) -> str:
        return f"{self.modele}/{self.variante}" + (
            "" if self.think is None else f"/{str(self.think).lower()}")


def lecteurs_config() -> List[Lecteur]:
    return [Lecteur.depuis_texte(s) for s in config.PLAN_LECTEURS.split(",") if s.strip()]


def appeler_ollama(modele: str, messages: list, schema=None, think=None) -> str:
    payload = {"model": modele, "messages": messages, "stream": False,
               "options": {"temperature": 0, "seed": 0, "num_ctx": text2sql.NUM_CTX}}
    if schema is not None:
        payload["format"] = schema
    if think is not None:
        payload["think"] = think
    r = requests.post(f"{text2sql.OLLAMA_URL}/api/chat", json=payload, timeout=300)
    r.raise_for_status()
    texte = r.json()["message"].get("content") or ""
    return re.sub(r"<think>.*?</think>", "", texte, flags=re.S).strip()


def extraire_json(texte: str) -> Optional[dict]:
    """Le premier objet JSON du texte (avec ou sans bloc ```json)."""
    texte = (texte or "").strip()
    try:
        d = json.loads(texte)
        return d if isinstance(d, dict) else None
    except json.JSONDecodeError:
        pass
    debut = texte.find("{")
    while debut != -1:
        prof, chaine, echap = 0, False, False
        for i in range(debut, len(texte)):
            ch = texte[i]
            if chaine:
                if echap:
                    echap = False
                elif ch == "\\":
                    echap = True
                elif ch == '"':
                    chaine = False
            elif ch == '"':
                chaine = True
            elif ch == "{":
                prof += 1
            elif ch == "}":
                prof -= 1
                if prof == 0:
                    try:
                        d = json.loads(texte[debut:i + 1])
                        if isinstance(d, dict):
                            return d
                    except json.JSONDecodeError:
                        pass
                    break
        debut = texte.find("{", debut + 1)
    return None


def _schema_demande(variante: str):
    fmt = (config.PLAN_FORMAT or "").strip().lower()
    if fmt == "schema":
        return schema_json(variante)
    return "json" if fmt == "json" else None


MESSAGE_REVOIR_HORS = (
    "Avant de conclure « hors catalogue », vérifie deux choses.\n"
    "1. Une COMBINAISON du catalogue suffit-elle ? « nombre de X par Y » = mesure nb_X + axe "
    "Y ; « combien de Y ont au moins N X » = axe Y + mesure nb_X + seuil (op \">=\", valeur "
    "N) + compter ; « les Y dont le chiffre dépasse... » = axe Y + seuil.\n"
    "2. Une SEULE source suffit-elle ? La source protections a aussi les montants couverts "
    "(montant_alloue, avec l'axe ou le filtre type_protection) : montants et nombres de "
    "protections, de garants ou de débiteurs s'y trouvent ensemble.\n"
    "3. Une MOYENNE (« X moyen par Y ») s'écrit avec \"moyenne_par\" : Y (ou \"ligne\").\n"
    "Si oui, donne le plan. Si une notion manque vraiment (règle 10 : ne la remplace jamais "
    "par une notion voisine), renvoie exactement le même JSON.")


def _message_trop_long(plan: dict, nb: int) -> str:
    axes = ", ".join(plan["axes"]) or "aucun axe"
    return (f"Ce plan donne {nb} lignes, une par valeur des axes ({axes}). Garde un axe "
            "seulement si la question demande ce regroupement : pour COMPTER des X, la mesure "
            "nb_... suffit, sans l'axe X ; un complément qui précise un attribut n'est pas un "
            "axe. Si la question demande bien chacun de ces axes, renvoie exactement le même "
            "plan.")


# Regles de lecture appliquees par le PROGRAMME au plan de chaque lecteur. Elles visent des
# erreurs que le modele fait parfois toujours de la meme facon : les deux lecteurs peuvent
# alors se tromper ENSEMBLE, et la double lecture ne le verrait pas.
_DETAIL = re.compile(
    r"\b(\w+) par \1\b|\bune? par une?\b|\bchacune?s?\b|\bchaque\b|\brespectivement\b"
    r"|\bseparement\b|\bdetail|\brepartit|\brepartition|\bventil|\bcompar|\bdistingu"
    r"|\blequel|\blaquelle|\blesquel"
    r"|\bpar (?:pays|sections?|divisions?|groupes?|classes?|regions?|continents?|devises?"
    r"|types?|secteurs?|entites?|contreparties?|garants?|instruments?|monnaies?)\b")
_ATTRIBUT_PAYS = re.compile(            # « par continent, selon le pays de résidence »
    r"\b(?:selon|d'apres|en fonction d[eu]|sur la base d[eu]|a partir d[eu]|au sens d[eu])"
    r"\s+(?:l'|le |la |les |du |des )?pays\b")
_PAR_PAYS = re.compile(r"\bpar pays\b|\bpays par pays\b|\bchaque pays\b")
_SURETE = re.compile(r"\bsuretes?\b|\bcollaterals?\b")
_GARANTIE = re.compile(r"\bgaranties?\b|\bgarants?\b")
MESURES_PROTECTION_TYPEES = ("montant_alloue", "nb_protections", "nb_expositions_couvertes",
                             "nb_debiteurs_couverts")


def regles_lecture(question: str, plan: dict) -> List[str]:
    """Corrige le plan brut EN PLACE et renvoie les regles appliquees.
    1. Plusieurs valeurs dans un filtre « = » donnent UN total : l'axe du meme nom est
       retire, sauf si la question veut les valeurs une par une (« pays par pays »,
       « chacun », « respectivement », « par pays »...) ou si l'axe sert a classer, a
       filtrer sur un seuil ou a compter.
    2. Source protections : « sûretés » seules -> filtre type_protection = COLLATERAL,
       « garanties » (ou « garants ») seules -> GUARANTEE ; pour les montants alloues et
       les nombres de protections, d'expositions ou de debiteurs couverts.
    3. « par continent, selon le pays de résidence » : le pays dit QUEL attribut prendre
       (résidence ou risque), ce n'est pas un regroupement de plus -> l'axe pays est
       retire s'il accompagne la region ou le continent de la meme famille."""
    notes: List[str] = []
    q = text2sql.norm(question) or ""
    filtres = [f for f in plan.get("filtres") or [] if isinstance(f, dict)]
    axes = plan.get("axes")
    if isinstance(axes, list) and _ATTRIBUT_PAYS.search(q) and not _PAR_PAYS.search(q):
        for famille in ("residence", "risque"):
            pays = f"pays_{famille}"
            if pays in axes and any(f"{n}_{famille}" in axes for n in ("region", "continent")):
                axes.remove(pays)
                notes.append(f"axe {pays} retiré : « selon le pays » précise l'attribut, ce "
                             "n'est pas un regroupement de plus")
    if isinstance(axes, list) and axes and not _DETAIL.search(q) and not any(
            plan.get(k) for k in ("classement", "seuil", "compter", "synthese_classement")):
        for f in filtres:
            vals = f.get("valeurs")
            if (f.get("op") == "=" and isinstance(vals, list) and len(vals) >= 2
                    and f.get("axe") in axes):
                axes.remove(f["axe"])
                notes.append(f"un seul total pour {f['axe']} = {', '.join(map(str, vals))} "
                             "(la question ne demande pas le détail valeur par valeur)")
    mesures = plan.get("mesures")
    if (isinstance(mesures, list) and mesures
            and all(isinstance(m, str) and cat.MESURES.get(m, {}).get("fait") == "protections"
                    for m in mesures)
            and any(m in MESURES_PROTECTION_TYPEES for m in mesures)
            and "type_protection" not in (axes if isinstance(axes, list) else [])
            and not any(f.get("axe") == "type_protection" for f in filtres)):
        s, g = bool(_SURETE.search(q)), bool(_GARANTIE.search(q))
        if s != g:
            val = "COLLATERAL" if s else "GUARANTEE"
            plan["filtres"] = filtres + [{"axe": "type_protection", "op": "=", "valeurs": [val]}]
            notes.append(f"filtre type_protection = {val} (la question ne parle que de "
                         f"{'sûretés' if s else 'garanties'})")
    return notes


# Controle de COUVERTURE : ce que la question demande, le plan le calcule-t-il ? Faute de
# mieux, un lecteur remplace parfois une notion par sa voisine (« moyenne » -> le total,
# « garants qui sont des banques » -> les DEBITEURS qui sont des banques) et l'autre lecteur
# fait souvent pareil : la double lecture ne le voit pas, les mots de la question si.
#   absent    notion que le catalogue n'a pas (mediane...) : hors catalogue tout de suite
#   bloquant  le lecteur revoit son plan UNE fois ; toujours incomplet -> hors catalogue
#   doute     le lecteur revoit son plan UNE fois ; s'il le garde, l'analyste confirme
_STATISTIQUE = re.compile(r"\bmedian|\becarts?[- ]types?\b|\bvariances?\b|\bquartiles?\b"
                          r"|\b(?:per)?centiles?\b|\bdeciles?\b|\bquantiles?\b|\bvolatilite")
_MOYENNE = re.compile(r"\bmoyen(?:ne)?s?\b")
_PART = re.compile(r"(?<!\ba )\bpart (?:de |du |des |d')|\bpourcentage|\bproportion"
                   r"|\bquote-part|\ben %|\bpoids\b")
_GARANT = re.compile(
    r"\bgarants?\b|\bgaranti(?:e|es|s)? par (?:des|les|une?|la|le|l')\b"
    r"|\bgaranties? (?:donnee|fournie|emise|accordee|apportee|octroyee|consentie)s? par\b"
    r"|\bgaranties? recues? (?:de|d'|des|aupres)")
_DEBITEUR = re.compile(r"\bdebiteurs?\b|\bemprunteurs?\b|\bbeneficiaires?\b")
# attribut du debiteur -> le meme pour le garant (source protections), s'il existe
AXES_DEBITEUR = {"type_contrepartie": "type_garant", "pays_residence": "pays_garant",
                 "contrepartie": "garant", "region_residence": None,
                 "continent_residence": None, "ue_residence": None, "ocde_residence": None,
                 "groupe": None}
AXES_GARANT = ("garant", "type_garant", "pays_garant")
# negation (« aucune exposition », « sans société mère », « pas couvertes par une garantie »)
# portant sur une notion qui a une condition contraire dans le catalogue
_NEGATION = re.compile(
    # « sans ses filiales » : le perimetre d'un groupe (filtre contrepartie), pas une condition
    r"\b(?:sans|aucune?s?|pas|non|jamais|ni)\b(?!\W+(?:ses|leurs?|son|sa)\b)(?:\W+\w+){0,3}?\W+"
    r"(?:expos|garant|surete|collateral|couvert|meres?\b|parent|filiale)\w*")
# mot nie -> conditions contraires candidates (quand le plan n'a pas de condition positive)
NEGATION_CANDIDATS = (
    (re.compile(r"expos"), ("non_exposee",)),
    (re.compile(r"garant(?:e|es|s)?\b"), ("non_garant",)),
    (re.compile(r"garanti"), ("non_couverte_par_garantie", "sans_garantie")),
    (re.compile(r"surete|collateral"), ("non_couverte_par_surete", "sans_surete")),
    (re.compile(r"meres?\b|parent"), ("sans_mere",)),
    # « ne sont pas des filiales » : pas de mere ; « aucune filiale », « pas de filiale » :
    # pas de filiale
    (re.compile(r"\b(?:pas|non)\W+(?:des\W+|une\W+)?filiales?\b"), ("sans_mere",)),
    (re.compile(r"\b(?:aucune?s?|sans|pas|ni)\W+(?:de\W+|d\W+)?filiales?\b"), ("sans_filiale",)),
)
CONDITIONS_NEGATIVES = set(cat.CONTRAIRES_NOMS.values())

MESSAGE_MOYENNE = (
    "La question demande une MOYENNE : ton plan ne la calcule pas (il donne des totaux). "
    "Utilise \"moyenne_par\" : l'axe sur lequel porte la moyenne (« moyenne par contrepartie » "
    "-> \"contrepartie\" ; par ligne ou par exposition -> \"ligne\"). Si la moyenne ne peut pas "
    "s'exprimer ainsi, réponds hors_catalogue.")
MESSAGE_PART = (
    "La question demande une PART ou un POURCENTAGE : ton plan ne le calcule pas. Utilise "
    "\"part_du_total\" (part de chaque groupe, ou du sous-ensemble filtré, dans le total), "
    "\"synthese_classement\" (poids des N premiers) ou une mesure en % (taux de couverture). "
    "Si ce n'est pas possible, réponds hors_catalogue.")
MESSAGE_GARANT = (
    "La question parle du GARANT, mais ton plan filtre ou regroupe sur le DÉBITEUR ({axes}) : "
    "type_contrepartie, pays_residence, contrepartie... décrivent la contrepartie exposée ou "
    "couverte. Le garant a ses propres axes dans la source protections : type_garant, "
    "pays_garant, garant. Si l'attribut porte bien sur le débiteur, renvoie exactement le même "
    "plan.")


# « quelle part ... les entreprises ? » : la part d'UN sous-ensemble (un filtre), pas celle de
# chaque groupe (sauf « par X », « chaque », « répartition »... : _DETAIL)
_UNE_PART = re.compile(r"\bquelle (?:est la )?(?:part|proportion)\b|\bquel (?:est le )?"
                       r"(?:pourcentage|poids)\b")
MESSAGE_UNE_PART = (
    "La question demande UNE part (celle d'un sous-ensemble précis) : ton plan donne la part de "
    "CHAQUE groupe de « {axes} ». Si la question vise un groupe précis, mets-le en FILTRE "
    "(\"op\": \"=\") et retire l'axe ; si elle demande bien la part de chaque groupe, renvoie "
    "exactement le même plan.")
# mention niee (« hors dérivés », « autres que les banques ») : filtre "!=" propose
_HORS = re.compile(r"\b(?:hors|sauf|autres? que|excepte|exclu\w*|non)\W+(?:\w+\W+){0,2}$")
MESSAGE_VALEUR = (
    "La question NOMME {mots}, mais ton plan ne filtre ni ne regroupe sur {axes} : le chiffre "
    "porte alors sur TOUT le périmètre. Si la question vise seulement ce sous-ensemble, ajoute "
    "le filtre ({filtres}) ; pour « hors », « sauf », « autres que », utilise \"op\": \"!=\". "
    "Si le mot ne désigne pas ce sous-ensemble, renvoie exactement le même plan.")
MESSAGE_NEGATION = (
    "La question contient une NÉGATION (« {mots} ») mais ton plan n'a aucune condition "
    "négative{positives}. Pour « sans », « aucun », « pas de », « non », utilise la condition "
    "CONTRAIRE du catalogue : {liste}. Ne remplace pas la négation par un filtre « non "
    "renseigné ». Si la négation ne porte sur aucune de ces conditions, renvoie exactement le "
    "même plan.")


def couverture(question: str, p: dict) -> Optional[dict]:
    """Ce que la question demande et que le plan compile p ne calcule pas : None si rien,
    sinon {"gravite", "raison", "message"} (message renvoye au lecteur)."""
    q = text2sql.norm(question) or ""
    types = {cat.MESURES[m]["type"] for m in p["mesures"]}
    libelles = " ".join(cat.MESURES[m]["libelle"] for m in p["mesures"])
    if _STATISTIQUE.search(q):
        return {"gravite": "absent", "message": "",
                "raison": "la question demande une statistique (médiane, écart-type, "
                          "quantile...) que le catalogue ne calcule pas"}
    if (_MOYENNE.search(q) and not p.get("moyenne_par") and not types & {"pct", "taux"}
            and "moyen" not in libelles):
        return {"gravite": "bloquant", "message": MESSAGE_MOYENNE,
                "raison": "la question demande une moyenne, que le plan ne calcule pas"}
    if _PART.search(q) and not (p["part_du_total"] or p["synthese_classement"] or "pct" in types):
        return {"gravite": "bloquant", "message": MESSAGE_PART,
                "raison": "la question demande une part ou un pourcentage, que le plan ne "
                          "calcule pas"}
    if p.get("_fait") in ("expositions", "protections") and _GARANT.search(q) \
            and not _DEBITEUR.search(q):
        utilises = set(p["axes"]) | {f["axe"] for f in p["filtres"]}
        debiteur = sorted(utilises & set(AXES_DEBITEUR))
        if debiteur and not utilises & set(AXES_GARANT):
            return {"gravite": "doute", "type": "garant",
                    "message": MESSAGE_GARANT.format(axes=", ".join(debiteur)),
                    "raison": "la question parle du garant, le plan porte sur le débiteur ("
                              + ", ".join(debiteur) + ")"}
    filtres_axes = {f["axe"] for f in p["filtres"]}
    if (_UNE_PART.search(q) and p["part_du_total"] and p["axes"] and not _DETAIL.search(q)
            and not p["classement"] and not set(p["axes"]) & filtres_axes):
        axes = ", ".join(catalogue.libelle_axe(a, p.get("_fait")) for a in p["axes"])
        return {"gravite": "doute", "type": "une_part", "message": MESSAGE_UNE_PART.format(axes=axes),
                "raison": f"la question demande une part, le plan donne celle de chaque groupe "
                          f"({axes})"}
    neg = _NEGATION.search(q)
    if neg and not set(p["conditions"]) & CONDITIONS_NEGATIVES:
        dispo = [c for c in sorted(CONDITIONS_NEGATIVES)
                 if p.get("_fait") in cat.CONDITIONS[c]["par_fait"]]
        if dispo:
            positives = [c for c in p["conditions"] if c in cat.CONTRAIRES_NOMS]
            cites = _extrait(question, neg.group(0))       # avec ses accents
            return {"gravite": "doute", "type": "negation", "mots": neg.group(0),
                    # la suite de la phrase (« pas couvertes par une sûreté ») : les candidats
                    "contexte": " ".join(q[neg.start():].split()[:7]),
                    "message": MESSAGE_NEGATION.format(
                        mots=cites,
                        positives=(f" (seulement {', '.join(positives)})" if positives else ""),
                        liste=", ".join(f"{c} ({cat.CONDITIONS[c]['libelle']})" for c in dispo)),
                    "raison": f"la question contient une négation (« {cites} »), le plan "
                              "n'a aucune condition négative"}
    oubliees = valeurs_oubliees(q, p)
    if oubliees:
        mots = ", ".join(f"« {_extrait(question, v['mot'])} »" for v in oubliees)
        axes = ", ".join(dict.fromkeys(
            " ou ".join(catalogue.libelle_axe(a, p.get("_fait")) for a in v["axes"])
            for v in oubliees))
        filtres = " ; ".join(" ou ".join(v["axes"]) + (f" {v['op']} {v['valeur']}"
                                                         if v["valeur"] else "")
                             for v in oubliees)
        return {"gravite": "doute", "type": "valeur", "valeurs": oubliees,
                "message": MESSAGE_VALEUR.format(mots=mots, axes=axes, filtres=filtres),
                "raison": f"la question nomme {mots}, le plan ne filtre pas sur : {axes}"}
    return None


def _extrait(question: str, mot: str) -> str:
    """Le passage de la question d'origine (avec ses accents) que norm() a rendu par mot :
    c'est lui qu'on cite a l'utilisateur et au lecteur."""
    garde, pos = [], []
    for i, ch in enumerate(question.lower()):
        for c in unicodedata.normalize("NFD", ch):
            if unicodedata.category(c) != "Mn":
                garde.append(c)
                pos.append(i)
    j = "".join(garde).find(mot)
    return question[pos[j]:pos[j + len(mot) - 1] + 1] if j >= 0 and mot else mot


def valeurs_oubliees(q: str, p: dict) -> List[dict]:
    """Les valeurs que la question (normalisee) NOMME (cat.VALEURS_NOMMEES) et dont le plan
    compile p ne porte pas l'axe, ni un axe qui tranche deja (contrepartie precise...)."""
    fait = p.get("_fait")
    utilises = set(p["axes"]) | {f["axe"] for f in p["filtres"]}
    out = []
    for motif, axe, valeur, equivalents, tranchent in cat.VALEURS_NOMMEES:
        m = re.search(motif, q)
        if (not m or fait not in cat.AXES[axe]["par_fait"]
                or utilises & ({axe} | set(equivalents) | set(tranchent))):
            continue
        axes = [a for a in (axe,) + tuple(equivalents) if fait in cat.AXES[a]["par_fait"]]
        out.append({"mot": m.group(0), "axe": axe, "valeur": valeur, "axes": axes,
                    "op": "!=" if _HORS.search(q[:m.start()]) else "="})
    return out


def _lecture_garant(p: dict, db_path=None) -> List[dict]:
    """Le meme plan avec les attributs du GARANT a la place de ceux du debiteur (source
    protections) : proposee a l'analyste a cote de la lecture « debiteur »."""
    if p.get("_fait") != "protections":
        return []
    q = catalogue.plan_propre(p)
    axes = [AXES_DEBITEUR.get(a) or a for a in q["axes"]]
    filtres = [{**f, "axe": AXES_DEBITEUR.get(f["axe"]) or f["axe"]} for f in q["filtres"]]
    if axes == q["axes"] and filtres == q["filtres"]:
        return []
    try:
        req = catalogue.compiler({**q, "axes": axes, "filtres": filtres}, db_path)
        resultat = catalogue.executer(req, db_path)
    except catalogue.PlanInvalide:
        return []
    return [{"label": req.interpretation, "plan": catalogue.plan_propre(req.plan),
             "requete": req, "resultat": resultat}]


def _lecture_contraire(p: dict, mots: str, db_path=None) -> List[dict]:
    """Le meme plan avec la condition CONTRAIRE que designent les mots nies (« aucune
    exposition » -> non_exposee, qui remplace exposee si le plan l'avait) ; mots inconnus :
    chaque condition positive du plan inversee. Proposee a l'analyste a cote du plan."""
    q = catalogue.plan_propre(p)
    conds = q["conditions"] or []
    positive_de = {n: c for c, n in cat.CONTRAIRES_NOMS.items()}
    variantes = [[c for c in conds if c != positive_de.get(n)] + [n]
                 for motif, noms in NEGATION_CANDIDATS if motif.search(mots)
                 for n in noms if p.get("_fait") in cat.CONDITIONS[n]["par_fait"]]
    if not variantes:
        variantes = [[cat.CONTRAIRES_NOMS[c] if c == x else c for c in conds]
                     for x in conds if x in cat.CONTRAIRES_NOMS]
    out = []
    for v in variantes:
        try:
            req = catalogue.compiler({**q, "conditions": v}, db_path)
            out.append({"label": req.interpretation, "plan": catalogue.plan_propre(req.plan),
                        "requete": req, "resultat": catalogue.executer(req, db_path)})
        except catalogue.PlanInvalide:
            continue
    return out


def _lecture_valeur(p: dict, valeurs: List[dict], db_path=None) -> List[dict]:
    """Le meme plan avec le filtre de chaque valeur nommee (« des dérivés » -> type_instrument
    = DERIVATIVE) ; rien pour un axe ambigu (UE de residence ou de risque ; « les banques »
    sur la source protections : debiteur ou garant)."""
    filtres = [{"axe": v["axe"], "op": v["op"], "valeurs": [v["valeur"]]}
               for v in valeurs if v["valeur"] and len(v["axes"]) == 1]
    if not filtres:
        return []
    q = catalogue.plan_propre(p)
    try:
        req = catalogue.compiler({**q, "filtres": list(q["filtres"]) + filtres}, db_path)
        resultat = catalogue.executer(req, db_path)
    except catalogue.PlanInvalide:
        return []
    return [{"label": req.interpretation, "plan": catalogue.plan_propre(req.plan),
             "requete": req, "resultat": resultat}]


def _alternatives(manque: Optional[dict], p: dict, db_path=None) -> List[dict]:
    """Lectures proposees a cote d'un plan maintenu malgre un doute de couverture."""
    if not manque:
        return []
    if manque.get("type") == "garant":
        return _lecture_garant(p, db_path)
    if manque.get("type") == "negation":
        return _lecture_contraire(p, manque.get("contexte") or manque.get("mots", ""), db_path)
    if manque.get("type") == "valeur":
        return _lecture_valeur(p, manque["valeurs"], db_path)
    return []


def lire(question: str, lecteur: Lecteur, db_path=None, llm: Callable = None) -> dict:
    """Une lecture. statut : 'plan' (compile et verifie), 'hors_catalogue' (le modele le
    dit), 'erreur' (aucun plan valide apres les corrections)."""
    llm = llm or appeler_ollama
    t0 = time.time()
    messages = construire_messages(question, lecteur.variante, db_path)
    schema = _schema_demande(lecteur.variante)
    res = {"lecteur": str(lecteur), "statut": "erreur", "plan": None, "requete": None,
           "resultat": None, "lecture": "", "raison": "", "corrections": 0, "brut": [],
           "regles": [], "doute": "", "alternatives": []}
    signale = False                  # resultat trop long deja signale au modele
    revu = False                     # « hors catalogue » deja revu une fois par le modele
    couvert = False                  # plan incomplet (couverture) deja signale au modele
    for essai in range(MAX_CORRECTIONS + 1):
        texte = llm(lecteur.modele, messages, schema=schema, think=lecteur.think)
        res["brut"].append(texte)
        plan = extraire_json(texte)
        if plan is None:
            res["raison"] = "réponse illisible (pas d'objet JSON)"
            message = "Réponds uniquement par l'objet JSON du plan."
            schema = None        # si le format impose gene ce modele : essai suivant sans
        else:
            res["lecture"] = str(plan.get("lecture") or "").strip()
            if plan.get("hors_catalogue") is True or str(plan.get("hors_catalogue")).lower() == "true":
                raison = str(plan.get("raison") or "").strip() or "hors catalogue"
                # Le modele conclut parfois trop vite : une combinaison (axe + seuil +
                # compter) ou la source protections suffisait. Il revoit UNE fois (pas apres
                # un plan incomplet : il vient de dire que la notion manque).
                if not revu and not couvert and essai < MAX_CORRECTIONS:
                    revu = True
                    res["raison"] = raison
                    message = MESSAGE_REVOIR_HORS
                else:
                    res.update(statut="hors_catalogue", raison=raison)
                    break
            else:
                try:
                    res["regles"] = regles_lecture(question, plan)
                    req = catalogue.compiler(plan, db_path)
                except catalogue.PlanInvalide as e:
                    res["raison"] = str(e)
                    message = (f"Plan refusé : {e}\nCorrige le plan (même format JSON). Si la "
                               "question ne peut pas s'exprimer avec le catalogue, réponds "
                               '{"hors_catalogue": true, "raison": "...", "mesures": []}.')
                else:
                    # Couverture : le plan calcule-t-il tout ce que la question demande ?
                    manque = couverture(question, req.plan)
                    gravite = manque["gravite"] if manque else ""
                    if gravite == "absent" or (gravite == "bloquant" and (
                            couvert or essai >= MAX_CORRECTIONS)):
                        res.update(statut="hors_catalogue", raison=manque["raison"])
                        break
                    if manque and not couvert and essai < MAX_CORRECTIONS:
                        couvert = True
                        res["raison"] = manque["raison"]
                        message = manque["message"]
                    else:
                        # doute maintenu par le lecteur : l'analyste confirmera (avec la
                        # lecture « garant » ou « contraire » a cote quand elle existe)
                        res["doute"] = manque["raison"] if manque else ""
                        res["alternatives"] = _alternatives(manque, req.plan, db_path)
                        # Controle de vraisemblance : un resultat trop long pour etre affiche
                        # vient presque toujours d'un axe que la question ne demande pas. Le
                        # modele revoit son plan UNE fois ; s'il le garde, on l'accepte.
                        resultat = catalogue.executer(req, db_path)
                        if resultat["tronque"] and not signale and essai < MAX_CORRECTIONS:
                            signale = True
                            res["raison"] = f"{resultat['nb_total']} lignes"
                            message = _message_trop_long(req.plan, resultat["nb_total"])
                        else:
                            res.update(statut="plan", plan=catalogue.plan_propre(req.plan),
                                       requete=req, resultat=resultat, raison="")
                            break
        if essai < MAX_CORRECTIONS:
            res["corrections"] += 1
            messages = messages + [{"role": "assistant", "content": texte},
                                   {"role": "user", "content": message}]
    res["duree"] = round(time.time() - t0, 1)
    return res


# =============================================================================
#  4. Double lecture : les deux plans calculent-ils la meme chose ?
# =============================================================================
def _signature(p: dict) -> str:
    """Tout le plan sauf les mesures (comparees a part : une mesure en plus ne change pas
    les chiffres demandes)."""
    return json.dumps({
        "axes": sorted(p["axes"]),
        "filtres": sorted([f["axe"], f["op"], sorted(f["valeurs"])] for f in p["filtres"]),
        "conditions": sorted(p["conditions"]),
        "classement": p["classement"], "seuil": p["seuil"],
        "part": p["part_du_total"], "synthese": p["synthese_classement"],
        "compter": p["compter"], "moyenne": p.get("moyenne_par"), "devise": p["devise"]},
        sort_keys=True)


def _demande(res: dict, plan: dict) -> dict:
    """Le resultat sans les colonnes de contexte ajoutees par le programme (nombre de lignes,
    nombre de contreparties d'un ensemble) : elles ne sont pas la reponse demandee."""
    auto = ({"nb_lignes"} | {F[k] for F in cat.FAITS.values()
                             for k in ("perimetre", "origine") if F.get(k)})
    garder = [i for i, c in enumerate(res["cols"]) if c not in auto or c in plan["mesures"]]
    return {"cols": [res["cols"][i] for i in garder],
            "rows": [tuple(r[i] for i in garder) for r in res["rows"]]}


def _resultat_inclus(a: dict, b: dict) -> bool:
    """Toutes les colonnes et lignes du resultat a se retrouvent dans b."""
    q = {"colonnes": a["cols"], "lignes": [list(r) for r in a["rows"]], "ordre": False}
    return compare(q, b["cols"], b["rows"])[0]


def concordance(l1: dict, l2: dict, db_path=None) -> Optional[dict]:
    """La lecture a retenir si les deux plans donnent les memes chiffres (la plus complete),
    sinon None."""
    p1, p2 = l1["plan"], l2["plan"]
    m1, m2 = set(p1["mesures"]), set(p2["mesures"])
    if _signature(p1) == _signature(p2) and (m1 <= m2 or m2 <= m1):
        return l2 if len(m2) > len(m1) else l1
    # plans ecrits differemment : on compare les chiffres demandes eux-memes
    r1 = l1.get("resultat") or catalogue.executer(l1["requete"], db_path)
    r2 = l2.get("resultat") or catalogue.executer(l2["requete"], db_path)
    if r1["tronque"] or r2["tronque"]:
        return None
    r1, r2 = _demande(r1, p1), _demande(r2, p2)
    if _resultat_inclus(r1, r2):
        return l2
    if _resultat_inclus(r2, r1):
        return l1
    return None


QUESTION_DESACCORD = ("J'ai compris votre question de plusieurs façons, qui ne donnent pas les "
                      "mêmes chiffres. Laquelle voulez-vous ?")
QUESTION_DOUTE = "Je ne suis pas sûr d'avoir compris votre question. Est-ce bien ceci ?"


def decider(lectures: List[dict], db_path=None) -> dict:
    """statut 'plan' (lecture unique, ou lectures concordantes), 'desaccord' (l'utilisateur
    choisit), 'hors_catalogue' (aucun plan : la question ira au text-to-SQL libre)."""
    plans = [l for l in lectures if l["statut"] == "plan"]
    if not plans:
        raisons = [l["raison"] for l in lectures if l["raison"]]
        return {"statut": "hors_catalogue",
                "raison": " ; ".join(dict.fromkeys(raisons)) or "hors catalogue"}
    # un doute de couverture (garant / debiteur) : l'analyste confirme, meme si tous les
    # lecteurs sont d'accord
    doutes = sorted({l["doute"] for l in plans if l.get("doute")})
    if len(lectures) == 1 and not doutes:
        return {"statut": "plan", "source": "lecture_simple", "plan": plans[0]["plan"],
                "requete": plans[0]["requete"], "resultat": plans[0].get("resultat"),
                "regles": plans[0].get("regles", [])}
    if len(plans) == len(lectures) and not doutes:
        retenue = plans[0]
        for autre in plans[1:]:
            retenue = concordance(retenue, autre, db_path)
            if retenue is None:
                break
        if retenue is not None:
            return {"statut": "plan", "source": "double_lecture", "plan": retenue["plan"],
                    "requete": retenue["requete"], "resultat": retenue.get("resultat"),
                    "regles": sorted({r for l in plans for r in l.get("regles", [])})}
    choix, vus = [], set()
    for l in plans:
        lecture = {"label": l["requete"].interpretation, "plan": l["plan"],
                   "requete": l["requete"], "resultat": l.get("resultat")}
        for c in [lecture] + list(l.get("alternatives") or []):
            if c["requete"].sql not in vus:
                vus.add(c["requete"].sql)
                choix.append(c)
    autres = [f"{l['lecteur']} : {l['statut']} ({l['raison']})"
              for l in lectures if l["statut"] != "plan"]
    return {"statut": "desaccord", "choix": choix,
            "question_a_poser": QUESTION_DESACCORD if len(choix) > 1 else QUESTION_DOUTE,
            "raison": " ; ".join(autres + doutes) or "lectures différentes"}


# =============================================================================
#  5. Cache : meme question -> meme plan (par snapshot et version du catalogue)
# =============================================================================
def empreinte(db_path=None) -> str:
    """Snapshot(s) de la base + version du catalogue : si l'un change, le cache est ignore."""
    def calcul():
        con = text2sql.connect(db_path)
        try:
            snaps = sorted(str(r[0]) for r in con.execute(
                f"SELECT DISTINCT SNAPSHOT_KEY FROM {cat.FAITS['expositions']['table']}"))
        finally:
            con.close()
        version = hashlib.sha1(Path(cat.__file__).read_bytes()).hexdigest()[:12]
        return f"{'+'.join(snaps)}|catalogue {version}"
    return _memoriser("empreinte", db_path, calcul)


class CachePlans:
    def __init__(self, chemin: Path):
        self.chemin = Path(chemin)
        self._entrees: Optional[dict] = None

    @staticmethod
    def cle(question: str) -> str:
        s = text2sql.norm(question).replace("’", "'").replace("«", '"').replace("»", '"')
        return re.sub(r"[\s?!.;:]+$", "", re.sub(r"\s+", " ", s))

    def _charger(self) -> dict:
        if self._entrees is None:
            try:
                self._entrees = json.loads(self.chemin.read_text(encoding="utf-8"))["entrees"]
            except (OSError, ValueError, KeyError):
                self._entrees = {}
        return self._entrees

    def lire(self, question: str, emp: str) -> Optional[dict]:
        e = self._charger().get(self.cle(question))
        return e if e and e.get("empreinte") == emp else None

    def ecrire(self, question: str, emp: str, plan: dict, source: str) -> None:
        with _verrou:
            self._charger()[self.cle(question)] = {
                "question": question, "plan": plan, "source": source, "empreinte": emp,
                "date": time.strftime("%Y-%m-%d %H:%M:%S")}
            self.chemin.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.chemin.with_suffix(".tmp")
            tmp.write_text(json.dumps({"version": 1, "entrees": self._entrees},
                                      ensure_ascii=False, indent=1), encoding="utf-8")
            tmp.replace(self.chemin)


_caches: Dict[str, CachePlans] = {}


def cache_pour(db_path=None) -> CachePlans:
    p = Path(db_path or text2sql.DB_PATH)
    if str(p) not in _caches:
        _caches[str(p)] = CachePlans(config.DATA_DIR / "cache" / f"plans_{p.stem}.json")
    return _caches[str(p)]


def memoriser(question: str, plan: dict, db_path=None, source: str = "choix_utilisateur"):
    """Retient le plan d'une question (ex. la lecture choisie par l'utilisateur)."""
    cache_pour(db_path).ecrire(question, empreinte(db_path), catalogue.plan_propre(plan),
                               source)


# =============================================================================
#  6. Point d'entree
# =============================================================================
def planifier(question: str, db_path=None, llm: Callable = None,
              lecteurs: Optional[List[Lecteur]] = None, cache: Optional[bool] = None) -> dict:
    """Question -> plan verifie. statut : 'plan' (res['requete'] pret a executer),
    'desaccord' (res['choix'] : lectures a proposer), 'hors_catalogue' (res['raison'])."""
    db_path = Path(db_path or text2sql.DB_PATH)
    lecteurs = lecteurs or lecteurs_config()
    cache = config.PLAN_CACHE if cache is None else cache
    res = {"statut": "hors_catalogue", "source": "", "question": question, "plan": None,
           "requete": None, "lectures": [], "choix": [], "question_a_poser": "", "raison": ""}
    if not catalogue.disponible(db_path):
        res["raison"] = "aucun catalogue pour cette base"
        return res
    ref = references.exacte(question)            # validee par un expert : prioritaire
    if ref:
        try:
            req = catalogue.compiler(ref["plan"], db_path)
        except catalogue.PlanInvalide:
            pass                                      # catalogue modifie : on relit
        else:
            res.update(statut="plan", source="reference",
                       plan=catalogue.plan_propre(req.plan), requete=req)
            return res
    if cache:
        e = cache_pour(db_path).lire(question, empreinte(db_path))
        if e:
            try:
                req = catalogue.compiler(e["plan"], db_path)
            except catalogue.PlanInvalide:
                pass                                  # plan perime : on relit la question
            else:
                res.update(statut="plan", source=f"cache ({e['source']})",
                           plan=catalogue.plan_propre(req.plan), requete=req)
                return res
    for l in lecteurs:                                # prompts prets avant les threads
        prompt_systeme(l.variante, db_path)
    if len(lecteurs) == 1:
        lectures = [lire(question, lecteurs[0], db_path, llm)]
    else:
        with concurrent.futures.ThreadPoolExecutor(max_workers=len(lecteurs)) as ex:
            lectures = list(ex.map(lambda l: lire(question, l, db_path, llm), lecteurs))
    res["lectures"] = lectures
    res.update(decider(lectures, db_path))
    if res["statut"] == "plan" and cache:
        cache_pour(db_path).ecrire(question, empreinte(db_path), res["plan"], res["source"])
    return res


def main():
    sys.stdout.reconfigure(encoding="utf-8")
    ap = argparse.ArgumentParser(description="Question -> plan du catalogue (double lecture)")
    ap.add_argument("question", nargs="?")
    ap.add_argument("--simple", action="store_true", help="une seule lecture (la premiere)")
    ap.add_argument("--sans-cache", action="store_true")
    ap.add_argument("--lecteurs", nargs="+", help="ex. gpt-oss:latest/A qwen3:14b/B/false")
    ap.add_argument("--prompt", choices=VARIANTES, help="affiche le prompt de cette variante")
    ap.add_argument("--db", default=None)
    a = ap.parse_args()
    db = Path(a.db) if a.db else text2sql.DB_PATH
    if a.prompt:
        texte = prompt_systeme(a.prompt, db)
        print(texte)
        print(f"\n[~{len(texte) // 3} tokens]")
        return
    if not a.question:
        ap.error("question manquante")
    lecteurs = [Lecteur.depuis_texte(s) for s in a.lecteurs] if a.lecteurs else lecteurs_config()
    if a.simple:
        lecteurs = lecteurs[:1]
    res = planifier(a.question, db, lecteurs=lecteurs, cache=not a.sans_cache)
    for i, l in enumerate(res["lectures"], 1):
        print(f"Lecture {i} ({l['lecteur']}) : {l['statut']} · {l['duree']} s"
              + (f" · {l['corrections']} correction(s)" if l["corrections"] else ""))
        if l["lecture"]:
            print(f"   reformulée : {l['lecture']}")
        if l["plan"]:
            print(f"   plan : {_json_plan(l['plan'])}")
        if l["raison"]:
            print(f"   raison : {l['raison']}")
    print(f"\nDécision : {res['statut']}" + (f" ({res['source']})" if res["source"] else ""))
    if res["statut"] == "desaccord":
        print(res["question_a_poser"])
        for i, c in enumerate(res["choix"], 1):
            print(f"  {i}. {c['label']}")
        print(f"  {len(res['choix']) + 1}. Autre chose (réponse non vérifiée)")
        return
    if res["statut"] != "plan":
        print(f"Raison : {res['raison']}\n-> la question ira au text-to-SQL libre "
              "(réponse marquée « non vérifiée »).")
        return
    req = res["requete"]
    print(f"Interprétation : {req.interpretation}")
    for d in req.definitions:
        print(f"   {d}")
    print(f"\nSQL :\n{req.sql}\n")
    r = catalogue.executer(req, db)
    print(" | ".join(r["cols"]))
    for row in r["rows"][:text2sql.SHOW_ROWS]:
        print(" | ".join("" if v is None else str(v) for v in row))
    if r["nb_total"] > text2sql.SHOW_ROWS:
        print(f"... {r['nb_total']} lignes au total")


if __name__ == "__main__":
    try:
        main()
    except requests.exceptions.ConnectionError:
        print(f"\n[Erreur] Serveur Ollama injoignable ({text2sql.OLLAMA_URL}). Le tunnel SSH "
              "vers le GPU de SUP'COM est-il ouvert ?")
        sys.exit(1)
