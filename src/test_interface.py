"""
Test de l'interface sans navigateur ni modele (streamlit AppTest + faux modele) : question ->
badge et tableau ; desaccord -> 2 choix -> reponse « votre lecture » memorisee ; avis 👍 dans
le journal. Cache, journal et references : fichiers temporaires.

  python src/test_interface.py
"""
import json
import sys
import tempfile
from pathlib import Path

sys.stdout.reconfigure(encoding="utf-8")
RACINE = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(RACINE))
from streamlit.testing.v1 import AppTest  # noqa: E402

from src import journal, planificateur, references, semantic_guard  # noqa: E402

PLANS = {
    "Quelle est l'exposition brute par type d'instrument ?":
        {"mesures": ["ead_brute"], "axes": ["type_instrument"]},
    "Nombre de garants des débiteurs japonais ?": None,   # desaccord residence / risque
}


def faux(modele, messages, schema=None, think=None):
    q = messages[-1]["content"].split("Question : ")[-1].split("\nPlan")[0]
    if q == "Nombre de garants des débiteurs japonais ?":
        # lecteur A : pays de residence ; lecteur B (schema avec « lecture ») : sans filtre
        b = "lecture" in (schema or {}).get("required", [])
        return json.dumps({"hors_catalogue": False, "lecture": "x", "mesures": ["nb_garants"],
                           "filtres": [] if b else [{"axe": "pays_residence", "op": "=",
                                                     "valeurs": ["JP"]}]})
    return json.dumps({"hors_catalogue": False, "lecture": "x", **PLANS[q]})


planificateur.appeler_ollama = faux
semantic_guard.check = lambda *a, **k: None          # pas de serveur d'embeddings
journal.FICHIER = Path(tempfile.mkdtemp()) / "journal.jsonl"
references.FICHIER = Path(tempfile.mkdtemp()) / "refs.json"
tmp_cache = Path(tempfile.mkdtemp()) / "plans.json"
planificateur._caches[str(planificateur.text2sql.DB_PATH)] = planificateur.CachePlans(tmp_cache)

ok = []
def check(nom, cond, info=""):
    ok.append(cond)
    print(("✔ " if cond else "✘ ") + nom + (f"  [{info}]" if info and not cond else ""))

at = AppTest.from_file(str(RACINE / "app.py"), default_timeout=120)
at.run()
check("la page s'affiche sans erreur", not at.exception, str(at.exception))
at.chat_input[0].set_value("Quelle est l'exposition brute par type d'instrument ?").run()
check("question -> pas d'erreur", not at.exception, str(at.exception))
textes = " ".join(m.value for m in at.markdown) + " ".join(s.value for s in at.success)
check("badge ✅ Vérifié affiché", "✅ Vérifié" in textes, textes[:300])
check("tableau affiché", len(at.dataframe) == 1)
check("phrase avec montant en EUR", "EUR" in textes)
at.chat_input[0].set_value("Nombre de garants des débiteurs japonais ?").run()
textes = " ".join(m.value for m in at.markdown) + " ".join(i.value for i in at.info)
check("désaccord -> précision demandée", "Précision demandée" in textes, textes[:300])
boutons = [b for b in at.button if b.label.startswith("1.") or b.label.startswith("2.")]
check("2 choix proposés", len(boutons) == 2, [b.label for b in at.button])
if boutons:
    boutons[1].click().run()
    textes = " ".join(m.value for m in at.markdown) + " ".join(s.value for s in at.success)
    check("choix -> ✅ Vérifié (votre lecture)", "votre lecture" in textes, textes[:300])
    check("choix mémorisé dans le cache",
          "garants des debiteurs japonais" in tmp_cache.read_text(encoding="utf-8"))
bons = [b for b in at.button if b.label == "👍"]
if bons:
    bons[-1].click().run()
lignes = journal.FICHIER.read_text(encoding="utf-8").splitlines()
check("journal : 3 réponses + 1 avis", sum('"type": "reponse"' in l for l in lignes) == 3
      and sum('"type": "avis"' in l for l in lignes) == 1, str(len(lignes)))
print(f"\n{sum(ok)}/{len(ok)} tests OK")
sys.exit(0 if all(ok) else 1)
