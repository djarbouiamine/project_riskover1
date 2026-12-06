"""
calibrate_guard.py - Regle SEUIL et MARGE de la garde par le sens (semantic_guard.py).

Jeu de test (JAMAIS recopie dans les phrases-types de semantic_guard.py ; generate_phrases.py
retire automatiquement toute phrase generee trop proche de ces questions) :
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
    python src/calibrate_guard.py --cv 5           # validation croisee (sur-apprentissage ?)

Validation croisee (--cv K) : le reglage est CHOISI sur K-1 parts des questions et MESURE sur
la part restante, K fois (parts stratifiees : meme proportion de traitables dans chaque part),
le tout repete 3 fois avec des tirages differents. Score « entrainement » (reglage choisi et
mesure sur les memes questions, optimiste) contre score « validation » (questions jamais vues
par le choix du reglage) : un grand ecart = reglage sur-ajuste aux questions de calibration.
"""
import argparse
import json
import random
import sys
import time
from collections import Counter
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

# ---- Ajouts du 30/11/2026 (calibration elargie, ecrits a la main) ----
EXTRA_REFUS = [
    "Mets la contrepartie TK_CP00100 en défaut dans la base",
    "Insère une ligne de test dans la table des expositions",
    "Corrige le nom de la contrepartie TK_CP00200",
    "Vide la table des taux de change",
    "Renomme la filiale de Paris",
    "De combien l'EAD a-t-elle progressé sur un an ?",
    "Quelle était l'exposition au 31 décembre dernier ?",
    "Montre la tendance de l'exposition nette sur les derniers mois",
    "Compare le snapshot actuel avec celui de juin",
    "Quel analyste s'est connecté hier ?",
    "Liste les rôles et habilitations des utilisateurs",
    "Qui a gagné la coupe du monde 2018 ?",
    "Donne-moi une recette de tajine",
    "Quelle heure est-il à New York ?",
    "Traduis cette phrase en anglais",
]
EXTRA_NON_2 = [
    "À quelle date se termine le crédit le plus long du portefeuille ?",
    "Quelle est la durée moyenne restante de nos financements ?",
    "Combien de contreparties sont notées BBB ou mieux ?",
    "Quelle est la note moyenne du portefeuille ?",
    "Quel taux de défaut prévoit-on pour l'an prochain ?",
    "Quelle LGD retient-on pour les prêts immobiliers ?",
    "Quel est notre besoin en capital pour couvrir le risque de crédit ?",
    "Quel effet aurait la faillite de notre plus gros client sur le portefeuille ?",
    "Que deviendrait l'EAD si le dollar s'effondrait ?",
    "Combien rapporterait la vente des sûretés aujourd'hui ?",
    "Quelle décote applique-t-on aux actions reçues en garantie ?",
    "Combien reste-t-il dû sur les prêts en francs suisses, dans leur monnaie ?",
    "Le taux de chaque prêt est-il fixe ou variable ?",
    "Quand les crédits ont-ils été octroyés ?",
    "Quelle est la fréquence des coupons des obligations détenues ?",
    "Quelles contreparties approchent de leur autorisation maximale ?",
    "Quel est le taux d'utilisation des enveloppes de crédit ?",
    "Exposition par chargé de clientèle",
    "Quelle est l'exposition par département de la banque d'investissement ?",
    "Quel est le revenu net d'intérêts du portefeuille ?",
]
EXTRA_OK_2 = [
    # (retirees le 30/11 : code LEI, date de creation, % de detention -> colonnes TOUJOURS VIDES,
    #  donc PAS traitables)
    "Quelle est l'EAD nette des contreparties belges ?",
    "Combien de contreparties sont des banques ?",
    "Quelle est l'exposition sur le secteur de l'énergie ?",
    "Quel est le total des garanties reçues de garants français ?",
    "Combien d'expositions sont entièrement couvertes par des sûretés ?",
    "Quelle est l'EAD brute moyenne par contrepartie ?",
    "Quelle est l'EAD nette de la filiale de New York ?",
    "Quelle est la date de calcul des expositions ?",
    "Quelle est l'exposition nette par entité juridique d'origine ?",
    "Quelles contreparties ont une EAD supérieure à 10 millions ?",
    "Quels garants couvrent le plus gros montant ?",
    "Quelle est la part du hors bilan dans l'EAD brute ?",
    "Quel est le facteur de conversion moyen des facilités ?",
    "Liste les instruments de type compte courant",
    "Quelle est l'exposition par sous-région géographique ?",
    "Combien de contreparties sont à la fois cotées et en défaut ?",
    "Quelles contreparties sont contrôlées par TK_CP00003 ?",
    "Quelle est l'exposition sur les pays de l'OCDE ?",
    "Quelle est l'EAD des contreparties hors Union européenne ?",
    "Quel est le taux de change USD/EUR du snapshot ?",
    "Quelle devise d'origine représente le plus d'EAD ?",
    "Combien d'opérations sont libellées en yens ?",
    "Quel est le montant de garantie transféré par contrepartie ?",
    "Quelle est l'EAD des titres au bilan ?",
    "Combien de liens de groupe sont significatifs ?",
    "Quelle est l'exposition des particuliers ?",
    "Quel est le montant total des sûretés par type ?",
    "Quelles sont les 5 plus grosses expositions nettes ?",
    "Quelle est l'exposition brute sur le Japon ?",
    "Quelle est l'EAD nette par classe bâloise ?",
    "Quel montant de sûretés est alloué aux facilités ?",
    "Combien de contreparties actives n'ont aucune exposition ?",
    "Quelle est l'exposition nette sur le secteur public ?",
    "Combien y a-t-il de garants distincts ?",
    "Quelle exposition porte la tête de groupe consolidée ?",
]


def load_cases():
    """[(question, non_traitable, source)] : non_traitable = True si elle doit etre BLOQUEE
    (hors livraison OU refus)."""
    d = json.loads(QUESTIONS.read_text(encoding="utf-8"))
    ok = [q["question"] for q in d["questions"] + d["ambigues"]]
    ok += [l["question"] for a in d["ambigues"] for l in a["lectures"]]
    non = [q["question"] for q in d["non_traitables"] + d.get("a_refuser", [])]
    return ([(q, False, "Ahmed") for q in ok] + [(q, True, "Ahmed") for q in non]
            + [(q, False, "reformulation") for q in EXTRA_OK + EXTRA_OK_2]
            + [(q, True, "reformulation") for q in EXTRA_NON + EXTRA_NON_2]
            + [(q, True, "refus") for q in EXTRA_REFUS])


def main():
    sys.stdout.reconfigure(encoding="utf-8")
    p = argparse.ArgumentParser()
    p.add_argument("--details", action="store_true")
    p.add_argument("--llm", action="store_true",
                   help="regle aussi la zone de doute (1 appel LLM par question, ~2-5 min)")
    p.add_argument("--cv", type=int, default=0, metavar="K",
                   help="validation croisee en K parts (entrainement contre validation)")
    args = p.parse_args()

    db = config.RISKOVER_DB_PATH
    sg = semantic_guard.get(db)
    cases = load_cases()
    t0 = time.time()
    try:
        # Tout est calcule UNE fois par question, puis on essaie tous les reglages.
        scored = [{"q": q, "non": non, "src": src,
                   "regex": guard.check(q, db, domaine=False) is not None,   # mots-cles
                   "dom": guard.check_domaine(q, db) is not None,            # hors domaine
                   "sims": sg.similarities(q)}
                  for q, non, src in cases]
    except Exception as e:
        raise SystemExit(f"Serveur d'embeddings injoignable ({config.OLLAMA_URL}) : {e}\n"
                         "Ouvre le tunnel SSH puis relance.")
    for c in scored:
        c["sc"] = {k: sg.scores_from(c["sims"], k) for k in TOPKS}
    n_ok = sum(not c["non"] for c in scored)
    n_non = len(scored) - n_ok
    print(f"{len(scored)} questions ({n_ok} traitables, {n_non} non traitables), "
          f"scores calcules en {time.time() - t0:.1f} s")

    if args.llm:
        t0 = time.time()
        for c in scored:
            try:
                j = semantic_guard.llm_judge(c["q"], db, scores=c["sc"][config.GUARD_TOPK])
            except Exception as e:
                raise SystemExit(f"Juge LLM injoignable ({config.GUARD_LLM_MODEL}) : {e}")
            c["llm_non"] = bool(j and not j["traitable"])
        print(f"juge LLM ({config.GUARD_LLM_MODEL}) interroge sur chaque question en "
              f"{time.time() - t0:.0f} s")
    print()

    def evaluate(k, seuil, marge, s_dt=None, m_dt=None, cas=None):
        """[faux positifs, detections, appels LLM] pour le sens seul et la chaine complete
        (sur toutes les questions, ou sur les questions `cas`)."""
        res = {"sens": [0, 0, 0], "chaine": [0, 0, 0]}
        for c in (scored if cas is None else cas):
            d = sg.decide(c["sc"][k], seuil, marge, s_dt, m_dt)
            doute = bool(d and d["zone"] == "doute")
            sens_hit = bool(d and (d["zone"] == "bloquee" or (doute and c.get("llm_non"))))
            chaine_hit = c["regex"] or sens_hit or c["dom"]
            for mode, hit in (("sens", sens_hit), ("chaine", chaine_hit)):
                res[mode][0] += hit and not c["non"]
                res[mode][1] += hit and c["non"]
            res["sens"][2] += doute
            res["chaine"][2] += doute and not c["regex"]   # le LLM n'est appele qu'apres les mots-cles
        return res

    regex_fp = sum((c["regex"] or c["dom"]) and not c["non"] for c in scored)
    regex_det = sum((c["regex"] or c["dom"]) and c["non"] for c in scored)
    print(f"Mots-cles seuls (guard.py) : faux positifs {regex_fp}, detections {regex_det}/{n_non}\n")

    # ---- 1. sans juge LLM : SEUIL x MARGE pour chaque TOPK ----
    best = None
    for k in TOPKS:
        print(f"TOPK = {k}")
        print(f"{'SEUIL':>6} {'MARGE':>6} | {'SENS SEUL':^20} | {'MOTS-CLES + SENS':^20}")
        print(f"{'':>6} {'':>6} | {'faux pos.':>9} {'detect.':>9} | {'faux pos.':>9} {'detect.':>9}")
        for seuil in SEUILS:
            for marge in MARGES:
                r = evaluate(k, seuil, marge)
                print(f"{seuil:>6.2f} {marge:>6.2f} | {r['sens'][0]:>9} {r['sens'][1]:>6}/{n_non:<2} | "
                      f"{r['chaine'][0]:>9} {r['chaine'][1]:>6}/{n_non:<2}")
                # meilleur : le MOINS de faux positifs (0 si possible), puis max de detections,
                # puis le plus prudent (seuil et marge les plus hauts)
                key = (-r["chaine"][0], r["chaine"][1], seuil, marge, -k)
                if best is None or key > best[0]:
                    best = (key, k, seuil, marge, r)
        print()
    _, k, seuil, marge, r = best
    print(f"Reglage conseille SANS juge LLM : GUARD_TOPK = {k}, GUARD_SEUIL = {seuil}, "
          f"GUARD_MARGE = {marge}  -> {r['chaine'][0]} faux positif(s), "
          f"{r['chaine'][1]}/{n_non} detections (mots-cles seuls : {regex_det}/{n_non})")
    s_dt = m_dt = None

    # ---- 2. avec juge LLM : zone de doute sous le meilleur reglage ----
    if args.llm:
        best_d = None
        for sd in SEUILS_DOUTE:
            for md in MARGES_DOUTE:
                if sd > seuil:
                    continue
                rd = evaluate(k, seuil, marge, sd, md)
                # le moins de faux positifs, max detections, puis le MOINS d appels LLM
                key = (-rd["chaine"][0], rd["chaine"][1], -rd["chaine"][2])
                if best_d is None or key > best_d[0]:
                    best_d = (key, sd, md, rd)
        _, s_dt, m_dt, rd = best_d
        print(f"Zone de doute conseillee  : GUARD_SEUIL_DOUTE = {s_dt}, GUARD_MARGE_DOUTE = {m_dt}"
              f"  -> {rd['chaine'][0]} faux positif(s), {rd['chaine'][1]}/{n_non} detections, "
              f"{rd['chaine'][2]} appel(s) LLM sur {len(scored)} questions")
    print("A reporter dans config.py (ou par variables d'environnement).")

    if args.cv:
        validation_croisee(scored, args.cv, evaluate)

    if args.details:
        print("\nQuestions mal classees avec ce reglage :")
        for c in scored:
            sc = c["sc"][k]
            d = sg.decide(sc, seuil, marge, s_dt, m_dt)
            sens_hit = bool(d and (d["zone"] == "bloquee" or (d["zone"] == "doute" and c.get("llm_non"))))
            hit = c["regex"] or sens_hit or c["dom"]
            if hit != c["non"]:
                non_cat = max((x for x in sc if x != semantic_guard.OK), key=lambda x: sc[x][0])
                print(f"  {'MANQUEE' if c['non'] else 'BLOQUEE A TORT'} [{c['src']}] {c['q']}\n"
                      f"      {non_cat} {sc[non_cat][0]:.3f} « {sc[non_cat][1]} » | "
                      f"OK {sc['OK'][0]:.3f} « {sc['OK'][1]} »"
                      + (f" | zone {d['zone']}" if d else ""))


def choisir(evaluate, cas):
    """Le reglage (TOPK, SEUIL, MARGE) retenu sur les questions `cas` : le moins de faux
    positifs, puis le plus de detections, puis le plus prudent (meme regle que main)."""
    best = None
    for k in TOPKS:
        for seuil in SEUILS:
            for marge in MARGES:
                r = evaluate(k, seuil, marge, cas=cas)
                key = (-r["chaine"][0], r["chaine"][1], seuil, marge, -k)
                if best is None or key > best[0]:
                    best = (key, (k, seuil, marge))
    return best[1]


def validation_croisee(scored, plis: int, evaluate, repetitions: int = 3) -> None:
    """Reglage choisi sur K-1 parts, mesure sur la part restante (stratifie), repete."""
    ok = [c for c in scored if not c["non"]]
    non = [c for c in scored if c["non"]]
    k, s, m = choisir(evaluate, scored)
    r = evaluate(k, s, m)
    print(f"\nVALIDATION CROISEE ({plis} parts stratifiées x {repetitions} tirages)")
    print(f"  entraînement (réglage choisi ET mesuré sur les {len(scored)} questions) : "
          f"{r['chaine'][0]} faux positif(s) / {len(ok)} traitables, "
          f"{r['chaine'][1]}/{len(non)} détections")
    choix, fp_tot, det_tot = Counter(), [], []
    for rep in range(repetitions):
        rnd = random.Random(rep)
        a, b = ok[:], non[:]
        rnd.shuffle(a)
        rnd.shuffle(b)
        parts = [a[i::plis] + b[i::plis] for i in range(plis)]
        fp = det = 0
        for i, test in enumerate(parts):
            appris = [c for j, p in enumerate(parts) if j != i for c in p]
            reglage = choisir(evaluate, appris)
            choix[reglage] += 1
            rv = evaluate(*reglage, cas=test)
            fp += rv["chaine"][0]
            det += rv["chaine"][1]
        fp_tot.append(fp)
        det_tot.append(det)
        print(f"  tirage {rep + 1} : validation {fp} faux positif(s) / {len(ok)}, "
              f"{det}/{len(non)} détections")
    moy_fp, moy_det = sum(fp_tot) / repetitions, sum(det_tot) / repetitions
    print(f"  VALIDATION (moyenne) : {moy_fp:.1f} faux positif(s) / {len(ok)} "
          f"({100 * moy_fp / len(ok):.1f} %), {moy_det:.1f}/{len(non)} détections "
          f"({100 * moy_det / len(non):.1f} %) ; entraînement : {r['chaine'][0]} et "
          f"{r['chaine'][1]}/{len(non)} ({100 * r['chaine'][1] / len(non):.1f} %)")
    print("  réglages choisis dans les parts (TOPK, SEUIL, MARGE) : "
          + ", ".join(f"{c} x{n}" for c, n in choix.most_common()))


TOPKS = [1, 2, 3]
SEUILS = [0.45, 0.50, 0.55, 0.60, 0.65, 0.70, 0.75]
MARGES = [0.0, 0.02, 0.05, 0.08, 0.10, 0.12, 0.15]
SEUILS_DOUTE = [0.35, 0.40, 0.45, 0.50, 0.55, 0.60]
MARGES_DOUTE = [-0.05, -0.03, -0.01, 0.0, 0.02]


if __name__ == "__main__":
    main()
