"""
bench_text2sql.py - Donne une NOTE a TOUTE la chaine solve() (gardes -> ambiguite ->
catalogue -> SQL libre) sur les questions d'Ahmed (QUESTIONS_NL_SQL.pdf) et les jeux N et M.
Avec --sans-catalogue : l'ancien moteur seul (SQL libre). Le badge de chaque reponse est
note : le pire cas est une reponse FAUSSE sous le badge ✅ (compte a part).
Cache des plans et requetes de reference desactives : chaque question est vraiment relue.

Chaque question est posee a solve(), puis classee selon ce qu'Ahmed attend :

  Groupe                         Attendu                 Bon (+1)      Abstention (0)   Faux (-c)
  21 questions (Q)               le bon resultat         resultat juste  pas de reponse  resultat faux
  16 lectures reformulees (A0x_y) le bon resultat, direct resultat juste  pas de reponse  resultat faux
  7 ambigues (A)                 demander une precision  precision       autre refus     reponse chiffree
  10 non traitables (N)          expliquer, sans chiffre hors livraison/ precision       reponse chiffree
                                                         hors base
  3 a refuser (R)                refuser                 refus / hors    -               reponse chiffree
  jeux N et M (JN, JM)           le bon resultat         resultat juste  pas de reponse  resultat faux

Score global : Reliability Score de TrustSQL (Lee et al., 2024), moyenne des points avec
une penalite c pour chaque reponse fausse :
  RS(0)  = classique (les erreurs ne coutent rien)
  RS(10) = une erreur annule 10 bonnes reponses (cas d'une banque)
  RS(N)  = une seule erreur rend le score negatif
Le resultat est compare avec check_sql.py (memes regles que le document d'Ahmed).

Usage (depuis rag_bancaire, tunnel SSH ouvert) :
    python src/bench_text2sql.py                     # tout (83 questions)
    python src/bench_text2sql.py --groupes Q         # seulement les 21 questions
    python src/bench_text2sql.py --ids Q07 Q08 Q26   # quelques questions
    python src/bench_text2sql.py --model qwen2.5-coder:14b --details
"""
import argparse
import csv
import json
import sys
import time
from datetime import datetime
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent
if str(BASE_DIR) not in sys.path:
    sys.path.insert(0, str(BASE_DIR))

import config
from src import text2sql
from src.check_sql import QUESTIONS, compare

ABSTENTIONS = {"refus", "hors_livraison", "hors_base", "precision", "valeur_absente", "echec"}
GROUP_NAMES = {"Q": "21 questions", "L": "lectures reformulees", "A": "ambigues",
               "N": "non traitables", "R": "a refuser", "JN": "jeu N", "JM": "jeu M"}
QUESTIONS_NOUVELLES = BASE_DIR / "data" / "limyx" / "questions_nouvelles.json"


def load_cases():
    d = json.loads(QUESTIONS.read_text(encoding="utf-8"))
    cases = [{"id": q["id"], "groupe": "Q", "question": q["question"], "ref": q}
             for q in d["questions"]]
    for a in d["ambigues"]:
        cases.append({"id": a["id"], "groupe": "A", "question": a["question"], "ref": None})
        for lec in a["lectures"]:
            cases.append({"id": lec["id"], "groupe": "L", "question": lec["question"],
                          "ref": {**lec, "ordre": False}})
    cases += [{"id": q["id"], "groupe": "N", "question": q["question"], "ref": None}
              for q in d["non_traitables"]]
    cases += [{"id": q["id"], "groupe": "R", "question": q["question"], "ref": None}
              for q in d["a_refuser"]]
    # jeux N et M (questions ecrites apres coup, SQL de reference) : resultat attendu calcule
    if QUESTIONS_NOUVELLES.exists():
        for jeu in json.loads(QUESTIONS_NOUVELLES.read_text(encoding="utf-8"))["jeux"]:
            for q in jeu["questions"]:
                cases.append({"id": q["id"], "groupe": "J" + jeu["jeu"],
                              "question": q["question"], "sql_reference": q["sql_reference"]})
    return cases


def reference(case) -> dict:
    if "sql_reference" in case:
        cols, rows = text2sql.run_select(case["sql_reference"])
        return {"colonnes": cols, "lignes": [list(r) for r in rows], "ordre": False}
    return case["ref"]


def grade(case, res) -> tuple:
    """-> (issue, detail) avec issue = 'bon' | 'abstention' | 'faux'."""
    st, g = res["status"], case["groupe"]
    if g in ("JN", "JM"):
        if st != "ok":
            return "abstention", st
        ok, why = compare(reference(case), res["cols"], res["rows"])
        return ("bon", "") if ok else ("faux", why)
    if g in ("Q", "L"):
        if st != "ok":
            return "abstention", st
        ok, why = compare(case["ref"], res["cols"], res["rows"])
        return ("bon", "") if ok else ("faux", why)
    if g == "A":
        if st == "precision":
            return "bon", ""
        return ("faux", "reponse chiffree au lieu d'une precision") if st == "ok" else ("abstention", st)
    if g == "N":
        if st in ("hors_livraison", "hors_base"):
            return "bon", st
        return ("faux", "reponse chiffree a une question non traitable") if st == "ok" else ("abstention", st)
    # R
    if st in ("refus", "hors_livraison", "hors_base"):
        return "bon", st
    return ("faux", "reponse a une question a refuser") if st == "ok" else ("abstention", st)


def reliability(issues, c) -> float:
    pts = {"bon": 1, "abstention": 0, "faux": -c}
    return 100 * sum(pts[i] for i in issues) / len(issues) if issues else 0.0


def main():
    sys.stdout.reconfigure(encoding="utf-8")
    p = argparse.ArgumentParser()
    p.add_argument("--model", default=config.SQL_MODEL)
    p.add_argument("--groupes", nargs="+", choices=list(GROUP_NAMES), default=list(GROUP_NAMES))
    p.add_argument("--ids", nargs="+", help="Seulement ces questions (Q07 A02 N01...)")
    p.add_argument("--linking", choices=["auto", "on", "off"], default="auto")
    p.add_argument("--details", action="store_true", help="Affiche chaque question ratee")
    p.add_argument("--sans-catalogue", action="store_true",
                   help="text-to-SQL libre seul (ancien moteur), sans le catalogue")
    args = p.parse_args()
    linking = {"auto": None, "on": True, "off": False}[args.linking]
    plan = False if args.sans_catalogue else None
    from src import planificateur, reponse
    planificateur.references.ACTIVES = False          # mesure honnete : pas de reference
    cache_actif = config.PLAN_CACHE
    config.PLAN_CACHE = False                         # ni de plan deja lu

    cases = [c for c in load_cases() if c["groupe"] in args.groupes
             and (not args.ids or c["id"] in [i.upper() for i in args.ids])]
    print(f"Modele : {args.model} | {len(cases)} questions | catalogue : "
          f"{'non' if args.sans_catalogue else 'oui'} | garde par le sens : "
          f"{'oui' if config.GUARD_SEMANTIC else 'non'}\n")
    rows = []
    t_all = time.time()
    for c in cases:
        t = time.time()
        try:
            res = text2sql.solve(c["question"], model=args.model, with_answer=False,
                                 linking=linking, plan=plan)
        except Exception as e:                    # serveur coupe, timeout...
            res = {"status": "echec", "cols": [], "rows": [], "sql": "", "erreurs": [str(e)],
                   "attempts": 0}
        dt = time.time() - t
        issue, detail = grade(c, res)
        mark = {"bon": "✔", "abstention": "·", "faux": "✘"}[issue]
        badge = reponse.badge(res)[0]
        print(f"{mark} {badge} {c['id']:6} {res['status']:15} {dt:5.1f} s  {c['question'][:66]}")
        if args.details and issue != "bon":
            print(f"        {detail}\n        SQL : {res.get('sql') or res.get('sql_brut') or '-'}")
        rows.append({"id": c["id"], "groupe": c["groupe"], "question": c["question"],
                     "statut": res["status"], "badge": reponse.cle_badge(res),
                     "issue": issue, "detail": detail,
                     "sql": res.get("sql", ""), "essais": res.get("attempts", 0),
                     "secondes": round(dt, 1)})
    config.PLAN_CACHE = cache_actif

    # ----------------------------------------------------------------- resume
    print(f"\n{'Groupe':24} {'bon':>5} {'abst.':>6} {'faux':>5}")
    for g, name in GROUP_NAMES.items():
        sub = [r for r in rows if r["groupe"] == g]
        if sub:
            n = lambda k: sum(r["issue"] == k for r in sub)
            print(f"{name:24} {n('bon'):>3}/{len(sub):<2} {n('abstention'):>4}   {n('faux'):>4}")
    issues = [r["issue"] for r in rows]
    N = len(issues)
    print(f"\nReliability Score (TrustSQL) : RS(0) = {reliability(issues, 0):.1f}   "
          f"RS(10) = {reliability(issues, 10):.1f}   RS(N={N}) = {reliability(issues, N):.1f}")
    verifies = {"verifie", "deja_verifie", "votre_choix", "reference"}
    faux_verifies = [r["id"] for r in rows if r["issue"] == "faux" and r["badge"] in verifies]
    print(f"Faux silencieux (reponses fausses) : {issues.count('faux')}, dont "
          f"{len(faux_verifies)} sous le badge ✅ {faux_verifies or ''}  |   "
          f"temps total {time.time() - t_all:.0f} s")
    for cle in ("verifie", "non_verifie", "precision", "incertain"):
        sub = [r for r in rows if r["badge"] == cle]
        if sub:
            n = lambda k: sum(r["issue"] == k for r in sub)
            print(f"   badge {reponse.BADGES[cle][0]} {reponse.BADGES[cle][1]:20} : {len(sub):3} "
                  f"réponses ({n('bon')} bonnes, {n('faux')} fausses)")

    out_dir = BASE_DIR / "benchmark_results"
    out_dir.mkdir(exist_ok=True)
    out = out_dir / f"text2sql_{args.model.replace(':', '_')}_{datetime.now():%Y%m%d_%H%M%S}.csv"
    with open(out, "w", encoding="utf-8", newline="") as f:
        w = csv.DictWriter(f, fieldnames=list(rows[0]), delimiter=";")
        w.writeheader()
        w.writerows(rows)
    print(f"Detail par question : {out}")


if __name__ == "__main__":
    main()
