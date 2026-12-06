"""
Non-regression en UNE commande (etape 6) : a lancer apres chaque modification.

  python src/non_regression.py             sans modele, ~1 min
  python src/non_regression.py --modele    + modele reel (tunnel ouvert) : questions notees
                                           et jeu aveugle, ~15 min si le GPU est libre

Sans modele :
  1. catalogue       structure, reconciliation, 63 plans de reference, exemples du prompt,
                     controles de coherence, requetes de reference (verif_catalogue.py)
  2. planificateur   double lecture, corrections, cache, references (test_planificateur.py)
  3. interface       question, badge, choix, journal (test_interface.py)
  4. sql libre       hors catalogue : double redaction, « incertain » (test_sql_libre.py)
  5. oracle          bench_plan --oracle : toute la chaine avec les plans ecrits a la main
  6. gardes          les 7 questions ambigues et les 13 non traitables d'Ahmed sont
                     arretees AVANT le modele (ambiguity.py, guard.py)
Avec --modele :
  7. planificateur   bench_plan sur les 63 questions notees : AUCUNE reponse fausse admise
  8. jeu aveugle     data/limyx/jeu_aveugle.json (questions ecrites par Ahmed ou un
                     analyste, jamais vues pendant la mise au point) : toute la chaine
                     solve(), comme dans l'interface

Code de sortie 0 si tout est ✔.
"""
from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
import time
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent
if str(BASE_DIR) not in sys.path:
    sys.path.insert(0, str(BASE_DIR))

import config  # noqa: E402

JEU_AVEUGLE = BASE_DIR / "data" / "limyx" / "jeu_aveugle.json"
MODELE_JEU = {
    "consigne": (
        "Jeu aveugle : 10 à 15 questions écrites par quelqu'un qui n'a PAS vu les prompts "
        "(Ahmed, un analyste). Pour chaque question : la requête SQL SQLite de référence, ou "
        "\"attendu\": \"precision\" si la question est ambiguë (le système doit demander), "
        "ou \"attendu\": \"hors\" si la base ne peut pas répondre (aucun chiffre attendu). "
        "Ne pas montrer ces questions pendant la mise au point : sinon le jeu n'est plus "
        "aveugle."),
    "questions": [
        {"id": "B01", "question": "Quelle est l'exposition nette des prêts ?",
         "sql_reference": "SELECT SUM(EAD_AMT) FROM LM_EXPO_RESULT WHERE "
                          "INSTRUMENT_TYPE_CD = 'LOAN'"},
        {"id": "B02", "question": "Quelle est la notation moyenne des contreparties ?",
         "attendu": "hors"},
    ],
}


def ok(b: bool) -> str:
    return "✔" if b else "✘"


def lancer(script: str, *args: str, timeout: int = 3600) -> tuple:
    """(code de sortie, sortie texte) d'un script du projet."""
    p = subprocess.run([sys.executable, "-X", "utf8", str(BASE_DIR / "src" / script), *args],
                       cwd=BASE_DIR, capture_output=True, text=True, encoding="utf-8",
                       errors="replace", timeout=timeout)
    return p.returncode, (p.stdout or "") + (p.stderr or "")


def derniere(texte: str, motif: str) -> str:
    lignes = [l.strip() for l in texte.splitlines() if re.search(motif, l)]
    return lignes[-1] if lignes else ""


def score_bench(texte: str) -> tuple:
    """(nb faux, ligne RS) de la double lecture dans la sortie de bench_plan."""
    ligne = derniere(texte, r"1\+2 \(double lecture\)\s+RS")
    m = re.search(r"faux : (\d+)", ligne)
    return (int(m.group(1)) if m else -1), re.sub(r"\s+", " ", ligne)


def gardes() -> tuple:
    """Questions ambigues (A) et non traitables (H) d'Ahmed : arretees avant le modele."""
    from src import ambiguity, bench_plan, guard
    db = config.RISKOVER_DB_PATH
    items = bench_plan.charger(("A", "H"))
    ratees = []
    for it in items:
        g = guard.check(it["question"], db, domaine=False) or guard.check_domaine(it["question"], db)
        if it["groupe"] == "A":
            bon = g is None and ambiguity.detect_rules(it["question"], db) is not None
        else:
            bon = g is not None
        if not bon:
            ratees.append(it["id"])
    return len(items) - len(ratees), len(items), ratees


def jeu_aveugle() -> tuple:
    """Toute la chaine solve() sur le jeu aveugle. (bons, abstentions, faux, details)."""
    from src import reponse, text2sql
    from src.check_sql import compare
    d = json.loads(JEU_AVEUGLE.read_text(encoding="utf-8"))
    bons = abst = faux = 0
    details = []
    for q in d["questions"]:
        t0 = time.time()
        r = text2sql.solve(q["question"])
        attendu = q.get("attendu", "reponse")
        badge = reponse.badge(r)[0]
        if attendu == "precision":
            issue = "bon" if r["status"] == "precision" else (
                "faux" if r["status"] == "ok" else "abstention")
        elif attendu == "hors":
            issue = "faux" if r["status"] == "ok" else "bon"
        elif r["status"] != "ok":
            issue = "abstention"
        else:
            cols, rows = text2sql.run_select(q["sql_reference"])
            ref = {"colonnes": cols, "lignes": [list(x) for x in rows], "ordre": False}
            issue = "bon" if compare(ref, r["cols"], r["rows"])[0] else "faux"
        bons += issue == "bon"
        abst += issue == "abstention"
        faux += issue == "faux"
        details.append(f"   {dict(bon='✔', abstention='·', faux='✘')[issue]} {badge} "
                       f"{q['id']:5} {time.time() - t0:5.1f} s  {q['question'][:70]}")
    return bons, abst, faux, details


def main():
    sys.stdout.reconfigure(encoding="utf-8")
    ap = argparse.ArgumentParser(description="Non-régression en une commande")
    ap.add_argument("--modele", action="store_true", help="ajoute les tests avec le modèle réel")
    ap.add_argument("--creer-jeu-aveugle", action="store_true",
                    help=f"crée le modèle de fichier {JEU_AVEUGLE.relative_to(BASE_DIR)}")
    a = ap.parse_args()
    if a.creer_jeu_aveugle:
        if JEU_AVEUGLE.exists():
            print(f"{JEU_AVEUGLE} existe déjà : rien n'est écrasé.")
        else:
            JEU_AVEUGLE.parent.mkdir(parents=True, exist_ok=True)
            JEU_AVEUGLE.write_text(json.dumps(MODELE_JEU, ensure_ascii=False, indent=1),
                                   encoding="utf-8")
            print(f"Créé : {JEU_AVEUGLE} (à remplir par Ahmed ou un analyste).")
        return

    t0 = time.time()
    resultats = []

    def etape(nom: str, bon: bool, resume: str, detail: str = "") -> None:
        resultats.append(bon)
        print(f"{ok(bon)} {nom:16} {resume}")
        if detail and not bon:
            print(detail)

    code, out = lancer("verif_catalogue.py")
    etape("catalogue", code == 0, derniere(out, r"^Bilan") or "pas de bilan",
          "\n".join(l for l in out.splitlines() if "✘" in l))
    code, out = lancer("test_planificateur.py")
    etape("planificateur", code == 0, derniere(out, r"tests OK"),
          "\n".join(l for l in out.splitlines() if l.startswith("✘")))
    code, out = lancer("test_interface.py")
    etape("interface", code == 0, derniere(out, r"tests OK") or out[-300:],
          "\n".join(l for l in out.splitlines() if l.startswith("✘")))
    code, out = lancer("test_sql_libre.py")
    etape("sql libre", code == 0, derniere(out, r"tests OK") or out[-300:],
          "\n".join(l for l in out.splitlines() if l.startswith("✘")))
    code, out = lancer("bench_plan.py", "--oracle")
    nb_faux, ligne = score_bench(out)
    etape("oracle", code == 0 and nb_faux == 0 and "RS(0) = 100.0" in ligne, ligne)
    bons, total, ratees = gardes()
    etape("gardes", bons == total, f"{bons}/{total} questions arrêtées avant le modèle",
          f"   ratées : {', '.join(ratees)}")

    if a.modele:
        code, out = lancer("bench_plan.py", "--groupes", "Q", "L", "N", "M", timeout=4 * 3600)
        nb_faux, ligne = score_bench(out)
        etape("modèle", code == 0 and nb_faux == 0,
              ligne + f"  (détail : {derniere(out, r'détail :')})",
              "\n".join(l for l in out.splitlines() if "✘" in l[:12]))
        if JEU_AVEUGLE.exists():
            bons, abst, faux, details = jeu_aveugle()
            etape("jeu aveugle", faux == 0,
                  f"{bons} bons · {abst} abstentions · {faux} faux sur {bons + abst + faux}",
                  "\n".join(details))
            print("\n".join(details))
        else:
            print(f"· jeu aveugle      absent : python src/non_regression.py "
                  f"--creer-jeu-aveugle, puis le faire remplir par Ahmed")

    print(f"\n{'TOUT EST ✔' if all(resultats) else 'ÉCHEC'} · {sum(resultats)}/{len(resultats)} "
          f"étapes · {time.time() - t0:.0f} s")
    sys.exit(0 if all(resultats) else 1)


if __name__ == "__main__":
    main()
