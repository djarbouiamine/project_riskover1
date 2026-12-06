"""
Tests sans modele du SQL libre (questions hors catalogue) : la requete est ecrite deux fois ;
memes resultats -> reponse « non verifiee » ; resultats differents -> « incertain », aucun
chiffre montre. Faux modele, base Limyx en lecture seule.

  python src/test_sql_libre.py
"""
import sys
from pathlib import Path

sys.stdout.reconfigure(encoding="utf-8")
RACINE = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(RACINE))
import config  # noqa: E402
from src import reponse, semantic_guard, text2sql  # noqa: E402

semantic_guard.check = lambda *a, **k: None          # pas de serveur d'embeddings
config.SQL_LIBRE_DOUBLE = True
ok = []


def check(nom, cond, info=""):
    cond = bool(cond)
    ok.append(cond)
    print(("✔ " if cond else "✘ ") + nom + (f"  [{info}]" if info and not cond else ""))


def faux_modele(*sqls):
    """Renvoie les requetes dans l'ordre (la derniere ensuite)."""
    appels = []

    def llm(modele, messages):
        appels.append(messages[-1]["content"][:80])
        return f"```sql\n{sqls[min(len(appels) - 1, len(sqls) - 1)]}\n```"
    llm.appels = appels
    return llm


Q = "Combien d'entités juridiques compte le groupe bancaire ?"
UN = "SELECT COUNT(*) AS nb FROM LM_REF_LEGAL_ENTITY"
AUTRE = "SELECT COUNT(*) AS nb FROM LM_REF_LEGAL_ENTITY WHERE PARENT_LEGAL_ENTITY_CODE IS NULL"

llm = faux_modele(UN, UN)
r = text2sql.solve(Q, llm=llm, linking=False, plan=False)
check("1. deux rédactions, même résultat -> réponse ⚠️ non vérifiée",
      r["status"] == "ok" and r.get("redactions_concordantes")
      and reponse.cle_badge(r) == "non_verifie", r["status"])
check("1b. le modèle a écrit deux fois", len(llm.appels) == 2, str(len(llm.appels)))
check("1c. la phrase le dit", "Deux rédactions indépendantes" in r.get("answer", ""),
      r.get("answer", "")[:200])

llm = faux_modele(UN, AUTRE)
r = text2sql.solve(Q, llm=llm, linking=False, plan=False)
check("2. résultats différents -> ❔ incertain, aucun chiffre",
      r["status"] == "incertain" and not r["rows"] and reponse.cle_badge(r) == "incertain",
      r["status"])
check("2b. les deux requêtes sont gardées pour un expert",
      r.get("sql") and r.get("sql_seconde") and r["sql"] != r["sql_seconde"])

config.SQL_LIBRE_DOUBLE = False
llm = faux_modele(UN, AUTRE)
r = text2sql.solve(Q, llm=llm, linking=False, plan=False)
check("3. double rédaction désactivée -> une seule écriture",
      r["status"] == "ok" and len(llm.appels) == 1, f"{r['status']} {len(llm.appels)}")

print(f"\n{sum(ok)}/{len(ok)} tests OK")
sys.exit(0 if all(ok) else 1)
