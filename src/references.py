"""
Requetes de reference (etape 5) : des questions dont la reponse a ete VALIDEE par un expert.

Idee reprise des « verified queries » (Snowflake Cortex Analyst) : une question validee
devient une connaissance du systeme.

  1. meme question (casse, accents, ponctuation ignores) -> le plan valide est reutilise tel
     quel, sans appel au modele (badge « ✅ Verifie (requete de reference) »)
  2. question PROCHE -> les references les plus proches sont montrees au modele comme
     exemples (en plus des exemples fixes du prompt) : il s'en inspire pour ses lectures

Ajouter une reference : bouton « 📌 Valider comme référence » de l'interface (apres avoir
verifie le chiffre), ou en ligne de commande depuis le journal (avis 👍) :
  python src/references.py                    liste
  python src/references.py --depuis-journal   propose les reponses notees 👍 dans le journal
  python src/references.py --retirer 3        retire la reference n° 3

Fichier : src/requetes_reference.json (versionne : il fait partie du savoir du projet).
Pendant les benchmarks, les references sont desactivees (questions de test non revelees).
"""
from __future__ import annotations

import argparse
import difflib
import json
import sys
import threading
import time
from pathlib import Path
from typing import List, Optional

BASE_DIR = Path(__file__).resolve().parent.parent
if str(BASE_DIR) not in sys.path:
    sys.path.insert(0, str(BASE_DIR))

import config  # noqa: E402

try:
    from src import catalogue, text2sql
except ImportError:  # lancement direct depuis src/
    import catalogue
    import text2sql

FICHIER = BASE_DIR / "src" / "requetes_reference.json"
SIMILARITE_EXEMPLE = 0.55      # au-dessous, une reference n'aide pas le modele
NB_EXEMPLES = 3
ACTIVES = config.PLAN_REFERENCES     # False pendant les benchmarks
_verrou = threading.Lock()


def cle(question: str) -> str:
    """Meme normalisation que le cache des plans."""
    try:
        from src.planificateur import CachePlans
    except ImportError:
        from planificateur import CachePlans
    return CachePlans.cle(question)


def charger(fichier: Optional[Path] = None) -> List[dict]:
    f = Path(fichier or FICHIER)
    if not f.exists():
        return []
    try:
        return json.loads(f.read_text(encoding="utf-8")).get("references", [])
    except (json.JSONDecodeError, OSError):
        return []


def _sauver(refs: List[dict], fichier: Optional[Path] = None) -> None:
    f = Path(fichier or FICHIER)
    tmp = f.with_suffix(".tmp")
    tmp.write_text(json.dumps({"version": 1, "references": refs}, ensure_ascii=False,
                              indent=1), encoding="utf-8")
    tmp.replace(f)


def ajouter(question: str, plan: dict, auteur: str = "", note: str = "",
            db_path=None, fichier: Optional[Path] = None) -> dict:
    """Valide puis enregistre (remplace une reference de meme question). Leve
    catalogue.PlanInvalide si le plan ne compile pas."""
    req = catalogue.compiler(plan, db_path)
    entree = {"question": question.strip(), "plan": catalogue.plan_propre(req.plan),
              "interpretation": req.interpretation, "auteur": auteur, "note": note,
              "date": time.strftime("%Y-%m-%d")}
    with _verrou:
        refs = [r for r in charger(fichier) if cle(r["question"]) != cle(question)]
        refs.append(entree)
        _sauver(refs, fichier)
    return entree


def retirer(numero: int, fichier: Optional[Path] = None) -> Optional[dict]:
    with _verrou:
        refs = charger(fichier)
        if not 1 <= numero <= len(refs):
            return None
        r = refs.pop(numero - 1)
        _sauver(refs, fichier)
        return r


def exacte(question: str, fichier: Optional[Path] = None) -> Optional[dict]:
    if not ACTIVES:
        return None
    k = cle(question)
    return next((r for r in charger(fichier) if cle(r["question"]) == k), None)


def proches(question: str, n: int = NB_EXEMPLES, fichier: Optional[Path] = None) -> List[dict]:
    """Les references les plus proches (pour les montrer au modele comme exemples)."""
    if not ACTIVES:
        return []
    q = text2sql.norm(question)
    notes = [(difflib.SequenceMatcher(None, q, text2sql.norm(r["question"])).ratio(), r)
             for r in charger(fichier)]
    notes = [x for x in notes if x[0] >= SIMILARITE_EXEMPLE]
    notes.sort(key=lambda x: -x[0])
    return [r for _, r in notes[:n]]


def main():
    sys.stdout.reconfigure(encoding="utf-8")
    ap = argparse.ArgumentParser(description="Requêtes de référence (validées par un expert)")
    ap.add_argument("--depuis-journal", action="store_true",
                    help="propose les réponses notées 👍 dans le journal")
    ap.add_argument("--retirer", type=int, help="numéro de la référence à retirer")
    a = ap.parse_args()
    if a.retirer:
        r = retirer(a.retirer)
        print(f"Retirée : {r['question']}" if r else "Numéro inconnu.")
        return
    if a.depuis_journal:
        try:
            from src import journal
        except ImportError:
            import journal
        reponses, avis = journal.charger()
        deja = {cle(r["question"]) for r in charger()}
        candidats = [r for r in reponses if avis.get(r["id"], {}).get("avis") == "bon"
                     and r.get("plan") and cle(r["question"]) not in deja]
        if not candidats:
            print("Aucune réponse notée 👍 à ajouter.")
        for r in candidats:
            print(f"\n{r['question']}\n   -> {r.get('interpretation')}")
            if input("Valider comme référence ? (o/N) ").strip().lower() == "o":
                ajouter(r["question"], r["plan"], auteur="journal")
                print("   ajoutée")
        return
    refs = charger()
    print(f"{len(refs)} requête(s) de référence ({FICHIER.name})"
          + ("" if ACTIVES else " — DÉSACTIVÉES (PLAN_REFERENCES=0)"))
    for i, r in enumerate(refs, 1):
        print(f"{i:3}. {r['question']}\n     -> {r.get('interpretation')}"
              f"  ({r.get('auteur') or '?'}, {r.get('date')})")


if __name__ == "__main__":
    main()
