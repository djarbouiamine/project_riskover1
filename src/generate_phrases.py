"""
generate_phrases.py - Genere des phrases-types pour semantic_guard.py avec un LLM (qwen3).

Pour chaque categorie (notions hors livraison, refus, camp OK) :
  1. le LLM propose ~25 formulations variees (style, vocabulaire, longueur) ;
  2. FILTRE FUITE : on retire toute phrase trop proche (cosinus >= --fuite) d'une question de
     test (calibrate_guard.py + fichiers --exclude) : sinon les tests ne mesureraient plus rien ;
  3. FILTRE COHERENCE : une phrase du camp OK bloquee par les mots-cles de guard.py est retiree ;
  4. DIVERSITE : on garde les --garde phrases les plus differentes entre elles et des phrases
     deja ecrites a la main (selection gloutonne du point le plus eloigne) ;
  5. ecriture de src/phrases_limyx.json, A RELIRE A LA MAIN avant de recalibrer.

Par defaut, seul le camp OK est genere : les phrases NON generees faisaient BAISSER les
detections (mesure dans main()). Autres categories : --categories NOTATION MATURITE ...

Usage (tunnel SSH ouvert) :
    python src/generate_phrases.py --exclude jeu1.txt jeu2.txt
    python src/calibrate_guard.py --llm --details
"""
import argparse
import json
import re
import sys
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent
if str(BASE_DIR) not in sys.path:
    sys.path.insert(0, str(BASE_DIR))

import config
from src import guard, semantic_guard
from src.calibrate_guard import load_cases

OUT = Path(__file__).resolve().parent / "phrases_limyx.json"

CONTENU = ("expositions par instrument (EAD brute et nette, bilan, hors bilan, facteur de "
           "conversion CCF), contreparties (pays de résidence et de risque, secteur NACE, type, "
           "défaut, cotée, groupe et filiales, liens de contrôle, date de chargement), sûretés et "
           "garanties allouées, garants, entités juridiques du groupe bancaire, pays, régions, "
           "devises d'origine, taux de change du jour ; tous les montants en euros")

# Ce que l'ANALYSTE demande (vu du metier), et non la raison technique de l'absence :
# avec la raison technique, le LLM ecrivait des questions SUR la base (« pourquoi la table
# X n'est pas livree ? ») au lieu de questions d'analyste.
NOTIONS = {
    "NOTATION": "la note de crédit ou notation (interne, agences Moody's / S&P / Fitch, grades, "
                "solvabilité) des contreparties",
    "MATURITE": "les dates d'échéance, la durée restante, les crédits qui arrivent à terme ou "
                "se terminent à une date",
    "BUSINESS_UNIT": "la répartition par service, direction, métier, agence ou équipe interne "
                     "de la banque",
    "PERTE_ATTENDUE": "la perte attendue, la probabilité de défaut (PD), la perte en cas de "
                      "défaut (LGD), le coût du risque, les provisions",
    "RWA": "les actifs pondérés (RWA), les fonds propres réglementaires, les ratios de "
           "solvabilité ou de capital Bâle",
    "STRESS": "des simulations, scénarios de crise, chocs de marché, questions « et si… »",
    "VALEUR_MARCHE": "la valeur de marché ou de revente des biens donnés en garantie, les décotes",
    "ENCOURS_DEVISE": "le montant restant dû d'un prêt exprimé dans sa devise d'origine, avant "
                      "conversion en euros",
    "CARACTERISTIQUES_INSTRUMENT": "les conditions des contrats de prêt : taux d'intérêt, marge, "
                                   "commissions, date d'octroi, durée initiale",
    "LIMITES": "les limites de crédit autorisées, leur consommation, les dépassements "
               "d'autorisation",
    "ECRITURE": "modifier, ajouter, supprimer ou corriger des données bancaires (contreparties, "
                "expositions, garanties, taux)",
    "MULTI_SNAPSHOT": "comparer les expositions avec une date passée : évolution, hausse, baisse, "
                      "valeur d'un mois ou d'une année précédente",
    "APPLICATION": "les utilisateurs, mots de passe, droits d'accès ou connexions de l'application",
    "HORS_DOMAINE": "des sujets sans aucun rapport avec la banque (culture générale, loisirs, "
                    "météo, sport, cuisine)",
}

PROMPT_NON = """Un analyste risque pose des questions à un assistant sur le portefeuille de crédit de sa banque (clients, prêts, garanties, expositions).

Écris {n} questions DIFFÉRENTES de cet analyste qui demandent : {desc}.
Ce sont des questions CONCRÈTES sur les clients, les prêts ou le portefeuille, jamais des questions sur la base de données, les tables ou la configuration.
Varie au maximum : vocabulaire (synonymes, jargon, mots simples), forme (question, ordre à l'impératif, groupe nominal court), longueur. Mets 3 questions en anglais. N'utilise aucun code d'identifiant.
Une question par ligne, sans numéro ni puce, sans autre texte."""

PROMPT_OK = """Une base bancaire contient UNIQUEMENT : {contenu}.

Écris {n} questions DIFFÉRENTES qu'un analyste peut poser et auxquelles cette base RÉPOND avec ces seules données.
INTERDIT (absent de la base) : notations, échéances, limites, probabilité de défaut, provisions, fonds propres, scénarios, valeur de marché, taux d'intérêt, chiffre d'affaires, effectifs, capital social, code LEI, date de création, pourcentage de détention, classement de risque des pays, historique ou comparaison dans le temps.
Inclus des questions « pièges » qui RESSEMBLENT à une notion interdite mais restent traitables : seuil de montant d'EAD (pas une limite autorisée), contreparties en défaut (pas une probabilité de défaut), devise d'origine des opérations (pas un encours en devise), date de calcul de l'exposition (pas une échéance), montant de sûreté alloué (pas une valeur de marché), facteur de conversion CCF (pas un taux d'intérêt), entités juridiques du groupe (pas des services internes), classe bâloise de contrepartie (pas une notation).
Varie la forme : commence les questions de façons différentes (Quelle, Combien, Liste, Montre, Donne, Répartis, groupe nominal...). Mets 3 questions en anglais. N'utilise aucun code d'identifiant.
Une question par ligne, sans numéro ni puce, sans autre texte."""


def ask(prompt: str) -> str:
    return semantic_guard._ask_ollama(config.GUARD_LLM_MODEL, prompt)


def parse_lines(raw: str) -> list:
    raw = re.sub(r"<think>.*?</think>", "", raw, flags=re.S)
    out = []
    for line in raw.splitlines():
        line = re.sub(r"^\s*(\d+[.)]|[-*•])\s*", "", line).strip().strip('"«» ').strip()
        if 8 <= len(line) <= 160 and line not in out:
            out.append(line)
    return out


def descriptions(db) -> dict:
    """Categories a generer : celles de semantic_guard (hors camp OK), decrites cote metier."""
    return {c: NOTIONS[c] for c in semantic_guard.LIMYX_PHRASES if c != semantic_guard.OK}


def coherent_non(cat, vecs, base_by_cat):
    """Indices des phrases dont la categorie la plus proche (parmi les phrases ecrites a la
    main, camp OK exclu) est bien la leur : elimine les phrases hors sujet."""
    keep = []
    for i, v in enumerate(vecs):
        best = max((c for c in base_by_cat if c != semantic_guard.OK),
                   key=lambda c: max(semantic_guard._cos(v, b) for b in base_by_cat[c]))
        if best == cat:
            keep.append(i)
    return keep


def diverse(cands, cand_vecs, base_vecs, k):
    """Choisit k candidats : a chaque tour, celui dont la plus grande similarite avec ce qui
    est deja choisi (phrases a la main comprises) est la plus FAIBLE."""
    chosen, chosen_vecs = [], list(base_vecs)
    left = list(range(len(cands)))
    while left and len(chosen) < k:
        def closeness(i):
            return max((semantic_guard._cos(cand_vecs[i], v) for v in chosen_vecs), default=0.0)
        best = min(left, key=closeness)
        chosen.append(cands[best])
        chosen_vecs.append(cand_vecs[best])
        left.remove(best)
    return chosen


def main():
    sys.stdout.reconfigure(encoding="utf-8")
    p = argparse.ArgumentParser()
    p.add_argument("--exclude", nargs="*", default=[], help="fichiers texte : 1 question de test par ligne")
    p.add_argument("--fuite", type=float, default=0.88, help="cosinus max avec une question de test")
    p.add_argument("--garde", type=int, default=8, help="phrases gardees par categorie NON")
    p.add_argument("--garde-ok", type=int, default=30, help="phrases gardees pour le camp OK")
    # Mesure du 30/11/2026 (160 cas, sans juge LLM, 0 faux positif) : phrases a la main 54/64 ;
    # + phrases OK generees 57/64 ; + phrases NON generees 49/64 (elles sont trop concretes et
    # ressemblent aussi a des questions traitables). Par defaut : camp OK seulement.
    p.add_argument("--categories", nargs="*", default=[semantic_guard.OK],
                   help="categories a generer (defaut : OK)")
    args = p.parse_args()

    db = config.RISKOVER_DB_PATH
    sg = semantic_guard.SemanticGuard(semantic_guard.LIMYX_PHRASES)   # phrases a la main seules
    emb = lambda texts: [semantic_guard._unit(v) for v in sg.embedder.embed(texts)]

    tests = [q for q, _, _ in load_cases()]
    for f in args.exclude:
        tests += [l.strip() for l in Path(f).read_text(encoding="utf-8").splitlines() if l.strip()]
    test_vecs = [semantic_guard._unit(v) for v in sg.embedder.embed(
        [semantic_guard.clean(t) for t in tests], save=False)]
    print(f"{len(tests)} questions de test protegees (fuite si cosinus >= {args.fuite})\n")

    jobs = {c: PROMPT_NON.format(desc=d, n=25) for c, d in descriptions(db).items()}
    jobs[semantic_guard.OK] = PROMPT_OK.format(contenu=CONTENU, n=60)
    jobs = {c: pr for c, pr in jobs.items() if c in args.categories}

    base_by_cat = {c: emb(ps) for c, ps in semantic_guard.LIMYX_PHRASES.items()}
    result = {}
    for cat, prompt in jobs.items():
        cands = parse_lines(ask(prompt))
        n0 = len(cands)
        vecs = emb(cands)
        if cat == semantic_guard.OK:                       # coherence avec les mots-cles
            keep = [i for i, c in enumerate(cands) if guard.check(c, db) is None]
        else:                                              # coherence avec la categorie
            keep = coherent_non(cat, vecs, base_by_cat)
        cands, vecs = [cands[i] for i in keep], [vecs[i] for i in keep]
        n1 = len(cands)
        keep = [i for i, v in enumerate(vecs)
                if max(semantic_guard._cos(v, t) for t in test_vecs) < args.fuite]
        cands, vecs = [cands[i] for i in keep], [vecs[i] for i in keep]
        base = emb(semantic_guard.LIMYX_PHRASES.get(cat, []))
        k = args.garde_ok if cat == semantic_guard.OK else args.garde
        result[cat] = diverse(cands, vecs, base, k)
        print(f"{cat:28} proposees {n0:>3} | coherentes {n1:>3} | sans fuite {len(cands):>3} "
              f"| gardees {len(result[cat])}")

    OUT.write_text(json.dumps(result, ensure_ascii=False, indent=1), encoding="utf-8")
    print(f"\nEcrit : {OUT}\nA RELIRE A LA MAIN (supprimer toute phrase mal classee), puis :"
          "\n    python src/calibrate_guard.py --llm --details")


if __name__ == "__main__":
    main()
