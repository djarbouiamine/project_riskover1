"""
Journal des questions (etape 5 : amelioration continue).

Chaque question posee (interface ou terminal) est notee avec sa reponse, son badge, les
lectures du modele et l'avis de l'analyste (👍 / 👎). Le bilan montre ou travailler :

  - questions HORS CATALOGUE frequentes   -> une mesure ou un axe a ajouter au catalogue
  - DESACCORDS des lecteurs + choix faits  -> une regle ou un exemple a ajouter au prompt
  - avis 👎                                -> a corriger, puis a ajouter aux requetes de
                                             reference (references.py) une fois juste
  - CONTROLES rates                        -> un defaut du catalogue a corriger

Utilisation :
  python src/journal.py              bilan
  python src/journal.py --tout       toutes les reponses, une par ligne

Fichier : logs/journal_questions.jsonl (une ligne JSON par evenement). logs/ n'est pas
versionne : les questions des analystes restent sur le poste.
"""
from __future__ import annotations

import argparse
import json
import sys
import threading
import time
from collections import Counter
from pathlib import Path
from typing import Dict, List, Optional, Tuple

BASE_DIR = Path(__file__).resolve().parent.parent
if str(BASE_DIR) not in sys.path:
    sys.path.insert(0, str(BASE_DIR))

import config  # noqa: E402

try:
    from src import reponse
except ImportError:  # lancement direct depuis src/
    import reponse

FICHIER = Path(config.LOGS_DIR) / "journal_questions.jsonl"
_verrou = threading.Lock()


def _ajouter(evenement: dict, fichier: Optional[Path] = None) -> None:
    f = Path(fichier or FICHIER)
    f.parent.mkdir(parents=True, exist_ok=True)
    with _verrou, f.open("a", encoding="utf-8") as out:
        out.write(json.dumps(evenement, ensure_ascii=False, default=str) + "\n")


def ecrire(id_: str, res: dict, duree: float, origine: Optional[str] = None,
           fichier: Optional[Path] = None) -> None:
    """Une reponse (quel que soit son statut)."""
    _ajouter({
        "type": "reponse", "id": id_, "date": time.strftime("%Y-%m-%d %H:%M:%S"),
        "question": res.get("question"), "origine": origine, "status": res.get("status"),
        "badge": reponse.cle_badge(res), "source": res.get("source"),
        "decision": res.get("decision"), "regle": res.get("regle"),
        "plan": res.get("plan"), "interpretation": res.get("interpretation"),
        "sql": res.get("sql"), "nb_lignes": res.get("nb_total", len(res.get("rows") or [])),
        "reponse": res.get("answer"), "duree_s": duree,
        "raison_hors_catalogue": res.get("raison_hors_catalogue"),
        "lectures": [{k: l.get(k) for k in ("lecteur", "statut", "plan", "raison")}
                     for l in res.get("lectures_plan") or []],
        "choix_proposes": [l.get("label") or l.get("question")
                           for l in res.get("lectures") or []],
        "controles_rates": [c for c in res.get("controles") or [] if not c["ok"]],
    }, fichier)


def avis(id_: str, valeur: str, commentaire: str = "", fichier: Optional[Path] = None) -> None:
    """valeur : 'bon' (👍) ou 'faux' (👎)."""
    _ajouter({"type": "avis", "id": id_, "date": time.strftime("%Y-%m-%d %H:%M:%S"),
              "avis": valeur, "commentaire": commentaire}, fichier)


def charger(fichier: Optional[Path] = None) -> Tuple[List[dict], Dict[str, dict]]:
    """(reponses dans l'ordre, dernier avis par id de reponse)."""
    f = Path(fichier or FICHIER)
    reponses, avis_ = [], {}
    if f.exists():
        for ligne in f.read_text(encoding="utf-8").splitlines():
            try:
                e = json.loads(ligne)
            except json.JSONDecodeError:
                continue
            if e.get("type") == "reponse":
                reponses.append(e)
            elif e.get("type") == "avis":
                avis_[e["id"]] = e
    return reponses, avis_


def bilan(fichier: Optional[Path] = None, tout: bool = False) -> None:
    reponses, avis_ = charger(fichier)
    if not reponses:
        print(f"Journal vide ({fichier or FICHIER}).")
        return
    print(f"{len(reponses)} réponse(s) du {reponses[0]['date']} au {reponses[-1]['date']}\n")

    print("Badges")
    for cle, n in Counter(r["badge"] for r in reponses).most_common():
        s, t, _ = reponse.BADGES.get(cle, ("?", cle, ""))
        print(f"   {s} {t:34} {n:4}  ({100 * n / len(reponses):.0f} %)")
    notes = [r for r in reponses if r["status"] == "ok"]
    if notes:
        verif = sum(r["badge"] in ("verifie", "deja_verifie", "votre_choix", "reference")
                    for r in notes)
        print(f"   -> {verif}/{len(notes)} réponses chiffrées sont vérifiées")
    duree = sorted(r.get("duree_s") or 0 for r in reponses)
    print(f"   durée médiane {duree[len(duree) // 2]:.0f} s, max {duree[-1]:.0f} s")

    def section(titre: str, lignes: List[str]) -> None:
        if lignes:
            print(f"\n{titre} ({len(lignes)})")
            for l in lignes[:15]:
                print(f"   - {l}")
            if len(lignes) > 15:
                print(f"   … {len(lignes) - 15} autre(s)")

    section("Avis 👎 : à corriger", [
        f"[{r['badge']}] {r['question']}  ->  {r.get('interpretation') or r.get('reponse')}"
        + (f"  ({avis_[r['id']]['commentaire']})" if avis_[r['id']].get("commentaire") else "")
        for r in reponses if avis_.get(r["id"], {}).get("avis") == "faux"])
    section("Hors catalogue : mesure ou axe à ajouter ?", [
        f"{r['question']}  ->  {r['raison_hors_catalogue']}"
        for r in reponses if r.get("raison_hors_catalogue")])
    # desaccord des lecteurs puis choix de l'analyste (entree suivante, origine « choix i »)
    lignes = []
    for i, r in enumerate(reponses):
        if r.get("regle") == "DOUBLE_LECTURE":
            suite = next((s for s in reponses[i + 1:i + 4]
                          if s["question"] == r["question"] and s.get("origine", "")
                          and s["origine"].startswith("choix")), None)
            lignes.append(f"{r['question']}  ->  "
                          + (f"choisi : {suite.get('interpretation')}" if suite
                             else "aucun choix"))
    section("Désaccords des lecteurs : règle ou exemple à ajouter ?", lignes)
    section("Contrôles de cohérence ratés : défaut du catalogue", [
        f"{r['question']}  ->  " + "; ".join(f"{c['controle']} {c['detail']}"
                                           for c in r["controles_rates"])
        for r in reponses if r.get("controles_rates")])
    section("Réponses NON vérifiées (SQL libre) : à relire", [
        f"{r['question']}" for r in reponses if r["badge"] == "non_verifie"])
    section("Avis 👍 sur des réponses vérifiées : candidates aux requêtes de référence", [
        f"{r['question']}  ->  {r.get('interpretation')}" for r in reponses
        if avis_.get(r["id"], {}).get("avis") == "bon" and r.get("plan")])
    if tout:
        print("\nToutes les réponses")
        for r in reponses:
            a = avis_.get(r["id"], {}).get("avis")
            print(f"   {r['date']}  {reponse.BADGES.get(r['badge'], ('?',))[0]} "
                  f"{'👍' if a == 'bon' else '👎' if a == 'faux' else '  '} "
                  f"{r['question']}")


def main():
    sys.stdout.reconfigure(encoding="utf-8")
    ap = argparse.ArgumentParser(description="Bilan du journal des questions")
    ap.add_argument("--tout", action="store_true", help="liste aussi toutes les réponses")
    ap.add_argument("--fichier", default=None)
    a = ap.parse_args()
    bilan(Path(a.fichier) if a.fichier else None, a.tout)


if __name__ == "__main__":
    main()
