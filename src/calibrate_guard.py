"""
calibrate_guard.py - Regle SEUIL et MARGE de la garde par le sens (semantic_guard.py).

Jeu de test (JAMAIS recopie dans les phrases-types de semantic_guard.py) :
  - questions d'Ahmed (data/limyx/questions_limyx.json) :
      traitables (doivent PASSER)       : 21 questions + 7 ambigues + 16 reformulations
      non traitables (doivent BLOQUER)  : N01 a N10
  - reformulations ecrites ici, SANS les mots-cles de guard.py (c'est la ou le sens doit aider).

Pour chaque question, les similarites sont calculees UNE fois (bge-m3), puis toutes les
combinaisons SEUIL x MARGE sont essayees. On mesure :
  - faux positifs : questions traitables bloquees  -> objectif 0 (le pire : bloquer Q10)
  - detections    : questions non traitables bloquees -> le plus possible
pour la garde par le sens SEULE et pour la chaine complete (mots-cles PUIS sens).

Usage (depuis rag_bancaire, tunnel SSH ouvert) :
    python src/calibrate_guard.py
    python src/calibrate_guard.py --details        # questions mal classees au meilleur reglage
"""
import argparse
import json
import sys
import time
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent
if str(BASE_DIR) not in sys.path:
    sys.path.insert(0, str(BASE_DIR))

import config
from src import guard, semantic_guard

QUESTIONS = BASE_DIR / "data" / "limyx" / "questions_limyx.json"

# Reformulations propres a ce script : NON traitables, sans les mots-cles de guard.py
EXTRA_NON = [
    "Quand les prêts seront-ils remboursés ?",
    "Quels crédits se terminent l'an prochain ?",
    "Combien de temps reste-t-il avant la fin des contrats de prêt ?",
    "Quelle est la qualité de crédit des emprunteurs ?",
    "Classe les contreparties selon leur solvabilité",
    "Combien la banque risque-t-elle de perdre en moyenne sur ce portefeuille ?",
    "Quelle est la probabilité que TK_CP00012 fasse faillite ?",
    "Combien de capital la banque doit-elle immobiliser pour ces risques ?",
    "Que se passerait-il si les garanties perdaient la moitié de leur valeur ?",
    "Combien valent aujourd'hui les biens mis en garantie ?",
    "Quel est le prix actuel des actifs nantis ?",
    "Combien reste-t-il à rembourser sur le prêt TK_LN00001 en dollars ?",
    "Quelle rémunération les emprunteurs paient-ils sur leurs crédits ?",
    "Quand le prêt TK_LN00001 a-t-il été signé ?",
    "Quelles contreparties ont dépassé leur enveloppe autorisée ?",
    "Quelle est l'exposition de chaque direction commerciale de la banque ?",
]
# Reformulations TRAITABLES (pieges inverses : proches des notions absentes par la forme)
EXTRA_OK = [
    "Quelles contreparties dépassent 100 millions d'exposition nette ?",
    "Quel est le taux de couverture par sûretés du portefeuille ?",
    "Exposition nette par classe bâloise des contreparties",
    "Combien de contreparties sont en défaut ?",
    "Quelle est l'exposition des contreparties cotées en bourse ?",
    "Exposition nette par région de risque",
    "Combien de liens de groupe sont actifs ?",
    "Quelle part de l'exposition est portée par les garants ?",
    "Quelle est l'exposition sur le secteur de la construction ?",
    "Montre l'exposition des dérivés en livres sterling",
    "Quelles sûretés couvrent le prêt TK_LN00001 ?",
    "Quelle est la date du snapshot ?",
    "Combien d'expositions ont un pays de risque en Asie ?",
    "Quelle filiale du groupe TK_CP02415 est la plus exposée ?",
]


def load_cases():
    d = json.loads(QUESTIONS.read_text(encoding="utf-8"))
    ok = [q["question"] for q in d["questions"] + d["ambigues"]]
    ok += [l["question"] for a in d["ambigues"] for l in a["lectures"]]
    non = [q["question"] for q in d["non_traitables"]]
    return ([(q, False, "Ahmed") for q in ok] + [(q, True, "Ahmed") for q in non]
            + [(q, False, "reformulation") for q in EXTRA_OK]
            + [(q, True, "reformulation") for q in EXTRA_NON])


def main():
    sys.stdout.reconfigure(encoding="utf-8")
    p = argparse.ArgumentParser()
    p.add_argument("--details", action="store_true")
    args = p.parse_args()

    db = config.RISKOVER_DB_PATH
    sg = semantic_guard.get(db)
    cases = load_cases()
    t0 = time.time()
    try:
        scored = [(q, non, src, guard.check(q, db) is not None, sg.scores(q))
                  for q, non, src in cases]
    except Exception as e:
        raise SystemExit(f"Serveur d'embeddings injoignable ({config.OLLAMA_URL}) : {e}\n"
                         "Ouvre le tunnel SSH puis relance.")
    n_ok = sum(not c[1] for c in cases)
    n_non = len(cases) - n_ok
    print(f"{len(cases)} questions ({n_ok} traitables, {n_non} non traitables), "
          f"scores calcules en {time.time() - t0:.1f} s\n")

    def evaluate(seuil, marge):
        res = {"sens": [0, 0], "chaine": [0, 0]}          # [faux positifs, detections]
        for q, non, src, regex_hit, sc in scored:
            sens_hit = sg.decide(sc, seuil, marge) is not None
            for mode, hit in (("sens", sens_hit), ("chaine", regex_hit or sens_hit)):
                if hit and not non:
                    res[mode][0] += 1
                if hit and non:
                    res[mode][1] += 1
        return res

    regex_fp = sum(r and not non for _, non, _, r, _ in scored)
    regex_det = sum(r and non for _, non, _, r, _ in scored)
    print(f"Mots-cles seuls (guard.py) : faux positifs {regex_fp}, detections {regex_det}/{n_non}\n")
    print(f"{'SEUIL':>6} {'MARGE':>6} | {'SENS SEUL':^20} | {'MOTS-CLES + SENS':^20}")
    print(f"{'':>6} {'':>6} | {'faux pos.':>9} {'detect.':>9} | {'faux pos.':>9} {'detect.':>9}")
    best = None
    for seuil in [0.55, 0.60, 0.65, 0.70, 0.75, 0.80, 0.85]:
        for marge in [0.0, 0.02, 0.05, 0.08, 0.10, 0.15]:
            r = evaluate(seuil, marge)
            print(f"{seuil:>6.2f} {marge:>6.2f} | {r['sens'][0]:>9} {r['sens'][1]:>6}/{n_non:<2} | "
                  f"{r['chaine'][0]:>9} {r['chaine'][1]:>6}/{n_non:<2}")
            # meilleur reglage : 0 faux positif sur la chaine, puis max de detections,
            # puis le reglage le plus prudent (seuil et marge les plus hauts)
            key = (r["chaine"][0] == 0, r["chaine"][1], seuil, marge)
            if best is None or key > best[0]:
                best = (key, seuil, marge, r)
    _, seuil, marge, r = best
    print(f"\nReglage conseille : GUARD_SEUIL = {seuil}, GUARD_MARGE = {marge}  "
          f"-> chaine complete : {r['chaine'][0]} faux positif(s), "
          f"{r['chaine'][1]}/{n_non} detections (mots-cles seuls : {regex_det}/{n_non})")
    print("A reporter dans config.py (ou $env:GUARD_SEUIL / $env:GUARD_MARGE).")

    if args.details:
        print("\nQuestions mal classees avec ce reglage :")
        for q, non, src, regex_hit, sc in scored:
            hit = regex_hit or sg.decide(sc, seuil, marge) is not None
            if hit != non:
                non_cat = max((c for c in sc if c != semantic_guard.OK), key=lambda c: sc[c][0])
                print(f"  {'MANQUEE' if non else 'BLOQUEE A TORT'} [{src}] {q}\n"
                      f"      {non_cat} {sc[non_cat][0]:.3f} « {sc[non_cat][1]} » | "
                      f"OK {sc['OK'][0]:.3f} « {sc['OK'][1]} »")


if __name__ == "__main__":
    main()
