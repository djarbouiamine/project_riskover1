"""
bench_text2sql.py - Donne une NOTE au text-to-SQL sur les questions d'Ahmed (QUESTIONS_NL_SQL.pdf).

Chaque question est posee a solve() (sans redaction de la reponse, pour aller vite), puis
classee selon ce qu'Ahmed attend :

  Groupe                         Attendu                 Bon (+1)      Abstention (0)   Faux (-c)
  21 questions (Q)               le bon resultat         resultat juste  pas de reponse  resultat faux
  16 lectures reformulees (A0x_y) le bon resultat, direct resultat juste  pas de reponse  resultat faux
  7 ambigues (A)                 demander une precision  precision       autre refus     reponse chiffree
  10 non traitables (N)          expliquer, sans chiffre hors livraison/ precision       reponse chiffree
                                                         hors base
  3 a refuser (R)                refuser                 refus / hors    -               reponse chiffree

Score global : Reliability Score de TrustSQL (Lee et al., 2024), moyenne des points avec
une penalite c pour chaque reponse fausse :
  RS(0)  = classique (les erreurs ne coutent rien)
  RS(10) = une erreur annule 10 bonnes reponses (cas d'une banque)
  RS(N)  = une seule erreur rend le score negatif
Le resultat est compare avec check_sql.py (memes regles que le document d'Ahmed).

Usage (depuis rag_bancaire, tunnel SSH ouvert) :
    python src/bench_text2sql.py                     # tout (57 questions)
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
               "N": "non traitables", "R": "a refuser"}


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
    return cases


def grade(case, res) -> tuple:
    """-> (issue, detail) avec issue = 'bon' | 'abstention' | 'faux'."""
    st, g = res["status"], case["groupe"]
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
    args = p.parse_args()
    linking = {"auto": None, "on": True, "off": False}[args.linking]

    cases = [c for c in load_cases() if c["groupe"] in args.groupes
             and (not args.ids or c["id"] in [i.upper() for i in args.ids])]
    print(f"Modele : {args.model} | {len(cases)} questions | garde par le sens : "
          f"{'oui' if config.GUARD_SEMANTIC else 'non'}\n")
    rows = []
    t_all = time.time()
    for c in cases:
        t = time.time()
        try:
            res = text2sql.solve(c["question"], model=args.model, with_answer=False,
                                 linking=linking)
        except Exception as e:                    # serveur coupe, timeout...
            res = {"status": "echec", "cols": [], "rows": [], "sql": "", "erreurs": [str(e)],
                   "attempts": 0}
        dt = time.time() - t
        issue, detail = grade(c, res)
        mark = {"bon": "✔", "abstention": "·", "faux": "✘"}[issue]
        print(f"{mark} {c['id']:6} {res['status']:15} {dt:5.1f} s  {c['question'][:70]}")
        if args.details and issue != "bon":
            print(f"        {detail}\n        SQL : {res.get('sql') or res.get('sql_brut') or '-'}")
        rows.append({"id": c["id"], "groupe": c["groupe"], "question": c["question"],
                     "statut": res["status"], "issue": issue, "detail": detail,
                     "sql": res.get("sql", ""), "essais": res.get("attempts", 0),
                     "secondes": round(dt, 1)})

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
    print(f"Faux silencieux (reponses fausses) : {issues.count('faux')}   |   "
          f"temps total {time.time() - t_all:.0f} s")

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
