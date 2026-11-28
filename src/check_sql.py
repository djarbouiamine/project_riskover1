"""
check_sql.py - Verifie TA requete SQL sur une question de reference Limyx (QUESTIONS_NL_SQL.pdf).

Premier objectif d'Ahmed : repondre a la main, en SQL, aux 21 questions. Ce script execute ta
requete sur db/limyx.db (lecture seule) et compare son RESULTAT au resultat attendu, avec les
regles du document :
  - colonnes : noms et ordre libres, colonnes en plus acceptees ;
  - lignes   : comparees comme un ensemble, sauf si la question impose un ordre
               (les ex aequo peuvent alors s'echanger) ;
  - montants : tolerance relative 1e-6, au moins 0,01.
En cas d'erreur, il affiche le piege de la question (« Indice »).

Usage (depuis rag_bancaire) :
    python src/check_sql.py --liste                       # les questions et leur etat
    python src/check_sql.py Q01 "SELECT COUNT(*) FROM LM_REF_COUNTERPARTY WHERE ..."
    python src/check_sql.py Q09 --file mes_requetes/Q09.sql
    python src/check_sql.py --tout                        # verifie mes_requetes/*.sql
Lectures des questions ambigues : A01_1, A01_2, ... (meme principe).
"""
import argparse
import json
import re
import sqlite3
import sys
from pathlib import Path
from typing import List, Optional, Tuple

BASE_DIR = Path(__file__).resolve().parent.parent
if str(BASE_DIR) not in sys.path:
    sys.path.insert(0, str(BASE_DIR))
import config

QUESTIONS = BASE_DIR / "data" / "limyx" / "questions_limyx.json"
MES_REQUETES = BASE_DIR / "mes_requetes"


def load_questions() -> dict:
    d = json.loads(QUESTIONS.read_text(encoding="utf-8"))
    out = {q["id"]: q for q in d["questions"]}
    for a in d["ambigues"]:
        for lec in a["lectures"]:
            out[lec["id"]] = {**lec, "niveau": "A", "ordre": False,
                              "piege": f"Lecture de la question ambigue {a['id']} : « {a['question']} »"}
    return out


# =============================================================================
#  Comparaison des resultats
# =============================================================================
def _num(v) -> Optional[float]:
    if isinstance(v, bool) or v is None:
        return None
    if isinstance(v, (int, float)):
        return float(v)
    try:
        return float(str(v))
    except ValueError:
        return None


def same_value(expected, got, tol: Optional[float] = None) -> bool:
    if expected is None or got is None:
        return expected is None and got is None
    a, b = _num(expected), _num(got)
    if a is not None and b is not None:
        if tol is not None:
            return abs(a - b) <= tol
        return abs(a - b) <= max(0.01, 1e-6 * abs(a))
    return str(expected).strip().replace("’", "'") == str(got).strip().replace("’", "'")


def map_columns(q: dict, cols: List[str], rows: List[tuple]) -> Tuple[dict, List[str]]:
    """Associe chaque colonne attendue a une colonne du resultat (meme multiensemble de valeurs).
    Renvoie (mapping colonne attendue -> index, colonnes attendues introuvables)."""
    mapping, missing, used = {}, [], set()
    tol = q.get("tolerance", {})
    for j, name in enumerate(q["colonnes"]):
        exp_vals = [r[j] for r in q["lignes"]]
        found = None
        # 1. meme nom de colonne ; 2. sinon n'importe quelle colonne aux memes valeurs
        order = sorted(range(len(cols)), key=lambda i: cols[i].lower() != name.lower())
        for i in order:
            if i in used:
                continue
            got_vals = [r[i] for r in rows]
            if _multiset_equal(exp_vals, got_vals, tol.get(name)):
                found = i
                break
        if found is None:
            missing.append(name)
        else:
            mapping[name] = found
            used.add(found)
    return mapping, missing


def _multiset_equal(a: list, b: list, tol=None) -> bool:
    if len(a) != len(b):
        return False
    rest = list(b)
    for x in a:
        for k, y in enumerate(rest):
            if same_value(x, y, tol):
                del rest[k]
                break
        else:
            return False
    return True


def compare(q: dict, cols: List[str], rows: List[tuple]) -> Tuple[bool, str]:
    exp = q["lignes"]
    if len(rows) != len(exp):
        return False, f"{len(rows)} ligne(s) obtenue(s), {len(exp)} attendue(s)."
    mapping, missing = map_columns(q, cols, rows)
    if missing:
        return False, ("Valeurs attendues introuvables dans ton résultat pour : "
                       + ", ".join(missing) + ".")
    tol = q.get("tolerance", {})
    proj = [[r[mapping[n]] for n in q["colonnes"]] for r in rows]

    def row_eq(e, g):
        return all(same_value(x, y, tol.get(n)) for x, y, n in zip(e, g, q["colonnes"]))

    if not q.get("ordre"):
        rest = list(proj)
        for e in exp:
            k = next((k for k, g in enumerate(rest) if row_eq(e, g)), None)
            if k is None:
                return False, f"Ligne attendue absente (ou combinaison différente) : {e}"
            del rest[k]
        return True, ""
    # Ordre impose : blocs d'ex aequo (memes valeurs numeriques) permutables
    i = 0
    while i < len(exp):
        j = i + 1
        nums = lambda r: [x for x in r if _num(x) is not None and not isinstance(x, str)]
        while j < len(exp) and all(same_value(a, b) for a, b in zip(nums(exp[i]), nums(exp[j]))):
            j += 1
        block_e, block_g = exp[i:j], proj[i:j]
        rest = list(block_g)
        for e in block_e:
            k = next((k for k, g in enumerate(rest) if row_eq(e, g)), None)
            if k is None:
                return False, (f"Ordre ou valeur différent au rang {i + 1} : attendu {e}, "
                               f"obtenu {block_g[0]}")
            del rest[k]
        i = j
    return True, ""


# =============================================================================
#  Execution
# =============================================================================
def run(sql: str):
    con = sqlite3.connect(f"file:{config.RISKOVER_DB_PATH}?mode=ro", uri=True)
    try:
        cur = con.execute(sql)
        cols = [c[0] for c in cur.description or []]
        return cols, cur.fetchall()
    finally:
        con.close()


def check(qid: str, sql: str, questions: dict, verbose: bool = True) -> bool:
    q = questions.get(qid.upper())
    if not q:
        raise SystemExit(f"Question inconnue : {qid} (voir --liste)")
    sql = re.sub(r"^\s*--.*$", "", sql, flags=re.M).strip().rstrip(";")
    if not sql:
        if verbose:
            print(f"[{q['id']}] (pas encore de requête)")
        return False
    try:
        cols, rows = run(sql)
    except sqlite3.Error as e:
        print(f"[{q['id']}] ✘ Erreur SQLite : {e}")
        return False
    ok, why = compare(q, cols, rows)
    if ok:
        print(f"[{q['id']}] ✔ Résultat correct ({len(rows)} ligne(s))")
    else:
        print(f"[{q['id']}] ✘ {why}")
        if verbose:
            print(f"      Ton résultat : {cols}")
            for r in rows[:5]:
                print(f"        {r}")
            if len(rows) > 5:
                print(f"        ... {len(rows) - 5} autre(s)")
            print(f"      Indice : {q['piege']}")
    return ok


def write_templates(questions: dict) -> int:
    """Cree mes_requetes/<id>.sql (question en commentaire) pour les fichiers absents."""
    MES_REQUETES.mkdir(exist_ok=True)
    n = 0
    for qid, q in questions.items():
        p = MES_REQUETES / f"{qid}.sql"
        if not p.exists():
            p.write_text(f"-- {qid} (niveau {q['niveau']}) : {q['question']}\n"
                         f"-- Résultat attendu : {len(q['lignes'])} ligne(s)"
                         f"{', ordre imposé' if q.get('ordre') else ''}\n\n", encoding="utf-8")
            n += 1
    return n


def main():
    sys.stdout.reconfigure(encoding="utf-8")
    p = argparse.ArgumentParser()
    p.add_argument("qid", nargs="?", help="Q01, Q09, A01_2...")
    p.add_argument("sql", nargs="?", help="La requete (ou --file)")
    p.add_argument("--file", help="Fichier .sql contenant la requete")
    p.add_argument("--tout", action="store_true", help="Verifie tous les fichiers de mes_requetes/")
    p.add_argument("--liste", action="store_true", help="Liste les questions")
    args = p.parse_args()
    questions = load_questions()

    if args.liste or not (args.qid or args.tout):
        n = write_templates(questions)
        if n:
            print(f"{n} fichier(s) modèle créé(s) dans {MES_REQUETES}\n")
        for qid, q in questions.items():
            print(f"{qid:6} niv. {q['niveau']}  {q['question']}")
        return
    if args.tout:
        files = sorted(MES_REQUETES.glob("*.sql"))
        ids = [f.stem.upper() for f in files if f.stem.upper() in questions]
        ok = sum(check(i, (MES_REQUETES / f"{i}.sql").read_text(encoding="utf-8"), questions,
                       verbose=False) for i in ids)
        print(f"\n{ok}/{len(ids)} correcte(s)")
        return
    sql = Path(args.file).read_text(encoding="utf-8") if args.file else args.sql
    if not sql:
        f = MES_REQUETES / f"{args.qid.upper()}.sql"
        sql = f.read_text(encoding="utf-8") if f.exists() else ""
    check(args.qid, sql, questions)


if __name__ == "__main__":
    main()
