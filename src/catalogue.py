"""
catalogue.py - Du PLAN (choix dans le catalogue) au SQL, sans modele de langage.

Le modele ne fait que REMPLIR un plan (etape 2, en JSON). Ce module :
  1. verifie chaque nom (mesure, axe, condition) et chaque valeur (« FR » existe-t-il ?) ;
  2. ecrit le SQL : jointures en LEFT JOIN sur des cles uniques, arbres par des cartes,
     regle des lignes de transfert de garantie dans les mesures, ex aequo gardes ;
  3. ecrit l'INTERPRETATION en francais, affichee avec la reponse : l'analyste verifie ce
     qui a ete calcule sans lire le SQL.
Ce qui sort du catalogue leve PlanInvalide (avec la raison) : la question part alors vers
le text-to-SQL libre, avec la mention « non verifie ».

Exemple de plan :
    {"mesures": ["ead_nette"], "axes": ["continent_residence"],
     "filtres": [{"axe": "pays_residence", "op": "=", "valeurs": ["FR", "DE"]}],
     "conditions": ["sans_surete"],
     "classement": {"mesure": "ead_nette", "n": 10, "ordre": "desc"},
     "seuil": {"mesure": "nb_debiteurs_couverts", "op": ">=", "valeur": 2},
     "part_du_total": false, "synthese_classement": false, "compter": false,
     "moyenne_par": null, "devise": "USD"}
    moyenne_par = un axe (ou "ligne") : chaque mesure est calculee pour chaque valeur de cet
    axe, puis moyennee (« EAD nette moyenne par contrepartie »). Le resultat montre aussi le
    total et le nombre de valeurs : moyenne = total / nombre, verifiable.

Usage (depuis rag_bancaire) :
    python src/catalogue.py '{"mesures": ["ead_nette"], "axes": ["continent_residence"]}'
    python src/catalogue.py --liste          (mesures, axes et conditions disponibles)
"""
from __future__ import annotations

import argparse
import difflib
import json
import re
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import List, Optional, Tuple

BASE_DIR = Path(__file__).resolve().parent.parent
if str(BASE_DIR) not in sys.path:
    sys.path.insert(0, str(BASE_DIR))

try:
    from src import catalogue_limyx as cat
    from src import text2sql
except ImportError:  # lancement direct depuis src/
    import catalogue_limyx as cat
    import text2sql


class PlanInvalide(ValueError):
    """Le plan sort du catalogue (ou une valeur n'existe pas) : le message dit pourquoi."""


# Operateurs de filtre acceptes (et leurs synonymes)
OPS_FILTRE = {"=": "=", "in": "=", "<>": "<>", "!=": "<>", "not in": "<>",
              "vide": "vide", "is null": "vide", "renseigne": "renseigne",
              "is not null": "renseigne", "contient": "contient", "like": "contient"}
OPS_SEUIL = {">", ">=", "<", "<=", "=", "<>"}
# Entite filtree seule (« le pret TK_LN00001 ») : affichee avec son code et son nom
ENTITES = ("instrument", "contrepartie", "garant", "groupe")
MAX_AXES = 3
# moyenne_par = "ligne" : moyenne sur les lignes de la source elle-meme
LIGNE = "ligne"
LIBELLE_LIGNE = {"expositions": "ligne d'exposition",
                 "protections": "allocation (protection affectée à une exposition)",
                 "contreparties": "contrepartie du référentiel"}


def libelle_axe(a: str, fait: Optional[str] = None) -> str:
    """Libelle d'un axe ; certains changent de sens selon la source (sur les protections,
    « type de contrepartie » est celui du DEBITEUR couvert, pas du garant)."""
    d = cat.AXES[a]
    return (d["par_fait"].get(fait) or {}).get("libelle") or d["libelle"]


def libelle_moyenne(k: str, fait: Optional[str] = None) -> str:
    """« contrepartie », « ligne d'exposition »... : ce sur quoi porte une moyenne."""
    if k == LIGNE:
        return LIBELLE_LIGNE.get(fait, "ligne")
    return libelle_axe(k, fait)


@dataclass
class Requete:
    sql: str
    interpretation: str
    fait: str
    plan: dict                                   # plan complete (axes requis, conditions...)
    definitions: List[str] = field(default_factory=list)
    taux: Optional[float] = None                 # taux de conversion utilise (option devise)


def disponible(db_path) -> bool:
    """Le catalogue est ecrit pour une base precise (Limyx)."""
    return Path(db_path or text2sql.DB_PATH).stem.lower() == cat.BASE


# =============================================================================
#  1. Plan : lecture, valeurs par defaut, verification des noms
# =============================================================================
def _liste(x) -> list:
    if x is None or x == "":
        return []
    return list(x) if isinstance(x, (list, tuple)) else [x]


def normaliser(plan: dict) -> dict:
    """Lit le plan (venu du modele) : types, valeurs par defaut, synonymes d'operateurs."""
    if not isinstance(plan, dict):
        raise PlanInvalide("Le plan doit être un objet JSON.")
    p = {"mesures": [str(m).strip() for m in _liste(plan.get("mesures"))],
         "axes": [str(a).strip() for a in _liste(plan.get("axes"))],
         "filtres": [],
         "conditions": [str(c).strip() for c in _liste(plan.get("conditions"))],
         "classement": None, "seuil": None,
         "part_du_total": bool(plan.get("part_du_total")),
         "synthese_classement": bool(plan.get("synthese_classement")),
         "compter": bool(plan.get("compter")),
         "moyenne_par": None,
         "devise": None}
    k = str(plan.get("moyenne_par") or "").strip()
    if k.lower() not in ("", "none", "null", "false"):
        p["moyenne_par"] = k
    for f in _liste(plan.get("filtres")):
        if not isinstance(f, dict):
            raise PlanInvalide(f"Filtre illisible : {f!r}.")
        op = OPS_FILTRE.get(str(f.get("op", "=")).strip().lower())
        if not op:
            raise PlanInvalide(f"Opérateur de filtre inconnu : {f.get('op')!r}.")
        vals = [str(v).strip() for v in _liste(f.get("valeurs", f.get("valeur")))
                if str(v).strip()]
        if op in ("=", "<>", "contient") and not vals:
            raise PlanInvalide(f"Filtre sans valeur sur {f.get('axe')!r}.")
        p["filtres"].append({"axe": str(f.get("axe", "")).strip(), "op": op, "valeurs": vals})
    c = plan.get("classement")
    if c:
        try:
            n = int(c.get("n", 10))
        except (TypeError, ValueError):
            raise PlanInvalide("Classement : n doit être un nombre.")
        ordre = str(c.get("ordre", "desc")).strip().lower()
        if n < 1 or ordre not in ("desc", "asc"):
            raise PlanInvalide("Classement : n >= 1 et ordre « desc » ou « asc ».")
        p["classement"] = {"mesure": str(c.get("mesure") or "").strip(), "n": n, "ordre": ordre}
    s = plan.get("seuil")
    if s:
        op = str(s.get("op", ">=")).strip()
        try:
            val = float(s.get("valeur"))
        except (TypeError, ValueError):
            raise PlanInvalide("Seuil sans valeur numérique.")
        if op not in OPS_SEUIL:
            raise PlanInvalide(f"Opérateur de seuil inconnu : {op!r}.")
        p["seuil"] = {"mesure": str(s.get("mesure") or "").strip(), "op": op, "valeur": val}
    d = str(plan.get("devise") or "").strip().upper()
    if d and d not in (cat.DEVISE_BASE, "NONE", "NULL"):
        p["devise"] = d
    return p


CLES_PLAN = ("mesures", "axes", "filtres", "conditions", "classement", "seuil",
             "part_du_total", "synthese_classement", "compter", "moyenne_par", "devise")


def plan_propre(p: dict) -> dict:
    """Copie du plan sans les champs internes (libelles, mesures affichees) : pour le cache,
    l'affichage et la comparaison de deux lectures."""
    d = {k: p.get(k) for k in CLES_PLAN}
    d["filtres"] = [{"axe": f["axe"], "op": f["op"], "valeurs": list(f["valeurs"])}
                    for f in p.get("filtres") or []]
    return json.loads(json.dumps(d, ensure_ascii=False))


def _avec_composantes(mesures: List[str]) -> List[str]:
    """Chaque mesure precedee de ses composantes (ratio -> numerateur et denominateur)."""
    out: List[str] = []

    def ajouter(m: str) -> None:
        for c in cat.MESURES[m].get("composantes", []):
            ajouter(c)
        if m not in out:
            out.append(m)

    for m in mesures:
        ajouter(m)
    return out


def valider(p: dict) -> str:
    """Verifie les noms, complete le plan (axes requis, perimetre implicite), renvoie le fait."""
    if not p["mesures"]:
        raise PlanInvalide("Aucune mesure demandée.")
    for opt in ("classement", "seuil"):                  # leur mesure est aussi affichee
        o = p[opt]
        if o:
            o["mesure"] = o["mesure"] or p["mesures"][0]
            if o["mesure"] not in p["mesures"]:
                p["mesures"].append(o["mesure"])
    p["mesures"] = list(dict.fromkeys(p["mesures"]))
    inconnues = [m for m in p["mesures"] if m not in cat.MESURES]
    if inconnues:
        raise PlanInvalide(f"Mesure(s) hors catalogue : {', '.join(inconnues)}.")
    p["mesures"] = _avec_composantes(p["mesures"])
    faits = {cat.MESURES[m]["fait"] for m in p["mesures"]}
    if len(faits) > 1:
        raise PlanInvalide("Mesures de sources différentes (" + ", ".join(sorted(faits))
                           + ") : à poser en deux questions.")
    fait = faits.pop()

    for m in p["mesures"]:                     # perimetre et axes imposes par la mesure
        for c in cat.MESURES[m].get("conditions", []):
            if c not in p["conditions"]:
                p["conditions"].append(c)
        for a in cat.MESURES[m].get("axes_requis", []):
            if a not in p["axes"]:
                p["axes"].append(a)
    p["axes"] = list(dict.fromkeys(p["axes"]))
    p["conditions"] = list(dict.fromkeys(p["conditions"]))

    libelle_fait = cat.FAITS[fait]["libelle"]
    for a in p["axes"] + [f["axe"] for f in p["filtres"]]:
        if a not in cat.AXES:
            raise PlanInvalide(f"Axe hors catalogue : {a!r}.")
        if fait not in cat.AXES[a]["par_fait"]:
            raise PlanInvalide(f"L'axe « {cat.AXES[a]['libelle']} » n'existe pas dans la "
                               f"source « {libelle_fait} ».")
    for f in p["filtres"]:
        if f["op"] == "contient" and "nom" not in cat.AXES[f["axe"]]["par_fait"][fait]:
            raise PlanInvalide("« contient » ne s'applique qu'à un nom (contrepartie, garant).")
    for c in p["conditions"]:
        if c not in cat.CONDITIONS:
            raise PlanInvalide(f"Condition hors catalogue : {c!r}.")
        if fait not in cat.CONDITIONS[c]["par_fait"]:
            raise PlanInvalide(f"La condition « {cat.CONDITIONS[c]['libelle']} » ne "
                               f"s'applique pas à la source « {libelle_fait} ».")
    if len(p["axes"]) > MAX_AXES:
        raise PlanInvalide(f"Au plus {MAX_AXES} axes de regroupement.")
    if p["seuil"] and not p["axes"]:
        raise PlanInvalide("Un seuil s'applique à des groupes : il faut un axe.")
    if p["compter"] and not p["axes"]:
        raise PlanInvalide("« compter » a besoin d'un axe (compter quoi ?).")
    if p["synthese_classement"] and not (p["classement"] and p["axes"]):
        raise PlanInvalide("La synthèse d'un classement demande un classement et un axe.")
    k = p["moyenne_par"]
    if k:
        _valider_moyenne(p, fait, k)

    # une entite filtree seule est affichee (code + nom) : on voit sur quoi porte le chiffre
    if not p["axes"] and not p["compter"]:
        for f in p["filtres"]:
            if (f["axe"] in ENTITES and f["op"] == "=" and len(f["valeurs"]) == 1
                    and f["axe"] != k):
                p["axes"].append(f["axe"])
                break
    if p["devise"] and not any(cat.MESURES[m]["type"] == "montant" for m in p["mesures"]):
        p["devise"] = None
    p["_fait"] = fait                          # interne : libelles qui dependent de la source
    return fait


def _hors_transfert(m: str) -> bool:
    """Mesure calculee sans les lignes de transfert de garantie (EAD brute, montants
    couverts...) : sa moyenne porte sur les lignes et contreparties qui en ont d'autres."""
    return cat._HORS_TRANSFERT in sql_mesure(m)


def _valider_moyenne(p: dict, fait: str, k: str) -> None:
    libelle_fait = cat.FAITS[fait]["libelle"]
    if fait == "taux_change":
        raise PlanInvalide("Pas de moyenne sur les taux de change.")
    if k != LIGNE:
        if k not in cat.AXES:
            raise PlanInvalide(f"moyenne_par : axe hors catalogue {k!r}.")
        if fait not in cat.AXES[k]["par_fait"]:
            raise PlanInvalide(f"moyenne_par : l'axe « {cat.AXES[k]['libelle']} » n'existe pas "
                               f"dans la source « {libelle_fait} ».")
    if k in p["axes"]:
        raise PlanInvalide("moyenne_par ne peut pas être aussi un axe de regroupement : la "
                           "moyenne se calcule sur ses valeurs.")
    if p["seuil"] or p["compter"] or p["synthese_classement"] or p["part_du_total"]:
        raise PlanInvalide("Une moyenne (moyenne_par) ne se combine pas avec un seuil, compter, "
                           "une synthèse de classement ou une part du total.")
    if p["classement"] and not p["axes"]:
        raise PlanInvalide("Classer des moyennes demande un axe (les moyennes de quoi ?).")
    if any(cat.MESURES[m]["type"] not in ("montant", "nombre") for m in p["mesures"]):
        raise PlanInvalide("Une moyenne ne porte que sur des montants ou des nombres (un taux "
                           "ou un pourcentage est déjà une moyenne pondérée).")
    perimetres = {_hors_transfert(m) for m in p["mesures"]}
    if len(perimetres) > 1:
        raise PlanInvalide("Moyennes de mesures de périmètres différents (avec et sans les "
                           "lignes de transfert de garantie) : à poser en deux questions.")
    if perimetres == {True} and "hors_lignes_transfert" not in p["conditions"]:
        p["conditions"].append("hors_lignes_transfert")


# =============================================================================
#  2. Valeurs : chaque valeur filtree doit exister (sinon resultat vide sans prevenir)
# =============================================================================
def _chercher_valeur(con, ax: dict, v: str) -> Tuple[Optional[str], Optional[str]]:
    """(code tel qu'il est stocke, libelle) ou (None, None). Accepte aussi le libelle
    (« France » -> FR) s'il designe une seule valeur."""
    et = ax.get("etiquette")
    if "valeurs" in ax:
        code = next((x for x in ax["valeurs"] if text2sql.norm(x) == text2sql.norm(v)), None)
        if code is None:
            return None, None
        if et:
            row = con.execute(f"SELECT {et[2]} FROM {et[0]} WHERE {et[1]} = ?", (code,)).fetchone()
            return code, row[0] if row else None
        return code, None
    if "verif" in ax:
        row = con.execute(ax["verif"], (v,)).fetchone()
        if row:
            return row[0], row[1]
    elif et:
        row = con.execute(f"SELECT {et[1]}, {et[2]} FROM {et[0]} "
                          f"WHERE norm({et[1]}) = norm(?) LIMIT 1", (v,)).fetchone()
        if row:
            return row[0], row[1]
    if et:                                           # le libelle a la place du code
        rows = con.execute(f"SELECT {et[1]}, {et[2]} FROM {et[0]} "
                           f"WHERE norm({et[2]}) = norm(?) LIMIT 2", (v,)).fetchall()
        if len(rows) == 1:
            if "verif" in ax and not con.execute(ax["verif"], (rows[0][0],)).fetchone():
                return None, None                    # bon libelle, mauvais niveau
            return rows[0][0], rows[0][1]
    return None, None


def _suggestions(con, ax: dict, v: str, n: int = 3) -> List[str]:
    """Valeurs proches (par le code ou le libelle) d'une valeur introuvable : le message
    d'erreur les propose, le modele peut se corriger (« Japon » -> JP (Japan))."""
    et = ax.get("etiquette")
    if "valeurs" in ax:
        paires = [(c, None) for c in ax["valeurs"]]
    elif et:
        paires = con.execute(f"SELECT {et[1]}, {et[2]} FROM {et[0]}").fetchall()
    else:
        return []
    cles = {}
    for code, lib in paires:
        for k in (code, lib):
            if k:
                cles.setdefault(text2sql.norm(k), (code, lib))
    out = []
    for k in difflib.get_close_matches(text2sql.norm(v), list(cles), n=20, cutoff=0.6):
        code, lib = cles[k]
        if any(code == c for c, _ in out):
            continue
        if "verif" in ax and not con.execute(ax["verif"], (code,)).fetchone():
            continue                                 # bon mot, mauvais niveau (NACE...)
        out.append((code, lib))
        if len(out) == n:
            break
    return [f"{c} ({l})" if l else str(c) for c, l in out]


def _nom_exact(con, f: dict) -> None:
    """« nom contenant Testkit Counterparty 377 » prendrait aussi 3770 à 3779 : quand chaque
    texte est EXACTEMENT le nom d'une seule entite, le filtre devient « = son code ». Un
    morceau de nom (« 12 ») reste une recherche « contient »."""
    et = cat.AXES[f["axe"]].get("etiquette")
    if not et:
        return
    codes, libelles = [], []
    for v in f["valeurs"]:
        rows = con.execute(f"SELECT {et[1]}, {et[2]} FROM {et[0]} "
                           f"WHERE norm({et[2]}) = norm(?) LIMIT 2", (v,)).fetchall()
        if len(rows) != 1:
            return
        codes.append(rows[0][0])
        libelles.append(rows[0][1])
    f.update(op="=", valeurs=codes, libelles=libelles)


def verifier_valeurs(p: dict, db_path=None) -> Optional[float]:
    """Remplace chaque valeur par le code stocke (et note son libelle). Leve PlanInvalide
    pour une valeur introuvable. Renvoie le taux de conversion si une devise est demandee."""
    con = text2sql.connect(db_path)                  # lecture seule, norm() enregistree
    try:
        introuvables = []
        for f in p["filtres"]:
            if f["op"] == "contient":
                _nom_exact(con, f)
            if f["op"] not in ("=", "<>"):
                continue
            ax = cat.AXES[f["axe"]]
            codes, libelles = [], []
            for v in f["valeurs"]:
                code, lib = _chercher_valeur(con, ax, v)
                if code is None:
                    proches = _suggestions(con, ax, v)
                    aide = (f", valeurs proches : {', '.join(proches)}" if proches else
                            f", format : {ax['aide']}" if ax.get("aide") else "")
                    introuvables.append(f"« {v} » ({ax['libelle']}{aide})")
                else:
                    codes.append(code)
                    libelles.append(lib)
            f["valeurs"], f["libelles"] = codes, libelles
        if introuvables:
            raise PlanInvalide("Valeur(s) introuvable(s) dans la base : "
                               + ", ".join(introuvables) + ".")
        if p["devise"]:
            row = con.execute(cat.TAUX_CONVERSION.format(devise="?"), (p["devise"],)).fetchone()
            if not row:
                raise PlanInvalide(f"Pas de taux de change {p['devise']} -> EUR dans ce "
                                   "snapshot.")
            return float(row[0])
        return None
    finally:
        con.close()


# =============================================================================
#  3. SQL
# =============================================================================
def _lit(v) -> str:
    """Litteral SQL sur (les valeurs viennent du modele : jamais collees telles quelles)."""
    s = str(v)
    if len(s) > 200 or any(ord(ch) < 32 for ch in s):
        raise PlanInvalide(f"Valeur illisible : {s[:40]!r}.")
    return "'" + s.replace("'", "''") + "'"


def _num(x: float) -> str:
    return str(int(x)) if float(x).is_integer() else repr(float(x))


def sql_mesure(nom: str) -> str:
    """Agregat SQL d'une mesure (les mesures derivees sont developpees)."""
    m = cat.MESURES[nom]
    if "derive" in m:
        return "(" + re.sub(r"\{(\w+)\}", lambda g: sql_mesure(g.group(1)), m["derive"]) + ")"
    return m["sql"]


def _colonne(nom: str, devise: Optional[str]) -> str:
    if devise and cat.MESURES[nom]["type"] == "montant":
        return f"{nom}_{devise.lower()}"
    return nom


class _Jointures:
    """Jointures necessaires, dans l'ordre de leurs dependances, et cartes (CTE) utilisees."""

    def __init__(self, fait: str):
        self.fait, self.noms, self.ctes = fait, [], []

    def ajouter(self, nom: str) -> None:
        j = cat.JOINTURES[self.fait][nom]
        for d in j.get("deps", []):
            self.ajouter(d)
        for c in j.get("ctes", []):
            if c not in self.ctes:
                self.ctes.append(c)
        if nom not in self.noms:
            self.noms.append(nom)

    def sql(self) -> str:
        return " ".join(cat.JOINTURES[self.fait][n]["sql"] for n in self.noms)


def _sql_filtre(f: dict, fait: str, jo: _Jointures) -> str:
    ax = cat.AXES[f["axe"]]
    d = ax["par_fait"][fait]
    for j in d.get("joins", []):
        jo.ajouter(j)
    if f["op"] == "contient":
        for j in d.get("joins_nom", []):
            jo.ajouter(j)
        conds = []
        for v in f["valeurs"]:
            v = v.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
            conds.append(f"norm({d['nom']}) LIKE '%' || norm({_lit(v)}) || '%' ESCAPE '\\'")
        return "(" + " OR ".join(conds) + ")"
    expr = d.get("filtre", d["cle"])
    if f["op"] == "vide":
        return f"{expr} IS NULL"
    if f["op"] == "renseigne":
        return f"{expr} IS NOT NULL"
    liste = ", ".join(_lit(v) for v in f["valeurs"])
    if "sous_requete" in ax:
        liste = ax["sous_requete"].format(valeurs=liste)
    if f["op"] == "=":
        return f"{expr} IN ({liste})"
    return f"({expr} IS NULL OR {expr} NOT IN ({liste}))"


def _avec_vue(F: dict, p: dict) -> bool:
    """Vue calculee (taux inverses / croises) : seulement quand la question vise une valeur
    precise d'un de ses axes (ou demande l'origine) ; sinon la table publiee telle quelle."""
    if not F.get("vue"):
        return False
    return (F.get("origine") in p["mesures"]
            or any(f["axe"] in F.get("vue_axes", ()) and f["op"] == "=" for f in p["filtres"]))


def _source(F: dict, vue: bool = False) -> str:
    """Table interrogee : la table elle-meme, ou la vue calculee (CTE)."""
    return f"{F['vue'] if vue else F['table']} {F['alias']}"


def _total(nom: str, fait: str, vue: bool = False) -> str:
    """Total de la mesure sur tout le portefeuille (sans les filtres) : base des parts."""
    F = cat.FAITS[fait]
    sql = f"SELECT {sql_mesure(nom)} FROM {_source(F, vue)}"
    if F.get("where"):
        sql += " WHERE " + " AND ".join(F["where"])
    return f"({sql})"


def _sql(p: dict, fait: str) -> str:
    F = cat.FAITS[fait]
    vue = p["_vue"] = _avec_vue(F, p)
    jo = _Jointures(fait)
    cles = []
    for a in p["axes"]:
        d = cat.AXES[a]["par_fait"][fait]
        for j in d.get("joins", []):
            jo.ajouter(j)
        cles.append((a, d["cle"]))
    where = list(F.get("where", []))
    where += [cat.CONDITIONS[c]["par_fait"][fait] for c in p["conditions"]]
    where += [_sql_filtre(f, fait, jo) for f in p["filtres"]]
    # moyenne : on calcule d'abord chaque mesure par valeur de la cle (contrepartie...)
    k = p.get("moyenne_par")
    cle_moy = None
    if k == LIGNE:
        cle_moy = f"{F['alias']}.rowid"
    elif k:
        d = cat.AXES[k]["par_fait"][fait]
        for j in d.get("joins", []):
            jo.ajouter(j)
        cle_moy = d["cle"]
        where.append(f"{cle_moy} IS NOT NULL")

    mesures = list(p["mesures"])
    detail = not (p["compter"] or p["synthese_classement"] or k)
    if F.get("nb_lignes") and "nb_lignes" not in mesures and detail:
        mesures.append("nb_lignes")
    # ensemble de contreparties designe indirectement : combien en compte-t-il ?
    ensemble = "groupe" in p["axes"] or any(f["axe"] == "groupe" or f["op"] == "contient"
                                             for f in p["filtres"])
    if F.get("perimetre") and F["perimetre"] not in mesures and ensemble and detail:
        mesures.append(F["perimetre"])
    if vue and F.get("origine") and F["origine"] not in mesures and detail:
        mesures.append(F["origine"])           # taux publie ou calcule : toujours dit
    p["_mesures_affichees"] = mesures

    select = [f"{expr} AS {a}" for a, expr in cles]
    groupe = [expr for _, expr in cles]
    if cle_moy:
        select.append(f"{cle_moy} AS cle_moyenne")
        groupe.append(cle_moy)
    select += [f"{sql_mesure(m)} AS {m}" for m in mesures]
    base = f"SELECT {', '.join(select)} FROM {_source(F, vue)}"
    if jo.noms:
        base += " " + jo.sql()
    if where:
        base += " WHERE " + " AND ".join(where)
    if groupe:
        base += " GROUP BY " + ", ".join(groupe)
    if p["seuil"]:
        s = p["seuil"]
        base += f" HAVING {sql_mesure(s['mesure'])} {s['op']} {_num(s['valeur'])}"

    noms_ctes = list(dict.fromkeys((F.get("ctes", []) if vue else []) + jo.ctes))
    ctes = [c for nom in noms_ctes for c in cat.CTES[nom]]
    extra = []                                 # colonnes en plus d'une moyenne
    if cle_moy:
        ctes.append(f"par_cle AS ({base})")
        axes_k = [f"k.{a}" for a in p["axes"]]
        moy = ([f"k.{a} AS {a}" for a in p["axes"]]
               + [f"AVG(k.{m}) AS {m}" for m in mesures]
               + [f"SUM(k.{m}) AS {m}_somme" for m in mesures] + ["COUNT(*) AS nb_moyenne"])
        base = f"SELECT {', '.join(moy)} FROM par_cle k"
        if axes_k:
            base += " GROUP BY " + ", ".join(axes_k)
        extra = [f"{m}_somme" for m in mesures] + ["nb_moyenne"]
    ctes.append(f"base AS ({base})")
    devise = p["devise"]
    if devise:
        ctes.append("fx AS (" + cat.TAUX_CONVERSION.format(devise=_lit(devise)) + ")")

    def conv(m: str, expr: str) -> str:
        if devise and cat.MESURES[m]["type"] == "montant":
            return f"{expr} / fx.MID_RT"
        return expr

    fx = " CROSS JOIN fx" if devise else ""
    cl = p["classement"]
    a0 = p["axes"][0] if p["axes"] else None

    if p["compter"]:
        final = f"SELECT COUNT(*) AS nb_{a0} FROM base b WHERE b.{a0} IS NOT NULL"
    elif p["synthese_classement"]:
        m, sens = cl["mesure"], ("DESC" if cl["ordre"] == "desc" else "ASC")
        ctes.append(f"classe AS (SELECT b.{a0} AS {a0}, b.{m} AS {m}, RANK() OVER "
                    f"(ORDER BY (b.{a0} IS NULL), b.{m} {sens}) AS rang FROM base b)")
        dans = f"k.rang <= {cl['n']} AND k.{a0} IS NOT NULL"
        retenu, tot, col = (f"SUM(CASE WHEN {dans} THEN k.{m} END)", _total(m, fait, vue),
                            _colonne(m, devise))
        cols = [f"{conv(m, retenu)} AS {col}_classement",
                f"{conv(m, tot)} AS {col}_total",
                f"100.0 * {retenu} / NULLIF({tot}, 0) AS part_pct",
                f"COUNT(CASE WHEN {dans} THEN 1 END) AS nb_{a0}_retenus"]
        if cat.MESURES[m]["type"] == "montant":
            cols.append(f"'{devise or cat.DEVISE_BASE}' AS devise")
        final = f"SELECT {', '.join(cols)} FROM classe k{fx}"
    else:
        source, fenetres = "base", []
        if cl:
            m, sens = cl["mesure"], ("DESC" if cl["ordre"] == "desc" else "ASC")
            tri = (f"(b.{a0} IS NULL), " if a0 else "") + f"b.{m} {sens}"
            fenetres.append(f"RANK() OVER (ORDER BY {tri}) AS rang")
        if p["part_du_total"]:
            m0 = p["mesures"][0]
            fenetres.append(f"100.0 * b.{m0} / NULLIF({_total(m0, fait, vue)}, 0) AS part_pct")
        if fenetres:
            cols = ([f"b.{a}" for a in p["axes"]] + [f"b.{m}" for m in mesures]
                    + [f"b.{x}" for x in extra])
            ctes.append(f"classe AS (SELECT {', '.join(cols + fenetres)} FROM base b)")
            source = "classe"
        sel, lib = [], []
        for i, a in enumerate(p["axes"]):
            sel.append(f"b.{a}")
            et = cat.AXES[a].get("etiquette")
            if et:
                lib.append(f"LEFT JOIN {et[0]} l{i} ON l{i}.{et[1]} = b.{a}")
                sel.append(f"l{i}.{et[2]} AS {a}_libelle")
        sel += [f"{conv(m, 'b.' + m)} AS {_colonne(m, devise)}" for m in mesures]
        if extra:                              # moyenne = total / nombre : les deux affiches
            sel += [f"{conv(m, f'b.{m}_somme')} AS {_colonne(m, devise)}_somme"
                    for m in mesures]
            sel.append("b.nb_moyenne")
        if p["part_du_total"]:
            sel.append("b.part_pct")
        if any(cat.MESURES[m]["type"] == "montant" for m in mesures):
            sel.append(f"'{devise or cat.DEVISE_BASE}' AS devise")
        if cl:
            sel.append("b.rang")
        final = f"SELECT {', '.join(sel)} FROM {source} b" + "".join(" " + j for j in lib) + fx
        if cl:
            final += f" WHERE b.rang <= {cl['n']}" + (f" AND b.{a0} IS NOT NULL" if a0 else "")
            final += " ORDER BY b.rang"
        elif a0:
            m0 = mesures[0]
            final += f" ORDER BY (b.{m0} IS NULL), b.{m0} DESC"
    return ("WITH RECURSIVE " if jo.ctes else "WITH ") + ", ".join(ctes) + " " + final


# =============================================================================
#  4. Interpretation en francais (affichee avec la reponse)
# =============================================================================
def _fmt(x) -> str:
    x = float(x)
    return str(int(x)) if x.is_integer() else f"{x:g}".replace(".", ",")


def _texte_filtre(f: dict, fait: Optional[str] = None) -> str:
    ax = libelle_axe(f["axe"], fait)
    if f["op"] == "vide":
        return f"{ax} non renseigné"
    if f["op"] == "renseigne":
        return f"{ax} renseigné"
    if f["op"] == "contient":
        return f"nom ({ax}) contenant « {', '.join(f['valeurs'])} »"
    libs = f.get("libelles") or [None] * len(f["valeurs"])
    vals = ", ".join(f"{v} ({l})" if l else v for v, l in zip(f["valeurs"], libs))
    if f["axe"] == "groupe":
        return f"groupe de {vals} (toutes les filiales)"
    return f"{ax} {'≠' if f['op'] == '<>' else '='} {vals}"


def interpretation(p: dict, fait: str, taux: Optional[float] = None) -> str:
    lib = lambda m: cat.MESURES[m]["libelle"]
    t = ", ".join(lib(m) for m in p["mesures"])
    if p.get("moyenne_par"):
        t += f" (moyenne par {libelle_moyenne(p['moyenne_par'], fait)})"
    if p["axes"]:
        t += " par " + " et par ".join(libelle_axe(a, fait) for a in p["axes"])
    morceaux = [t[0].upper() + t[1:]]
    morceaux += [_texte_filtre(f, fait) for f in p["filtres"]]
    morceaux += [cat.CONDITIONS[c]["libelle"] for c in p["conditions"]]
    if p["seuil"]:
        s = p["seuil"]
        morceaux.append(f"seulement si {lib(s['mesure'])} {s['op']} {_fmt(s['valeur'])}")
    if p["classement"]:
        c = p["classement"]
        sens = "plus forts" if c["ordre"] == "desc" else "plus faibles"
        morceaux.append(f"les {c['n']} {sens} selon {lib(c['mesure'])} (ex aequo inclus)")
        if p["synthese_classement"]:
            morceaux.append("total des retenus et part dans le total du portefeuille")
    if p["compter"]:
        morceaux.append(f"on compte les « {libelle_axe(p['axes'][0], fait)} » retenus")
    if p["part_du_total"]:
        morceaux.append("avec la part dans le total du portefeuille (%)")
    if p["devise"]:
        morceaux.append(f"montants convertis en {p['devise']} "
                        f"(1 {p['devise']} = {_fmt(taux) if taux else '?'} EUR)")
    elif any(cat.MESURES[m]["type"] == "montant" for m in p["mesures"]):
        morceaux.append("montants en EUR")
    if p.get("_vue"):
        morceaux.append("paire non publiée : taux calculé à partir des taux publiés "
                        "(voir « origine du taux »)")
    morceaux.append(f"source : {cat.FAITS[fait]['libelle']} ({cat.FAITS[fait]['table']})")
    return " · ".join(morceaux)


# =============================================================================
#  5. Points d'entree
# =============================================================================
def compiler(plan: dict, db_path=None, verifier: bool = True) -> Requete:
    """Plan -> Requete (SQL + interpretation). Leve PlanInvalide hors catalogue."""
    p = normaliser(plan)
    fait = valider(p)
    taux = verifier_valeurs(p, db_path) if verifier else None
    sql = _sql(p, fait)
    defs = [f"{cat.MESURES[m]['libelle']} : {cat.MESURES[m]['definition']}"
            for m in p["mesures"] if cat.MESURES[m].get("definition")]
    return Requete(sql=sql, interpretation=interpretation(p, fait, taux), fait=fait,
                   plan=p, definitions=defs, taux=taux)


def executer(req: Requete, db_path=None) -> dict:
    """Execute en lecture seule (memes protections que le text-to-SQL : validate_sql,
    authorizer, limite de temps). nb_total = nombre reel de lignes (meme au-dela de la limite)."""
    cols, rows = text2sql.run_select(req.sql, db_path)
    total = len(rows)
    if total >= text2sql.MAX_ROWS:
        total = text2sql.run_select(f"SELECT COUNT(*) AS n FROM ({req.sql})", db_path)[1][0][0]
    return {"cols": cols, "rows": rows, "nb_total": total, "tronque": total > len(rows)}


def lister() -> str:
    """Le catalogue en texte (aide, et base du prompt de l'etape 2)."""
    out = ["MESURES"]
    for n, m in cat.MESURES.items():
        out.append(f"  {n:28} [{m['fait']}] {m['libelle']}")
    out.append("AXES (regrouper ou filtrer)")
    for n, a in cat.AXES.items():
        out.append(f"  {n:28} {a['libelle']}  -> {', '.join(a['par_fait'])}")
    out.append("CONDITIONS")
    for n, c in cat.CONDITIONS.items():
        out.append(f"  {n:28} {c['libelle']}  -> {', '.join(c['par_fait'])}")
    return "\n".join(out)


def main():
    sys.stdout.reconfigure(encoding="utf-8")
    ap = argparse.ArgumentParser(description="Plan JSON -> SQL du catalogue -> resultat")
    ap.add_argument("plan", nargs="?", help="plan JSON")
    ap.add_argument("--liste", action="store_true", help="affiche le catalogue")
    ap.add_argument("--db", default=None)
    a = ap.parse_args()
    if a.liste or not a.plan:
        print(lister())
        return
    try:
        req = compiler(json.loads(a.plan), a.db)
    except (PlanInvalide, json.JSONDecodeError) as e:
        print(f"Hors catalogue : {e}")
        return
    print(f"Interprétation : {req.interpretation}\n\nSQL :\n{req.sql}\n")
    res = executer(req, a.db)
    print(" | ".join(res["cols"]))
    for r in res["rows"][:text2sql.SHOW_ROWS]:
        print(" | ".join("" if v is None else str(v) for v in r))
    if res["nb_total"] > text2sql.SHOW_ROWS:
        print(f"... {res['nb_total']} lignes au total")


if __name__ == "__main__":
    main()
