"""
Controles de coherence d'une reponse du catalogue (etape 4).

Le SQL du catalogue est ecrit par le programme et verifie sur 62 questions de reference.
Mais une combinaison jamais testee (un filtre + un axe + une condition...) pourrait, par
exemple, compter deux fois des lignes dans une jointure. Avant d'afficher « verifie », le
programme recalcule donc AUTREMENT ce qui peut l'etre :

  1. somme des groupes = total     les montants (et le nombre de lignes) d'un regroupement
                                   s'additionnent : leur somme doit redonner le total
                                   calcule sans regroupement
  2. partie <= tout                un sous-ensemble filtre ne peut pas depasser le
                                   portefeuille entier (tous les montants sont >= 0)
  3. composantes                   un taux = numerateur / denominateur, un montant compose
                                   = somme de ses parties, ligne par ligne
  4. vraisemblance                 parts et taux de couverture entre 0 et 100 %,
                                   aucun montant ni nombre negatif
  5. moyenne                       moyenne x nombre = total, et ce total = le meme calcul
                                   fait directement (sans passer par la moyenne)

Chaque controle donne {"controle", "ok", "detail"}. Un seul controle rate et la reponse
n'est pas marquee « verifiee ».
"""
from __future__ import annotations

import re
import sys
from pathlib import Path
from typing import Dict, List

BASE_DIR = Path(__file__).resolve().parent.parent
if str(BASE_DIR) not in sys.path:
    sys.path.insert(0, str(BASE_DIR))

try:
    from src import catalogue, text2sql
    from src import catalogue_limyx as cat
except ImportError:  # lancement direct depuis src/
    import catalogue
    import catalogue_limyx as cat
    import text2sql

TOLERANCE_REL = 1e-9         # arrondis des sommes en virgule flottante
TOLERANCE_ABS = 0.01         # un centime


def _proches(a, b) -> bool:
    if a is None or b is None:
        return a is None and b is None
    return abs(float(a) - float(b)) <= max(TOLERANCE_ABS, TOLERANCE_REL * max(abs(a), abs(b)))


def _additive(m: str) -> bool:
    """Mesure qui s'additionne d'un groupe a l'autre : une SOMME, ou le nombre de lignes.
    Les nombres DISTINCTS (contreparties, instruments...) ne s'additionnent pas : une
    contrepartie peut etre dans deux groupes."""
    return cat.MESURES[m]["type"] == "montant" or m == "nb_lignes"


def _valeurs(sql: str, colonnes: List[str], db_path) -> Dict[str, float]:
    """Une ligne : SUM de chaque colonne sur TOUT le resultat (pas seulement 200 lignes)."""
    sel = ", ".join(f"SUM({c}) AS {c}" for c in colonnes)
    cols, rows = text2sql.run_select(f"SELECT {sel} FROM ({sql})", db_path)
    return dict(zip(cols, rows[0])) if rows else {}


def _une_ligne(plan: dict, colonnes: List[str], db_path) -> Dict[str, float]:
    req = catalogue.compiler(plan, db_path)
    cols, rows = text2sql.run_select(req.sql, db_path)
    if not rows:
        return {}
    return {c: rows[0][cols.index(c)] for c in colonnes if c in cols}


def _fmt(x) -> str:
    return "vide" if x is None else f"{float(x):,.2f}".replace(",", " ")


def controles(req, resultat: dict, db_path=None) -> List[dict]:
    """req = catalogue.Requete executee, resultat = catalogue.executer(req)."""
    p = req.plan
    devise = p["devise"]
    out: List[dict] = []

    def noter(nom: str, ok: bool, detail: str = ""):
        out.append({"controle": nom, "ok": bool(ok), "detail": detail})

    mesures = p.get("_mesures_affichees") or p["mesures"]
    additives = [m for m in mesures if _additive(m)]
    col = {m: catalogue._colonne(m, devise) for m in mesures}
    cols = resultat["cols"]
    detail = not (p["compter"] or p["synthese_classement"])
    k = p.get("moyenne_par")
    if k:                     # une moyenne ne s'additionne pas : controles propres (point 5)
        _controles_moyenne(req, resultat, db_path, mesures, additives, col, noter)
        detail = False

    # 1. somme des groupes = total sans regroupement
    if p["axes"] and detail and not (p["seuil"] or p["classement"]) and additives:
        noms = [col[m] for m in additives if col[m] in cols]
        sommes = _valeurs(req.sql, noms, db_path)
        sans_axe = {**catalogue.plan_propre(p), "axes": [], "part_du_total": False}
        total = _une_ligne(sans_axe, noms, db_path)
        ecarts = [f"{c} : {_fmt(sommes.get(c))} au lieu de {_fmt(total.get(c))}"
                  for c in noms if not _proches(sommes.get(c), total.get(c))]
        noter("somme des groupes = total", not ecarts, " ; ".join(ecarts))

    # 2. partie <= tout (filtres ou conditions sur des montants >= 0)
    if (p["filtres"] or p["conditions"]) and additives and not k:
        if p["synthese_classement"]:
            m = p["classement"]["mesure"]
            r = dict(zip(cols, resultat["rows"][0])) if resultat["rows"] else {}
            a, b = r.get(f"{col[m]}_classement"), r.get(f"{col[m]}_total")
            noter("partie <= tout", a is None or b is None or a <= b + TOLERANCE_ABS,
                  f"{_fmt(a)} > {_fmt(b)}")
        else:
            noms = [col[m] for m in additives if col[m] in cols]
            if p["axes"] and not (p["seuil"] or p["classement"]):
                partie = _valeurs(req.sql, noms, db_path)        # somme de tous les groupes
            else:
                partie = {c: max((r[cols.index(c)] or 0 for r in resultat["rows"]), default=0)
                          for c in noms}                         # chaque ligne retenue
            tout = _une_ligne({"mesures": additives, "devise": devise}, noms, db_path)
            ecarts = [f"{c} : {_fmt(partie.get(c))} > portefeuille {_fmt(tout.get(c))}"
                      for c in noms if partie.get(c) is not None and tout.get(c) is not None
                      and partie[c] > tout[c] + max(TOLERANCE_ABS, TOLERANCE_REL * tout[c])]
            noter("partie <= tout", not ecarts, " ; ".join(ecarts))

    # 3. composantes : la formule recalculee ligne par ligne avec les valeurs affichees
    for m in mesures:
        M = cat.MESURES[m]
        if not M.get("composantes") or col[m] not in cols:
            continue
        if any(col[c] not in cols for c in M["composantes"]):
            continue
        ecarts = []
        for r in resultat["rows"]:
            v = dict(zip(cols, r))
            if "derive" in M:
                formule = re.sub(r"\{(\w+)\}", lambda g: repr(float(v[col[g.group(1)]] or 0)),
                                 M["derive"])
                attendu = text2sql.run_select(f"SELECT {formule} AS x", db_path)[1][0][0]
            else:
                attendu = sum(float(v[col[c]] or 0) for c in M["composantes"])
            if not _proches(v[col[m]], attendu):
                ecarts.append(f"{_fmt(v[col[m]])} au lieu de {_fmt(attendu)}")
        noter(f"composantes de {m}", not ecarts, " ; ".join(ecarts[:3]))

    # 4. vraisemblance
    hors_bornes = []
    for i, c in enumerate(cols):
        est_pct = c == "part_pct" or (c in cat.MESURES and cat.MESURES[c]["type"] == "pct")
        est_quantite = any(c == col.get(m) for m in mesures) or c.endswith(
            ("_classement", "_total", "_somme")) or c.startswith("nb_")
        for r in resultat["rows"]:
            x = r[i]
            if not isinstance(x, (int, float)):
                continue
            if est_pct and not (-TOLERANCE_ABS <= x <= 100 + TOLERANCE_ABS):
                hors_bornes.append(f"{c} = {x:.2f} %")
            elif est_quantite and x < -TOLERANCE_ABS:
                hors_bornes.append(f"{c} = {_fmt(x)} (négatif)")
    if p["part_du_total"] and "part_pct" in cols and not (p["seuil"] or p["classement"]):
        somme = _valeurs(req.sql, ["part_pct"], db_path).get("part_pct") or 0
        if somme > 100 + TOLERANCE_ABS:
            hors_bornes.append(f"somme des parts = {somme:.2f} %")
    noter("vraisemblance", not hors_bornes, " ; ".join(hors_bornes[:3]))
    return out


def _controles_moyenne(req, resultat: dict, db_path, mesures, additives, col, noter) -> None:
    """5. Moyenne (moyenne_par) : moyenne x nombre = total, ligne par ligne ; et le total
    des valeurs moyennees = le meme calcul fait directement, sans passer par la moyenne."""
    p, cols = req.plan, resultat["cols"]
    ecarts = []
    for r in resultat["rows"]:
        v = dict(zip(cols, r))
        nb = v.get("nb_moyenne") or 0
        for m in mesures:
            c = col[m]
            if v.get(c) is not None and (c + "_somme") in v:
                if not _proches(float(v[c]) * nb, v[c + "_somme"]):
                    ecarts.append(f"{c} : {_fmt(v[c])} x {nb} au lieu de {_fmt(v[c + '_somme'])}")
    noter("moyenne x nombre = total", not ecarts, " ; ".join(ecarts[:3]))
    if p["classement"] or not additives:
        return                                    # un classement ne garde qu'une partie
    noms = [col[m] + "_somme" for m in additives if col[m] + "_somme" in cols]
    sommes = _valeurs(req.sql, noms, db_path)
    direct = {**catalogue.plan_propre(p), "axes": [], "moyenne_par": None}
    if p["moyenne_par"] != catalogue.LIGNE:       # les valeurs non renseignees sont exclues
        direct["filtres"] = direct["filtres"] + [
            {"axe": p["moyenne_par"], "op": "renseigne", "valeurs": []}]
    total = _une_ligne(direct, [col[m] for m in additives], db_path)
    ecarts = [f"{col[m]} : {_fmt(sommes.get(col[m] + '_somme'))} au lieu de "
              f"{_fmt(total.get(col[m]))}" for m in additives
              if not _proches(sommes.get(col[m] + "_somme"), total.get(col[m]))]
    noter("total des moyennes = calcul direct", not ecarts, " ; ".join(ecarts))


def tous_ok(liste: List[dict]) -> bool:
    return all(c["ok"] for c in liste)
