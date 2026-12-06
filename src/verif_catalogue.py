"""
verif_catalogue.py - Tests du catalogue SANS modele de langage (environ une minute).

1. Structure : les cles de jointure sont uniques, un seul snapshot, une mere au plus par
   filiale, chaque code retrouve ses ancetres dans les arbres. Ce sont les hypotheses qui
   garantissent qu'une jointure du catalogue ne perd ni ne duplique aucune ligne.
2. Reconciliation : pour chaque axe, la somme des groupes = le total sans axe.
3. Questions de reference : un plan ecrit a la main pour chaque question (Ahmed + jeux N et
   M) -> SQL du catalogue -> resultat compare au resultat attendu (check_sql.compare).
   Ces plans testent le COMPILATEUR (le calcul) ; le choix du plan par le modele est mesure
   par bench_plan.py.
4. Exemples du prompt du planificateur : chaque plan est valide, et aucun exemple ne
   ressemble a une question de test (sinon bench_plan.py ne mesurerait plus rien).
   Idem pour les phrases-types de la garde par le sens (aucune fuite des questions de test).
5. Controles de coherence (controles.py) : ils passent sur chaque plan de reference.
6. Requetes de reference (validees par un expert) : elles compilent encore.
7. Regles de lecture du programme : elles ne changent le resultat d'aucun plan juste.
8. Controle de couverture du planificateur (moyenne, part, garant, valeur nommee...) : il ne se declenche
   sur aucun plan de reference (sinon il ecarterait des plans justes).
9. Moyennes (moyenne_par) et attributs du garant : SQL du catalogue = SQL ecrit a la main.

Usage (depuis rag_bancaire) :
    python src/verif_catalogue.py             (tout)
    python src/verif_catalogue.py --details   (affiche le SQL des echecs)
"""
import argparse
import difflib
import json
import sys
import time
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent
if str(BASE_DIR) not in sys.path:
    sys.path.insert(0, str(BASE_DIR))

from src import catalogue, text2sql                       # noqa: E402
from src import catalogue_limyx as cat                    # noqa: E402
from src.check_sql import compare                         # noqa: E402

QUESTIONS_AHMED = BASE_DIR / "data" / "limyx" / "questions_limyx.json"
QUESTIONS_NOUVELLES = BASE_DIR / "data" / "limyx" / "questions_nouvelles.json"


def _f(axe, op, *valeurs):
    return {"axe": axe, "op": op, "valeurs": list(valeurs)}


# Plan attendu pour chaque question (None = hors catalogue, la question ira au SQL libre)
PLANS = {
    # ---- 21 questions d'Ahmed ----
    "Q01": {"mesures": ["nb_contreparties"]},
    "Q02": {"mesures": ["taux_change"]},
    "Q29": {"mesures": ["nb_lignes"], "filtres": [_f("pays_risque", "vide")]},
    "Q07": {"mesures": ["ead_nette"], "axes": ["type_instrument"]},
    "Q08": {"mesures": ["ead_brute", "montant_suretes", "montant_garanties"]},
    "Q22": {"mesures": ["montant_alloue", "nb_protections"], "axes": ["type_protection"]},
    "Q30": {"mesures": ["ead_nette"], "axes": ["devise_origine"]},
    "Q09": {"mesures": ["ead_nette"], "axes": ["contrepartie"],
            "classement": {"mesure": "ead_nette", "n": 10}},
    "Q10": {"mesures": ["ead_nette"], "axes": ["pays_residence"],
            "classement": {"mesure": "ead_nette", "n": 10}},
    "Q31": {"mesures": ["ead_nette"], "axes": ["type_contrepartie"]},
    "Q32": {"mesures": ["ead_nette"], "axes": ["entite_juridique"]},
    "Q14": {"mesures": ["nb_debiteurs_couverts"], "axes": ["garant"], "compter": True,
            "seuil": {"mesure": "nb_debiteurs_couverts", "op": ">=", "valeur": 2}},
    "Q15": {"mesures": ["ead_nette"], "axes": ["continent_residence"]},
    "Q26": {"mesures": ["ead_brute", "montant_suretes", "montant_garanties", "ead_nette"],
            "filtres": [_f("instrument", "=", "TK_LN00001")]},
    "Q27": {"mesures": ["risque_transfere", "nb_debiteurs_couverts"], "axes": ["garant"],
            "classement": {"mesure": "risque_transfere", "n": 1}},
    "Q33": {"mesures": ["ead_brute"], "axes": ["classe_bilan"]},
    "Q34": {"mesures": ["nb_contreparties"],
            "conditions": ["est_garant", "couverte_par_garantie"]},
    "Q17": {"mesures": ["nb_instruments", "ead_nette"], "conditions": ["sans_surete"],
            "filtres": [_f("secteur_section", "=", "C")]},
    "Q18": {"mesures": ["ead_nette"], "axes": ["contrepartie"], "synthese_classement": True,
            "classement": {"mesure": "ead_nette", "n": 20}},
    "Q20": {"mesures": ["ead_nette", "nb_contreparties_exposees"], "axes": ["groupe"],
            "classement": {"mesure": "ead_nette", "n": 10}},
    "Q35": {"mesures": ["ead_brute", "montant_couvert", "taux_couverture_pct"],
            "axes": ["secteur_section"], "classement": {"mesure": "taux_couverture_pct", "n": 5}},
    # ---- 16 lectures des questions ambigues ----
    "A01_1": {"mesures": ["ead_brute"]},
    "A01_2": {"mesures": ["ead_nette_debiteurs"]},
    "A01_3": {"mesures": ["ead_nette"]},
    "A02_1": {"mesures": ["ead_nette"], "filtres": [_f("pays_risque", "=", "FR")]},
    "A02_2": {"mesures": ["ead_nette"], "filtres": [_f("pays_residence", "=", "FR")]},
    "A03_1": {"mesures": ["ead_nette"], "filtres": [_f("contrepartie", "=", "TK_CP02415")]},
    "A03_2": {"mesures": ["ead_nette", "nb_contreparties_exposees"],
              "filtres": [_f("groupe", "=", "TK_CP02415")]},
    "A05_1": {"mesures": ["ead_nette"], "filtres": [_f("devise_origine", "=", "USD")]},
    "A05_2": {"mesures": ["ead_nette"], "filtres": [_f("devise_origine", "=", "USD")],
              "devise": "USD"},
    "A05_3": {"mesures": ["ead_nette"], "devise": "USD"},
    "A06_1": {"mesures": ["ead_nette"], "filtres": [_f("contrepartie", "=", "TK_CP00012")]},
    "A06_2": {"mesures": ["ead_nette", "nb_contreparties_exposees"],
              "filtres": [_f("contrepartie", "contient", "12")]},
    "A07_1": {"mesures": ["ead_nette"], "filtres": [_f("secteur_division", "=", "10")]},
    "A07_2": {"mesures": ["ead_nette"], "filtres": [_f("secteur_division", "=", "10", "11")]},
    "A08_1": {"mesures": ["montant_bilan"]},
    "A08_2": {"mesures": ["ead_brute"], "filtres": [_f("classe_bilan", "=", "ON_BALANCE")]},
    # ---- jeu N ----
    "N01": {"mesures": ["nb_contreparties"], "filtres": [_f("type_contrepartie", "=", "TK_BANK")]},
    "N02": {"mesures": ["ead_nette"], "filtres": [_f("type_instrument", "=", "DERIVATIVE")]},
    "N03": {"mesures": ["ead_brute"], "filtres": [_f("type_instrument", "=", "LOAN", "ACCOUNT")]},
    "N04": {"mesures": ["ead_brute"], "axes": ["pays_risque"],
            "classement": {"mesure": "ead_brute", "n": 5}},
    "N05": {"mesures": ["nb_protections"], "filtres": [_f("type_protection", "=", "GUARANTEE")]},
    "N06": {"mesures": ["montant_alloue"], "filtres": [_f("type_protection", "=", "COLLATERAL")]},
    "N07": {"mesures": ["ead_nette"], "filtres": [_f("pays_residence", "=", "JP")]},
    "N08": {"mesures": ["nb_lignes"], "filtres": [_f("facteur_conversion", "vide")]},
    "N09": {"mesures": ["ead_brute"], "filtres": [_f("instrument", "=", "TK_LN00002")]},
    "N10": {"mesures": ["nb_contreparties"], "conditions": ["a_une_mere"]},
    "N11": {"mesures": ["ead_nette"], "filtres": [_f("devise_origine", "=", "GBP")]},
    "N12": {"mesures": ["ead_nette"], "filtres": [_f("secteur_section", "=", "F")]},
    "N13": {"mesures": ["nb_contreparties_exposees"],
            "filtres": [_f("type_instrument", "=", "FACILITY")]},
    "N14": {"mesures": ["risque_transfere"]},
    # ---- jeu M ----
    "M01": {"mesures": ["ead_nette"], "axes": ["type_contrepartie"]},
    "M02": {"mesures": ["ead_nette"], "filtres": [_f("devise_origine", "=", "USD")],
            "part_du_total": True},
    "M03": {"mesures": ["ead_brute"], "filtres": [_f("type_contrepartie", "=", "TK_RETAIL")]},
    "M04": {"mesures": ["nb_lignes"], "filtres": [_f("devise_origine", "vide")]},
    "M05": {"mesures": ["ead_nette"], "filtres": [_f("pays_residence", "=", "DE", "FR")]},
    "M06": {"mesures": ["nb_instruments"], "conditions": ["sans_garantie"],
            "filtres": [_f("type_instrument", "=", "LOAN")]},
    "M07": {"mesures": ["ead_brute"], "axes": ["secteur_section"],
            "filtres": [_f("secteur_section", "=", "C", "K")]},
    "M08": {"mesures": ["ead_nette"], "axes": ["contrepartie"],
            "classement": {"mesure": "ead_nette", "n": 1}},
    "M09": {"mesures": ["taux_couverture_pct"]},
    "M10": {"mesures": ["nb_contreparties"], "conditions": ["est_mere"]},
    "M11": {"mesures": ["ead_nette"], "filtres": [_f("continent_residence", "=", "AMER")]},
    "M12": {"mesures": ["ead_nette"], "filtres": [_f("type_instrument", "=", "DERIVATIVE"),
                                                  _f("devise_origine", "=", "USD")]},
}

# Mesures additives a reconcilier (somme des groupes = total), par fait
ADDITIVES = {"expositions": ["ead_nette", "ead_brute", "nb_lignes"],
             "protections": ["montant_alloue"],
             "contreparties": ["nb_contreparties"]}


def ok(cond: bool) -> str:
    return "✔" if cond else "✘"


# =============================================================================
#  1. Structure
# =============================================================================
def structure(con) -> int:
    print("1. Structure (hypothèses des jointures)")
    controles = []
    vus = set()
    for ax in cat.AXES.values():                      # tables de libelles : code unique
        et = ax.get("etiquette")
        if et and (et[0], et[1]) not in vus:
            vus.add((et[0], et[1]))
            controles.append((f"code unique dans {et[0]}.{et[1]}",
                              f"SELECT COUNT(*) FROM (SELECT {et[1]} FROM {et[0]} "
                              f"GROUP BY {et[1]} HAVING COUNT(*) > 1)"))
    controles.append(("contrepartie unique par snapshot",
                      "SELECT COUNT(*) FROM (SELECT SNAPSHOT_KEY, COUNTERPARTY_CODE FROM "
                      "LM_REF_COUNTERPARTY GROUP BY 1, 2 HAVING COUNT(*) > 1)"))
    for nom, F in cat.FAITS.items():
        controles.append((f"un seul snapshot ({F['table']})",
                          f"SELECT MAX(0, COUNT(DISTINCT SNAPSHOT_KEY) - 1) FROM {F['table']}"))
    controles.append(("une mère au plus par filiale (liens actifs)",
                      "SELECT COUNT(*) FROM (SELECT l.TARGET_CPTY_CODE FROM "
                      f"LM_REF_COUNTERPARTY_LINK l WHERE {cat._LIEN_ACTIF} "
                      "GROUP BY 1 HAVING COUNT(DISTINCT l.SOURCE_CPTY_CODE) > 1)"))
    cte = lambda *noms: "WITH RECURSIVE " + ", ".join(c for n in noms for c in cat.CTES[n]) + " "
    controles.append(("chaque secteur d'exposition a une section NACE",
                      cte("carte_secteurs") + "SELECT COUNT(*) FROM LM_EXPO_RESULT e LEFT JOIN "
                      "carte_secteurs cs ON cs.sector_code = e.SECTOR_CODE WHERE cs.section IS NULL"))
    controles.append(("chaque pays a un continent",
                      cte("carte_regions") + "SELECT COUNT(*) FROM LM_REF_COUNTRY k LEFT JOIN "
                      "carte_regions rr ON rr.region_code = k.REGION_CODE WHERE rr.continent IS NULL"))
    controles.append(("chaque type d'instrument exposé a une classe de bilan",
                      cte("carte_types") + "SELECT COUNT(*) FROM LM_EXPO_RESULT e LEFT JOIN "
                      "carte_types ct ON ct.type_code = e.INSTRUMENT_TYPE_CD WHERE ct.classe IS NULL"))
    controles.append(("chaque contrepartie a une seule tête de groupe",
                      cte("carte_groupes") + "SELECT COUNT(*) FROM (SELECT cpty FROM "
                      "carte_groupes GROUP BY cpty HAVING COUNT(*) <> 1)"))
    erreurs = 0
    for texte, sql in controles:
        n = con.execute(sql).fetchone()[0]
        erreurs += n != 0
        print(f"   {ok(n == 0)} {texte}" + ("" if n == 0 else f" : {n} problème(s)"))
    return erreurs


# =============================================================================
#  2. Reconciliation
# =============================================================================
def reconciliation(con) -> int:
    print("\n2. Réconciliation : somme des groupes = total, pour chaque axe")
    erreurs = 0
    for fait, mesures in ADDITIVES.items():
        total_req = catalogue.compiler({"mesures": mesures}, verifier=False)
        totaux = con.execute(f"SELECT {', '.join(mesures)} FROM ({total_req.sql})").fetchone()
        axes = [a for a, d in cat.AXES.items() if fait in d["par_fait"]]
        ko = []
        for a in axes:
            req = catalogue.compiler({"mesures": mesures, "axes": [a]}, verifier=False)
            sommes = con.execute("SELECT " + ", ".join(f"SUM({m})" for m in mesures)
                                 + f" FROM ({req.sql})").fetchone()
            for m, t, s in zip(mesures, totaux, sommes):
                if abs((s or 0) - (t or 0)) > max(0.01, 1e-9 * abs(t or 0)):
                    ko.append(f"{a}/{m} : {s} au lieu de {t}")
        erreurs += len(ko)
        print(f"   {ok(not ko)} {fait} : {len(axes)} axes × {len(mesures)} mesures"
              + "".join(f"\n        ✘ {k}" for k in ko))
    return erreurs


# =============================================================================
#  3. Questions de reference
# =============================================================================
def attendus() -> dict:
    """Resultat attendu de chaque question : fichier d'Ahmed + SQL de reference N et M."""
    res = {}
    d = json.loads(QUESTIONS_AHMED.read_text(encoding="utf-8"))
    for q in d["questions"] + [l for a in d["ambigues"] for l in a["lectures"]]:
        res[q["id"]] = q
    if QUESTIONS_NOUVELLES.exists():
        for jeu in json.loads(QUESTIONS_NOUVELLES.read_text(encoding="utf-8"))["jeux"]:
            for q in jeu["questions"]:
                cols, rows = text2sql.run_select(q["sql_reference"])
                res[q["id"]] = {"id": q["id"], "question": q["question"], "ordre": False,
                                "colonnes": [f"C{i}" for i in range(len(cols))],
                                "lignes": [list(r) for r in rows]}
    return res


def questions(details: bool) -> tuple:
    print("\n3. Questions de référence (plan écrit à la main -> SQL du catalogue)")
    ref = attendus()
    bons = faux = hors = 0
    for qid, plan in PLANS.items():
        q = ref.get(qid)
        if q is None:
            continue
        if plan is None:
            hors += 1
            print(f"   ·  {qid:6} hors catalogue (ira au SQL libre) : {q['question'][:70]}")
            continue
        t = time.time()
        try:
            req = catalogue.compiler(plan)
            res = catalogue.executer(req)
            bon, why = compare(q, res["cols"], res["rows"])
        except Exception as e:                     # noqa: BLE001 - on veut tout voir
            bon, why, req = False, f"{type(e).__name__} : {e}", None
        bons += bon
        faux += not bon
        print(f"   {ok(bon)}  {qid:6} {time.time() - t:4.1f} s  {q['question'][:70]}")
        if not bon:
            print(f"         {why}")
            if details and req:
                print(f"         {req.interpretation}\n         {req.sql}")
    return bons, faux, hors


# =============================================================================
#  4. Exemples du prompt du planificateur
# =============================================================================
SIMILARITE_MAX = 0.70      # au-dela, un exemple est trop proche d'une question de test


def questions_de_test() -> list:
    d = json.loads(QUESTIONS_AHMED.read_text(encoding="utf-8"))
    tests = [q["question"] for q in d["questions"] + d["non_traitables"] + d["a_refuser"]]
    tests += [a["question"] for a in d["ambigues"]]
    tests += [l["question"] for a in d["ambigues"] for l in a["lectures"]]
    if QUESTIONS_NOUVELLES.exists():
        for jeu in json.loads(QUESTIONS_NOUVELLES.read_text(encoding="utf-8"))["jeux"]:
            tests += [q["question"] for q in jeu["questions"]]
    return tests


def exemples() -> int:
    from src import planificateur
    print("\n4. Exemples du prompt (planificateur.EXEMPLES)")
    tests, n = questions_de_test(), text2sql.norm
    erreurs, pire = 0, 0.0
    for question, _, plan in planificateur.EXEMPLES:
        if not plan.get("hors_catalogue"):
            try:
                catalogue.compiler(plan)
            except catalogue.PlanInvalide as e:
                erreurs += 1
                print(f"   ✘ plan invalide : {question[:60]} ({e})")
        for t in tests:
            r = difflib.SequenceMatcher(None, n(question), n(t)).ratio()
            pire = max(pire, r)
            if r >= SIMILARITE_MAX:
                erreurs += 1
                print(f"   ✘ trop proche d'une question de test ({r:.2f}) : {question[:50]}"
                      f" ~ {t[:50]}")
    print(f"   {ok(erreurs == 0)} {len(planificateur.EXEMPLES)} exemples valides ; similarité "
          f"maximale avec les {len(tests)} questions de test : {pire:.2f} "
          f"(limite {SIMILARITE_MAX})")
    # meme regle pour les phrases-types de la garde par le sens (ecrites et generees)
    from src import semantic_guard
    phrases = [p for ps in semantic_guard.RULESETS["limyx"].values() for p in ps]
    pire_g = 0.0
    for p in phrases:
        for t in tests:
            r = difflib.SequenceMatcher(None, n(p), n(t)).ratio()
            pire_g = max(pire_g, r)
            if r >= SIMILARITE_MAX:
                erreurs += 1
                print(f"   ✘ phrase de la garde trop proche d'une question de test ({r:.2f}) : "
                      f"{p[:50]} ~ {t[:50]}")
    print(f"   {ok(pire_g < SIMILARITE_MAX)} {len(phrases)} phrases-types de la garde ; "
          f"similarité maximale avec les questions de test : {pire_g:.2f}")
    return erreurs


def controles_plans() -> int:
    """Les controles de coherence (controles.py) passent sur chaque plan de reference :
    sinon ils signaleraient a tort des reponses justes."""
    from src import controles
    print("\n5. Contrôles de cohérence (controles.py) sur les plans de référence")
    erreurs = n = 0
    for qid, plan in PLANS.items():
        if plan is None:
            continue
        req = catalogue.compiler(plan)
        rates = [c for c in controles.controles(req, catalogue.executer(req)) if not c["ok"]]
        n += 1
        if rates:
            erreurs += 1
            print(f"   ✘ {qid} : " + " ; ".join(f"{c['controle']} {c['detail']}" for c in rates))
    print(f"   {ok(erreurs == 0)} {n - erreurs}/{n} plans passent tous leurs contrôles")
    return erreurs


def regles_de_lecture() -> int:
    """Les regles de lecture du programme (planificateur.regles_lecture) ne changent le
    resultat d'aucun plan de reference : appliquees a un plan juste, il reste juste."""
    from src import planificateur
    import copy
    print("\n7. Règles de lecture (planificateur.regles_lecture) sur les plans de référence")
    ref = attendus()
    erreurs = touches = 0
    for qid, plan in PLANS.items():
        q = ref.get(qid)
        if plan is None or q is None:
            continue
        p = copy.deepcopy(plan)
        notes = planificateur.regles_lecture(q["question"], p)
        if not notes:
            continue
        touches += 1
        res = catalogue.executer(catalogue.compiler(p))
        bon, why = compare(q, res["cols"], res["rows"])
        if not bon:
            erreurs += 1
            print(f"   ✘ {qid} : {' ; '.join(notes)} -> {why}")
    print(f"   {ok(erreurs == 0)} {touches} plan(s) modifié(s) par une règle, "
          f"{erreurs} résultat(s) changé(s)")
    return erreurs


def couverture_plans() -> int:
    """Le controle de couverture (planificateur.couverture) ne signale aucun plan de
    reference : appliques a la question d'origine, ces plans juste sont « complets »."""
    from src import planificateur
    print("\n8. Contrôle de couverture (planificateur.couverture) sur les plans de référence")
    ref = attendus()
    erreurs = n = 0
    for qid, plan in PLANS.items():
        q = ref.get(qid)
        if plan is None or q is None:
            continue
        n += 1
        manque = planificateur.couverture(q["question"], catalogue.compiler(plan).plan)
        if manque:
            erreurs += 1
            print(f"   ✘ {qid} : {manque['gravite']} - {manque['raison']}")
    # les exemples du prompt non plus : le prompt n'enseigne pas un plan que le controle conteste
    for ex in planificateur.EXEMPLES:
        if not isinstance(ex[-1], dict) or ex[-1].get("hors_catalogue"):
            continue
        n += 1
        manque = planificateur.couverture(ex[0], catalogue.compiler(ex[-1]).plan)
        if manque:
            erreurs += 1
            print(f"   ✘ exemple « {ex[0]} » : {manque['gravite']} - {manque['raison']}")
    print(f"   {ok(erreurs == 0)} {n - erreurs}/{n} plans jugés complets (référence + exemples)")
    return erreurs


_E = "LM_EXPO_RESULT"
_A = "LM_EXPO_CRM_ALLOCATION"
_CP = "JOIN LM_REF_COUNTERPARTY c ON c.COUNTERPARTY_CODE = e.COUNTERPARTY_CODE"
_GR = "JOIN LM_REF_COUNTERPARTY g ON g.COUNTERPARTY_CODE = a.GUARANTOR_CPTY_CODE"
# (plan, SQL ecrit a la main SANS le catalogue) : moyennes et attributs du garant
MOYENNES_GARANT = [
    ({"mesures": ["ead_nette"], "moyenne_par": "contrepartie"},
     f"SELECT SUM(EAD_AMT) * 1.0 / COUNT(DISTINCT COUNTERPARTY_CODE) FROM {_E}"),
    ({"mesures": ["ead_brute"], "moyenne_par": "ligne"},
     f"SELECT AVG(GROSS_EAD_AMT) FROM {_E} WHERE INSTRUMENT_TYPE_CD <> 'GUARANTEE'"),
    ({"mesures": ["nb_lignes"], "moyenne_par": "contrepartie"},
     f"SELECT COUNT(*) * 1.0 / COUNT(DISTINCT COUNTERPARTY_CODE) FROM {_E}"),
    ({"mesures": ["montant_bilan"], "axes": ["type_instrument"], "moyenne_par": "instrument"},
     f"SELECT INSTRUMENT_TYPE_CD, SUM(ON_BALANCE_AMT) * 1.0 / COUNT(DISTINCT INSTRUMENT_CODE) "
     f"FROM {_E} WHERE INSTRUMENT_TYPE_CD <> 'GUARANTEE' GROUP BY 1"),
    ({"mesures": ["ead_nette"], "moyenne_par": "pays_risque"},
     f"SELECT SUM(EAD_AMT) * 1.0 / COUNT(DISTINCT RISK_COUNTRY_CODE) FROM {_E} "
     "WHERE RISK_COUNTRY_CODE IS NOT NULL"),
    ({"mesures": ["ead_nette"], "axes": ["pays_residence"], "moyenne_par": "contrepartie",
      "classement": {"mesure": "ead_nette", "n": 3, "ordre": "desc"}},
     f"SELECT c.COUNTRY_CODE, SUM(e.EAD_AMT) * 1.0 / COUNT(DISTINCT e.COUNTERPARTY_CODE) AS m "
     f"FROM {_E} e {_CP} GROUP BY 1 ORDER BY m DESC LIMIT 3"),
    ({"mesures": ["nb_contreparties"], "moyenne_par": "pays_residence"},
     "SELECT COUNT(*) * 1.0 / COUNT(DISTINCT COUNTRY_CODE) FROM LM_REF_COUNTERPARTY "
     "WHERE IS_ACTIVE_FLAG = 1 AND COUNTRY_CODE IS NOT NULL"),
    ({"mesures": ["montant_alloue"], "moyenne_par": "protection",
      "filtres": [_f("type_protection", "=", "GUARANTEE")]},
     f"SELECT SUM(ALLOCATED_AMT) * 1.0 / COUNT(DISTINCT CRM_CODE) FROM {_A} "
     "WHERE CRM_TYPE_CD = 'GUARANTEE'"),
    ({"mesures": ["risque_transfere"], "filtres": [_f("type_garant", "=", "TK_BANK")]},
     f"SELECT SUM(a.ALLOCATED_AMT) FROM {_A} a {_GR} WHERE a.CRM_TYPE_CD = 'GUARANTEE' "
     "AND g.COUNTERPARTY_TYPE_CD = 'TK_BANK'"),
    ({"mesures": ["nb_garants"], "axes": ["type_garant"]},           # sûretés : sans garant
     f"SELECT g.COUNTERPARTY_TYPE_CD, COUNT(DISTINCT a.GUARANTOR_CPTY_CODE) FROM {_A} a "
     f"LEFT {_GR} GROUP BY 1"),
    ({"mesures": ["montant_alloue"], "axes": ["pays_garant"],
      "filtres": [_f("type_protection", "=", "GUARANTEE")],
      "classement": {"mesure": "montant_alloue", "n": 3, "ordre": "desc"}},
     f"SELECT g.COUNTRY_CODE, SUM(a.ALLOCATED_AMT) AS m FROM {_A} a {_GR} "
     "WHERE a.CRM_TYPE_CD = 'GUARANTEE' GROUP BY 1 ORDER BY m DESC LIMIT 3"),
]


def moyennes_garant() -> int:
    from src import controles
    print("\n9. Moyennes (moyenne_par) et attributs du garant : catalogue = SQL écrit à la main")
    erreurs = 0
    for plan, sql in MOYENNES_GARANT:
        req = catalogue.compiler(plan)
        r = catalogue.executer(req)
        cols, rows = text2sql.run_select(sql)
        attendu = {"colonnes": [f"C{i}" for i in range(len(cols))],
                   "lignes": [list(x) for x in rows], "ordre": False}
        bon, why = compare(attendu, r["cols"], r["rows"])
        rates = [c for c in controles.controles(req, r) if not c["ok"]]
        if not bon or rates:
            erreurs += 1
            print(f"   ✘ {req.interpretation[:80]} : {why or ''} "
                  + " ; ".join(f"{c['controle']} {c['detail']}" for c in rates))
    print(f"   {ok(erreurs == 0)} {len(MOYENNES_GARANT) - erreurs}/{len(MOYENNES_GARANT)} "
          "justes, contrôles passés")
    return erreurs


_FX = "LM_MKT_FX_RATE"
_CPA = "FROM LM_REF_COUNTERPARTY c WHERE c.IS_ACTIVE_FLAG = 1"
_LIEN = ("SELECT 1 FROM LM_REF_COUNTERPARTY_LINK l WHERE l.IS_ACTIVE_FLAG = 1 "
         "AND l.LINK_END_DT IS NULL AND l.LINK_TYPE_CD IN ('CONTROL', 'GROUP')")
# (plan, SQL ecrit a la main SANS le catalogue) : taux calcules et conditions contraires
TAUX_CONTRAIRES = [
    # paire non publiee : inverse (EUR -> USD = 1 / taux USD -> EUR)
    ({"mesures": ["taux_change"], "filtres": [_f("devise_source", "=", "EUR"),
                                                _f("devise_cible", "=", "USD")]},
     f"SELECT 'EUR', 'USD', 1.0 / MID_RT, 'calculé : 1 / taux USD -> EUR' FROM {_FX} "
     "WHERE FROM_CURRENCY_CODE = 'USD' AND TO_CURRENCY_CODE = 'EUR' AND IS_ACTIVE_FLAG = 1"),
    # croise via l'euro (USD -> GBP = taux USD -> EUR / taux GBP -> EUR)
    ({"mesures": ["taux_change"], "filtres": [_f("devise_source", "=", "USD"),
                                                _f("devise_cible", "=", "GBP")]},
     f"SELECT 'USD', 'GBP', u.MID_RT / g.MID_RT FROM {_FX} u, {_FX} g "
     "WHERE u.FROM_CURRENCY_CODE = 'USD' AND u.TO_CURRENCY_CODE = 'EUR' AND u.IS_ACTIVE_FLAG = 1 "
     "AND g.FROM_CURRENCY_CODE = 'GBP' AND g.TO_CURRENCY_CODE = 'EUR' AND g.IS_ACTIVE_FLAG = 1"),
    # paire publiee : le taux publie, dit « publié »
    ({"mesures": ["taux_change"], "filtres": [_f("devise_source", "=", "GBP"),
                                                _f("devise_cible", "=", "EUR")]},
     f"SELECT FROM_CURRENCY_CODE, TO_CURRENCY_CODE, MID_RT, 'publié' FROM {_FX} "
     "WHERE FROM_CURRENCY_CODE = 'GBP' AND TO_CURRENCY_CODE = 'EUR' AND IS_ACTIVE_FLAG = 1"),
    # une devise source, toutes les cibles : les inverses
    ({"mesures": ["taux_change"], "filtres": [_f("devise_source", "=", "EUR")]},
     f"SELECT 'EUR', FROM_CURRENCY_CODE, 1.0 / MID_RT FROM {_FX} "
     "WHERE TO_CURRENCY_CODE = 'EUR' AND IS_ACTIVE_FLAG = 1"),
    # sans devise precise : les taux publies seuls (Q02 inchangee)
    ({"mesures": ["taux_change"]},
     f"SELECT FROM_CURRENCY_CODE, TO_CURRENCY_CODE, MID_RT FROM {_FX} WHERE IS_ACTIVE_FLAG = 1"),
    ({"mesures": ["nb_contreparties"], "conditions": ["non_exposee"]},
     f"SELECT COUNT(*) {_CPA} AND NOT EXISTS (SELECT 1 FROM {_E} x "
     "WHERE x.COUNTERPARTY_CODE = c.COUNTERPARTY_CODE)"),
    ({"mesures": ["nb_contreparties"], "conditions": ["sans_mere"]},
     f"SELECT COUNT(*) {_CPA} AND NOT EXISTS ({_LIEN} "
     "AND l.TARGET_CPTY_CODE = c.COUNTERPARTY_CODE)"),
    ({"mesures": ["nb_contreparties"], "conditions": ["sans_filiale"]},
     f"SELECT COUNT(*) {_CPA} AND NOT EXISTS ({_LIEN} "
     "AND l.SOURCE_CPTY_CODE = c.COUNTERPARTY_CODE)"),
    ({"mesures": ["nb_contreparties"], "conditions": ["non_garant"]},
     f"SELECT COUNT(*) {_CPA} AND NOT EXISTS (SELECT 1 FROM {_A} x "
     "WHERE x.GUARANTOR_CPTY_CODE = c.COUNTERPARTY_CODE)"),
    # taux de couverture par type de protection (lignes de transfert exclues)
    ({"mesures": ["taux_couverture_garanties_pct"]},
     f"SELECT 100.0 * SUM(GUARANTEE_OUT_AMT) / SUM(GROSS_EAD_AMT) FROM {_E} "
     "WHERE INSTRUMENT_TYPE_CD <> 'GUARANTEE'"),
    ({"mesures": ["taux_couverture_suretes_pct"], "filtres": [_f("type_instrument", "=", "LOAN")]},
     f"SELECT 100.0 * SUM(COLLATERAL_AMT) / SUM(GROSS_EAD_AMT) FROM {_E} "
     "WHERE INSTRUMENT_TYPE_CD = 'LOAN'"),
    # conditions de groupe sur les expositions
    ({"mesures": ["ead_nette"], "conditions": ["est_mere"]},
     f"SELECT SUM(e.EAD_AMT) FROM {_E} e WHERE EXISTS ({_LIEN} "
     "AND l.SOURCE_CPTY_CODE = e.COUNTERPARTY_CODE)"),
    ({"mesures": ["ead_nette"], "conditions": ["sans_mere"]},
     f"SELECT SUM(e.EAD_AMT) FROM {_E} e WHERE NOT EXISTS ({_LIEN} "
     "AND l.TARGET_CPTY_CODE = e.COUNTERPARTY_CODE)"),
    ({"mesures": ["nb_contreparties"], "conditions": ["exposee", "non_couverte_par_garantie"]},
     f"SELECT COUNT(*) {_CPA} AND EXISTS (SELECT 1 FROM {_E} x "
     "WHERE x.COUNTERPARTY_CODE = c.COUNTERPARTY_CODE) AND NOT EXISTS (SELECT 1 FROM "
     f"{_A} x WHERE x.COUNTERPARTY_CODE = c.COUNTERPARTY_CODE AND x.CRM_TYPE_CD = 'GUARANTEE')"),
]


def taux_et_contraires() -> int:
    print("\n10. Taux de change calculés et conditions contraires : catalogue = SQL écrit à "
          "la main")
    erreurs = 0
    for plan, sql in TAUX_CONTRAIRES:
        req = catalogue.compiler(plan)
        r = catalogue.executer(req)
        cols, rows = text2sql.run_select(sql)
        attendu = {"colonnes": [f"C{i}" for i in range(len(cols))],
                   "lignes": [list(x) for x in rows], "ordre": False}
        bon, why = compare(attendu, r["cols"], r["rows"])
        if not bon:
            erreurs += 1
            print(f"   ✘ {req.interpretation[:80]} : {why}")
    # chaque condition et son contraire se partagent tout le perimetre, sur chaque source
    partages = 0
    for pos, (neg, _) in cat.CONTRAIRES.items():
        for fait in cat.CONDITIONS[pos]["par_fait"]:
            m = ADDITIVES[fait][0]
            total = catalogue.executer(catalogue.compiler({"mesures": [m]}))["rows"][0][0]
            n = [catalogue.executer(catalogue.compiler(
                {"mesures": [m], "conditions": [c]}))["rows"][0][0] for c in (pos, neg)]
            partages += 1
            if abs(n[0] + n[1] - total) > 1e-6 * max(1.0, abs(total)):
                erreurs += 1
                print(f"   ✘ {fait} : {pos} ({n[0]}) + {neg} ({n[1]}) ≠ {total} ({m})")
    nb = len(TAUX_CONTRAIRES) + partages
    print(f"   {ok(erreurs == 0)} {nb - erreurs}/{nb} justes (dont {partages} "
          "partages condition + contraire = total)")
    return erreurs


NOMS = [
    # nom complet d'une contrepartie : elle seule (pas 3770 a 3779, dont le nom le contient)
    ({"mesures": ["montant_alloue"], "filtres": [_f("contrepartie", "contient",
                                                     "Testkit Counterparty 377")]},
     f"SELECT SUM(ALLOCATED_AMT) FROM {_A} WHERE COUNTERPARTY_CODE = 'TK_CP00377'"),
    # morceau de nom : tous les noms qui le contiennent
    ({"mesures": ["ead_nette"], "filtres": [_f("contrepartie", "contient", "Counterparty 377")]},
     f"SELECT SUM(e.EAD_AMT), COUNT(DISTINCT e.COUNTERPARTY_CODE) FROM {_E} e "
     "JOIN LM_REF_COUNTERPARTY c ON c.COUNTERPARTY_CODE = e.COUNTERPARTY_CODE "
     "WHERE c.COUNTERPARTY_NAME LIKE '%Counterparty 377%'"),
]


def noms_exacts() -> int:
    """« contient » + nom complet d'une entite = cette entite seule ; un morceau de nom reste
    une recherche (SQL ecrit a la main)."""
    print("\n12. Filtre par nom : nom complet = une seule contrepartie, morceau = recherche")
    erreurs = 0
    for plan, sql in NOMS:
        req = catalogue.compiler(plan)
        r = catalogue.executer(req)
        cols, rows = text2sql.run_select(sql)
        attendu = {"colonnes": [f"C{i}" for i in range(len(cols))],
                   "lignes": [list(x) for x in rows], "ordre": False}
        bon, why = compare(attendu, r["cols"], r["rows"])
        if not bon:
            erreurs += 1
            print(f"   ✘ {req.interpretation[:80]} : {why}")
    print(f"   {ok(erreurs == 0)} {len(NOMS) - erreurs}/{len(NOMS)} justes")
    return erreurs


def vocabulaire_domaine() -> int:
    """La garde « hors domaine » (mots-cles) laisse passer chaque libelle du catalogue : une
    question sur ce que le catalogue sait calculer n'est jamais refusee comme hors domaine."""
    from src import guard
    print("\n11. Garde « hors domaine » : chaque libellé du catalogue est dans le domaine")
    libelles = [m["libelle"] for m in cat.MESURES.values() if not m.get("interne")]
    libelles += [c["libelle"] for c in cat.CONDITIONS.values()]
    for a in cat.AXES.values():
        libelles += [a["libelle"]] + [d["libelle"] for d in a["par_fait"].values()
                                      if d.get("libelle")]
    erreurs = 0
    for lib in libelles:
        if guard.check_domaine(lib, text2sql.DB_PATH):
            erreurs += 1
            print(f"   ✘ refusé comme hors domaine : {lib}")
    print(f"   {ok(erreurs == 0)} {len(libelles) - erreurs}/{len(libelles)} libellés dans le domaine")
    return erreurs


def references_validees() -> int:
    """Chaque requete de reference compile encore ; signale celles qui ressemblent a une
    question de test (les benchmarks les desactivent, mais mieux vaut le savoir)."""
    from src import references
    refs = references.charger()
    print(f"\n6. Requêtes de référence ({len(refs)})")
    erreurs, proches = 0, 0
    tests, n = questions_de_test(), text2sql.norm
    for r in refs:
        try:
            catalogue.compiler(r["plan"])
        except catalogue.PlanInvalide as e:
            erreurs += 1
            print(f"   ✘ ne compile plus : {r['question'][:60]} ({e})")
        if any(difflib.SequenceMatcher(None, n(r["question"]), n(t)).ratio() >= SIMILARITE_MAX
               for t in tests):
            proches += 1
    print(f"   {ok(erreurs == 0)} {len(refs) - erreurs}/{len(refs)} compilent"
          + (f" ; {proches} proche(s) d'une question de test (désactivées pendant les benchs)"
             if proches else ""))
    return erreurs


def main():
    sys.stdout.reconfigure(encoding="utf-8")
    ap = argparse.ArgumentParser()
    ap.add_argument("--details", action="store_true")
    a = ap.parse_args()
    t0 = time.time()
    con = text2sql.connect()
    try:
        e1 = structure(con)
        e2 = reconciliation(con)
    finally:
        con.close()
    bons, faux, hors = questions(a.details)
    e4 = exemples()
    e5 = controles_plans()
    e6 = references_validees()
    e7 = regles_de_lecture()
    e8 = couverture_plans()
    e9 = moyennes_garant()
    e10 = taux_et_contraires()
    e11 = vocabulaire_domaine()
    e12 = noms_exacts()
    print(f"\nBilan : structure {ok(e1 == 0)} · réconciliation {ok(e2 == 0)} · "
          f"questions {bons}/{bons + faux} justes, {hors} hors catalogue · "
          f"exemples {ok(e4 == 0)} · contrôles {ok(e5 == 0)} · références {ok(e6 == 0)} · "
          f"règles {ok(e7 == 0)} · couverture {ok(e8 == 0)} · moyennes/garant {ok(e9 == 0)} · "
          f"taux/contraires {ok(e10 == 0)} · domaine {ok(e11 == 0)} · noms {ok(e12 == 0)} · "
          f"{time.time() - t0:.0f} s")
    sys.exit(1 if (e1 or e2 or faux or e4 or e5 or e6 or e7 or e8 or e9 or e10 or e11
                   or e12) else 0)


if __name__ == "__main__":
    main()
