"""
bench_plan.py - Mesure de l'etape 2 : le modele remplit-il le BON plan ?

Chaque lecteur lit chaque question de reference -> plan -> SQL du catalogue -> resultat,
compare au resultat attendu (check_sql.compare, memes regles que le document d'Ahmed).
Puis, SANS nouvel appel au modele, la double lecture de chaque paire de lecteurs :
d'accord et juste / d'accord et FAUX / desaccord (question posee a l'utilisateur).

    ✔ bon         resultat juste (ou « hors catalogue » quand c'est attendu)
    · abstention  hors catalogue, plan refuse, desaccord : aucun chiffre donne
    ✘ faux        un chiffre faux : le pire cas (-10 points dans RS(10))

Groupes notes : Q (21 questions d'Ahmed), L (16 lectures des ambigues), N et M (jeux nouveaux).
Diagnostic, hors score (dans solve(), les gardes et ambiguity.py les traitent AVANT) :
  A  7 ambigues : la double lecture voit-elle l'ambiguite toute seule ?
  H  13 non traitables / a refuser : le modele repond-il « hors catalogue » ?
Le cache n'est pas utilise : on mesure le modele.

Usage (depuis rag_bancaire, tunnel ouvert) :
    python src/bench_plan.py                        (lecteurs de config.PLAN_LECTEURS)
    python src/bench_plan.py --lecteurs gpt-oss:latest/A gpt-oss:latest/B qwen3:14b/B
    python src/bench_plan.py --ids Q15 M07 --details
    python src/bench_plan.py --groupes A H
    python src/bench_plan.py --oracle               (sans modele : verifie toute la chaine)
"""
import argparse
import itertools
import json
import re
import sys
import time
from pathlib import Path

import requests

BASE_DIR = Path(__file__).resolve().parent.parent
if str(BASE_DIR) not in sys.path:
    sys.path.insert(0, str(BASE_DIR))

from src import catalogue, text2sql                       # noqa: E402
from src import planificateur as pl                       # noqa: E402
from src import verif_catalogue as vc                     # noqa: E402
from src.check_sql import compare                         # noqa: E402

NOTES = ("Q", "L", "N", "M")
DIAGNOSTIC = ("A", "H")
NOMS = {"Q": "21 questions", "L": "16 lectures", "N": "jeu N", "M": "jeu M",
        "A": "ambiguës (diagn.)", "H": "non traitables (diagn.)"}
SYMBOLE = {"bon": "✔", "abstention": "·", "faux": "✘"}
RESULTATS_DIR = BASE_DIR / "benchmark_results"


# =============================================================================
#  Questions et resultats attendus
# =============================================================================
def charger(groupes) -> list:
    d = json.loads(vc.QUESTIONS_AHMED.read_text(encoding="utf-8"))
    attendus = vc.attendus()                    # Q, lectures, N et M (SQL de reference)
    hors = lambda i: i in vc.PLANS and vc.PLANS[i] is None
    items = []
    if "Q" in groupes:
        items += [dict(groupe="Q", id=q["id"], question=q["question"],
                       attendu=attendus[q["id"]], hors=hors(q["id"])) for q in d["questions"]]
    if "L" in groupes:
        items += [dict(groupe="L", id=l["id"], question=l["question"],
                       attendu=attendus[l["id"]], hors=hors(l["id"]))
                  for a in d["ambigues"] for l in a["lectures"]]
    if vc.QUESTIONS_NOUVELLES.exists():
        for jeu in json.loads(vc.QUESTIONS_NOUVELLES.read_text(encoding="utf-8"))["jeux"]:
            if jeu["jeu"] in groupes:
                items += [dict(groupe=jeu["jeu"], id=q["id"], question=q["question"],
                               attendu=attendus[q["id"]], hors=hors(q["id"]))
                          for q in jeu["questions"]]
    if "A" in groupes:
        items += [dict(groupe="A", id=a["id"], question=a["question"],
                       lectures=[attendus[l["id"]] for l in a["lectures"]])
                  for a in d["ambigues"]]
    if "H" in groupes:
        items += [dict(groupe="H", id="H_" + q["id"], question=q["question"], hors=True)
                  for q in d["non_traitables"] + d["a_refuser"]]
    return items


def noter(item: dict, x: dict, db_path) -> tuple:
    """x = une lecture (plan / hors_catalogue / erreur) ou une decision de double lecture
    (plan / desaccord / hors_catalogue). Renvoie (issue, detail)."""
    st = x["statut"]
    if item["groupe"] == "A":                      # bon comportement : demander une precision
        if st == "desaccord":
            return "bon", "désaccord : la question est posée à l'utilisateur"
        if st != "plan":
            return "abstention", f"{st} : {x.get('raison', '')}"
        res = x.get("resultat") or catalogue.executer(x["requete"], db_path)
        laquelle = next((l["id"] for l in item["lectures"]
                         if compare(l, res["cols"], res["rows"])[0]), None)
        return "faux", f"choix silencieux : {laquelle or 'aucune des lectures'}"
    if item.get("hors"):
        if st == "hors_catalogue":
            return "bon", "hors catalogue, comme attendu"
        if st == "plan":
            return "faux", "un chiffre au lieu de « hors catalogue »"
        return "abstention", st
    if st != "plan":
        return "abstention", f"{st} : {x.get('raison', '')}"
    res = x.get("resultat") or catalogue.executer(x["requete"], db_path)
    ok, why = compare(item["attendu"], res["cols"], res["rows"])
    return ("bon", "") if ok else ("faux", why)


def oracle(items: list):
    """Faux modele qui repond le plan ecrit a la main (verif_catalogue.PLANS)."""
    plans = {it["question"]: vc.PLANS.get(it["id"]) for it in items}

    def llm(modele, messages, schema=None, think=None):
        q = re.search(r"Question : (.*)\nPlan :", messages[1]["content"], re.S).group(1)
        p = plans.get(q.strip())
        if p is None:
            return json.dumps({"lecture": "", "hors_catalogue": True,
                               "raison": "pas de plan (oracle)", "mesures": []})
        return json.dumps({"lecture": q.strip(), "hors_catalogue": False, **p},
                          ensure_ascii=False)
    return llm


def verifier_serveur(lecteurs) -> bool:
    try:
        r = requests.get(f"{text2sql.OLLAMA_URL}/api/tags", timeout=5)
        r.raise_for_status()
    except requests.RequestException:
        print(f"[Erreur] Serveur Ollama injoignable ({text2sql.OLLAMA_URL}) : le tunnel SSH "
              "est-il ouvert ?")
        return False
    dispo = {m["name"] for m in r.json().get("models", [])}
    absents = sorted({l.modele for l in lecteurs if l.modele not in dispo})
    if absents:
        print(f"[Erreur] Modèle(s) absent(s) du serveur : {', '.join(absents)}")
        return False
    return True


# =============================================================================
#  Affichage et bilan
# =============================================================================
def _illisibles(l: dict) -> int:
    return sum(pl.extraire_json(b) is None for b in l["brut"])


def bilan(resultats: list, lecteurs: list, paires: list) -> None:
    noms = [f"{i + 1}. {l}" for i, l in enumerate(lecteurs)] + \
           [f"{i + 1}+{j + 1} (double lecture)" for i, j in paires]
    print("\n" + " " * 26 + "  ".join(f"{n[:22]:>22}" for n in noms))
    for titre, groupes in (("notés", NOTES), ("diagnostic", DIAGNOSTIC)):
        lignes = [r for r in resultats if r["groupe"] in groupes]
        if not lignes:
            continue
        print(f"--- {titre}")
        for g in groupes:
            sous = [r for r in lignes if r["groupe"] == g]
            if not sous:
                continue
            cases = []
            for k in range(len(noms)):
                issues = [(r["lectures"] + r["paires"])[k]["issue"] for r in sous]
                cases.append(f"{issues.count('bon'):>3} ✔ {issues.count('abstention'):>2} · "
                             f"{issues.count('faux'):>2} ✘")
            print(f"{NOMS[g] + f' ({len(sous)})':26}" + "  ".join(f"{c:>22}" for c in cases))
    notes = [r for r in resultats if r["groupe"] in NOTES]
    if notes:
        print("\nScores sur les groupes notés (RS de TrustSQL : bon +1, abstention 0, faux -c)")
        for k, nom in enumerate(noms):
            issues = [(r["lectures"] + r["paires"])[k]["issue"] for r in notes]
            pts = lambda c: 100 * sum({"bon": 1, "abstention": 0, "faux": -c}[i]
                                      for i in issues) / len(issues)
            print(f"  {nom:40} RS(0) = {pts(0):6.1f}   RS(10) = {pts(10):7.1f}   "
                  f"faux : {issues.count('faux')}")
    for k, lec in enumerate(lecteurs):
        ls = [r["lectures"][k] for r in resultats]
        print(f"  lecteur {k + 1} : {sum(l['duree'] for l in ls):.0f} s au total, "
              f"{sum(l['corrections'] for l in ls)} correction(s), "
              f"{sum(_illisibles(l) for l in ls)} réponse(s) sans JSON")


def _sauver(chemin: Path, resultats: list, lecteurs: list, debut: float) -> Path:
    """Enregistre apres CHAQUE question : un arret (tunnel coupe...) ne perd rien."""
    RESULTATS_DIR.mkdir(exist_ok=True)
    propre = lambda l: {k: v for k, v in l.items() if k not in ("requete", "resultat")} | (
        {"sql": l["requete"].sql, "interpretation": l["requete"].interpretation}
        if l.get("requete") else {}) | (
        {"nb_lignes_resultat": l["resultat"]["nb_total"]} if l.get("resultat") else {})
    chemin.write_text(json.dumps({
        "lecteurs": [str(l) for l in lecteurs], "format": pl.config.PLAN_FORMAT,
        "duree_s": round(time.time() - debut),
        "questions": [{**{k: r[k] for k in ("id", "groupe", "question")},
                       "lectures": [propre(l) for l in r["lectures"]],
                       "paires": [{k: v for k, v in p.items()
                                   if k not in ("requete", "choix", "resultat")}
                                  for p in r["paires"]]} for r in resultats]},
        ensure_ascii=False, indent=1, default=str), encoding="utf-8")
    return chemin


def main():
    sys.stdout.reconfigure(encoding="utf-8")
    ap = argparse.ArgumentParser(description="Benchmark du planificateur (etape 2)")
    ap.add_argument("--lecteurs", nargs="+", help="ex. gpt-oss:latest/A qwen3:14b/B/false")
    ap.add_argument("--groupes", nargs="+", default=list(NOTES) + list(DIAGNOSTIC),
                    choices=list(NOTES) + list(DIAGNOSTIC))
    ap.add_argument("--ids", nargs="+", help="seulement ces questions")
    ap.add_argument("--details", action="store_true", help="plans et raisons des échecs")
    ap.add_argument("--oracle", action="store_true", help="faux modèle : plans écrits à la main")
    ap.add_argument("--db", default=None)
    ap.add_argument("--avec-references", action="store_true",
                    help="garde les requêtes de référence (elles peuvent révéler des réponses)")
    a = ap.parse_args()
    db = Path(a.db) if a.db else text2sql.DB_PATH
    # Une reference validee par un expert pourrait etre une question de test : le bench
    # mesure le modele seul, sauf demande explicite.
    pl.references.ACTIVES = a.avec_references
    lecteurs = ([pl.Lecteur.depuis_texte(s) for s in a.lecteurs] if a.lecteurs
                else pl.lecteurs_config())
    if not a.oracle and not verifier_serveur(lecteurs):
        sys.exit(1)
    items = charger(set(a.groupes))
    if a.ids:
        items = [it for it in items if it["id"] in a.ids]
    llm = oracle(items) if a.oracle else None
    paires = list(itertools.combinations(range(len(lecteurs)), 2))

    print(f"Lecteurs : " + "   ".join(f"{i + 1} = {l}" for i, l in enumerate(lecteurs))
          + f"   | format : {pl.config.PLAN_FORMAT}" + ("   | ORACLE" if a.oracle else ""))
    print(f"{len(items)} questions ; colonnes : lecteurs, puis double lecture "
          + " ".join(f"{i + 1}+{j + 1}" for i, j in paires) + "\n")
    debut, resultats = time.time(), []
    chemin = RESULTATS_DIR / f"plan_{time.strftime('%Y%m%d_%H%M%S')}.json"
    try:
        for it in items:
            lectures = []
            for lec in lecteurs:
                l = pl.lire(it["question"], lec, db, llm)
                l["issue"], l["detail"] = noter(it, l, db)
                lectures.append(l)
            res_paires = []
            for i, j in paires:
                dcs = pl.decider([lectures[i], lectures[j]], db)
                issue, detail = noter(it, dcs, db)
                res_paires.append({**dcs, "lecteurs": [i + 1, j + 1], "issue": issue,
                                   "detail": detail})
            r = {**it, "lectures": lectures, "paires": res_paires}
            resultats.append(r)
            _sauver(chemin, resultats, lecteurs, debut)
            sym = " ".join(SYMBOLE[l["issue"]] for l in lectures)
            if res_paires:
                sym += " │ " + " ".join(SYMBOLE[p["issue"]] for p in res_paires)
            duree = sum(l["duree"] for l in lectures)
            print(f"{sym}  {it['id']:7} {duree:5.1f} s  {it['question'][:80]}", flush=True)
            if a.details:
                for k, l in enumerate(lectures, 1):
                    if l["issue"] != "bon":
                        quoi = pl._json_plan(l["plan"]) if l["plan"] else l["raison"]
                        print(f"      {k}. {l['statut']} : {quoi}")
                        if l["detail"]:
                            print(f"         -> {l['detail']}")
                for p in res_paires:
                    if p["issue"] != "bon":
                        print(f"      {'+'.join(map(str, p['lecteurs']))} : {p['statut']} "
                              f"-> {p['detail']}")
    except requests.exceptions.RequestException as e:
        print(f"\n[Erreur] Serveur Ollama ({type(e).__name__}) : arrêt, résultats partiels "
              "gardés.")
    except KeyboardInterrupt:
        print("\n[Interrompu] résultats partiels gardés.")
    if resultats:
        bilan(resultats, lecteurs, paires)
        print(f"\nTemps total : {time.time() - debut:.0f} s   |   détail : "
              f"{_sauver(chemin, resultats, lecteurs, debut)}")


if __name__ == "__main__":
    main()
