"""
text2sql.py - Outil text-to-SQL (question en francais -> SELECT -> resultat).

Fonctionne avec N'IMPORTE QUELLE base SQLite (--db chemin/base.db) : le schema, les
cles etrangeres et les valeurs possibles sont lus automatiquement. Un dictionnaire de
donnees optionnel <base>.docs.json ameliore les resultats quand les noms de colonnes sont
codes (voir README, section « Utiliser une autre base »).

Chaine :
  question -> prompt (regles + M-Schema) -> LLM (Ollama) -> requete SQL
           -> validation (1 seul SELECT, pas de *, tables autorisees)
           -> reecriture norm() (majuscules / accents ignores) + LIMIT 200
           -> verification des valeurs (Examples) -> execution en lecture seule
           -> si erreur : le modele recoit l'erreur et corrige (MAX_RETRIES fois)
           -> journalisation dans logs/queries.log

norm(x) est une fonction Python enregistree dans SQLite :
    norm('  SANTÉ ') == norm('sante') == 'sante'
Donc norm(e.COUNTERPARTY_CODE) = norm('tk_cp00019') trouve 'TK_CP00019'.

Usage (depuis rag_bancaire) :
    python src/text2sql.py "Combien de contreparties actives compte le portefeuille ?"
    python src/text2sql.py --model qwen2.5-coder:14b
    python src/text2sql.py --show-prompt "Quels taux de change sont utilises ?"
    python src/text2sql.py --no-answer "..."   (sans redaction de la reponse en francais)
"""
import argparse
import re
import sqlite3
import sys
import time
import unicodedata
from datetime import datetime
from pathlib import Path
from typing import Callable, Dict, List, Optional, Tuple

import requests

BASE_DIR = Path(__file__).resolve().parent.parent
if str(BASE_DIR) not in sys.path:
    sys.path.insert(0, str(BASE_DIR))

try:
    from src.mschema import DbSchema
    from src import guard, semantic_guard, ambiguity
except ImportError:  # lancement direct depuis src/
    from mschema import DbSchema
    import guard
    import semantic_guard
    import ambiguity

import config

OLLAMA_URL = config.OLLAMA_URL
SQL_MODEL = config.SQL_MODEL
ANSWER_MODEL = config.MODEL_NAME
DB_PATH = Path(config.RISKOVER_DB_PATH)
LOG_FILE = Path(config.QUERY_LOG_PATH)

# Limites (modifiables dans config.py, par variable d'environnement ou par option --limit / --show)
MAX_ROWS = config.MAX_ROWS            # lignes max renvoyees par la base (LIMIT ajoute au SQL)
SHOW_ROWS = config.SHOW_ROWS          # lignes affichees a l'ecran
ANSWER_ROWS = config.ANSWER_ROWS      # lignes donnees au modele qui redige la reponse
MAX_RETRIES = 3        # corrections possibles apres la 1re requete (erreur, jointure, valeur...)
HORS_BASE = "HORS_BASE"

# Tables que le modele a le droit de lire (None = toutes les tables de la base)
ALLOWED_TABLES: Optional[List[str]] = None

FORBIDDEN = ("insert", "update", "delete", "drop", "alter", "create", "attach",
             "detach", "pragma", "replace", "truncate", "vacuum", "reindex",
             "analyze", "exec", "execute", "grant", "revoke", "load_extension")

_STRING = r"'(?:[^']|'')*'"


# =============================================================================
#  norm() : comparaison sans majuscules ni accents
# =============================================================================
def norm(x):
    """Minuscules, sans accents, sans espaces en trop. None reste None."""
    if x is None:
        return None
    s = unicodedata.normalize("NFD", str(x).strip().lower())
    s = "".join(c for c in s if unicodedata.category(c) != "Mn")
    return re.sub(r"\s+", " ", s)


def connect(db_path: Path = None, allowed_tables: Optional[List[str]] = None,
            guard: bool = True) -> sqlite3.Connection:
    """Connexion en LECTURE SEULE avec norm() enregistree.
    guard=True : un authorizer SQLite refuse tout sauf la lecture des tables autorisees."""
    db_path = Path(db_path or DB_PATH)
    con = sqlite3.connect(f"file:{db_path.as_posix()}?mode=ro", uri=True)
    con.create_function("norm", 1, norm, deterministic=True)
    if guard:
        allowed = {t.lower() for t in allowed_tables} if allowed_tables else None

        def authorizer(action, arg1, arg2, dbname, source):
            if action in (sqlite3.SQLITE_SELECT, sqlite3.SQLITE_FUNCTION,
                          sqlite3.SQLITE_RECURSIVE):
                return sqlite3.SQLITE_OK
            if action == sqlite3.SQLITE_READ:
                table = (arg1 or "").lower()
                if table.startswith("sqlite_"):
                    return sqlite3.SQLITE_DENY
                if allowed is None or table in allowed:
                    return sqlite3.SQLITE_OK
                return sqlite3.SQLITE_DENY
            return sqlite3.SQLITE_DENY

        con.set_authorizer(authorizer)
    return con


# =============================================================================
#  Prompt
# =============================================================================
RULES = """\
1. Une seule requête SELECT, jamais INSERT/UPDATE/DELETE/DROP.
2. Texte comparé à une VALEUR écrite : norm(colonne) = norm('valeur')  (ignore majuscules/accents)
3. Colonne avec Examples → utiliser une valeur de la liste, jamais inventée.
4. Jointure entre deux colonnes : JAMAIS de norm() (t1.CODE = t2.CODE), les codes stockés sont identiques.
5. Jointures seulement via les 【Foreign keys】, colonnes préfixées par l'alias.
6. Pas de SELECT *, LIMIT 200.
7. Question impossible → SELECT 'HORS_BASE' AS erreur;"""

EXAMPLES = """\
Question : Combien de devises sont marquées comme majeures ?
```sql
SELECT COUNT(cu.CURRENCY_CODE) AS nb_devises FROM LM_REF_CURRENCY AS cu WHERE cu.IS_MAJOR_CCY_FLAG = 1 LIMIT 200;
```
Question : lignes d'exposition de la contrepartie tk_cp00019 avec le nom de leur devise
```sql
SELECT e.INSTRUMENT_TYPE_CD, e.EAD_AMT, cu.CURRENCY_NAME FROM LM_EXPO_RESULT AS e LEFT JOIN LM_REF_CURRENCY AS cu ON cu.CURRENCY_CODE = e.CURRENCY_CODE WHERE norm(e.COUNTERPARTY_CODE) = norm('TK_CP00019') LIMIT 200;
```
Question : Quel est le salaire moyen des employés ?
```sql
SELECT 'HORS_BASE' AS erreur;
```
Question : Exposition brute et nette par région de risque
```sql
SELECT e.REGION_CODE, r.REGION_NAME, COUNT(*) AS nb_lignes, SUM(CASE WHEN e.INSTRUMENT_TYPE_CD <> 'GUARANTEE' THEN e.GROSS_EAD_AMT ELSE 0 END) AS ead_brute, SUM(e.EAD_AMT) AS ead_nette FROM LM_EXPO_RESULT AS e LEFT JOIN LM_REF_REGION AS r ON r.REGION_CODE = e.REGION_CODE GROUP BY e.REGION_CODE, r.REGION_NAME LIMIT 200;
```
Question : Montants de la position sur titre TK_SEC00006_c001
```sql
SELECT e.INSTRUMENT_CODE, e.GROSS_EAD_AMT, e.COLLATERAL_AMT, e.EAD_AMT FROM LM_EXPO_RESULT AS e WHERE e.INSTRUMENT_TYPE_CD = 'SECURITY' AND e.INSTRUMENT_CODE LIKE 'TK_SEC00006_c001|%' LIMIT 200;
```
Question : Les 5 divisions NACE qui portent le plus d'exposition nette
```sql
WITH RECURSIVE up(start_code, code) AS (SELECT s.SECTOR_CODE, s.SECTOR_CODE FROM LM_REF_SECTOR AS s UNION ALL SELECT up.start_code, p.PARENT_SECTOR_CODE FROM up JOIN LM_REF_SECTOR AS p ON p.SECTOR_CODE = up.code WHERE p.PARENT_SECTOR_CODE IS NOT NULL) SELECT d.SECTOR_CODE AS division_code, d.SECTOR_NAME AS division, SUM(e.EAD_AMT) AS ead_nette FROM LM_EXPO_RESULT AS e JOIN up ON up.start_code = e.SECTOR_CODE JOIN LM_REF_SECTOR AS d ON d.SECTOR_CODE = up.code AND d.SECTOR_LEVEL_NB = 1 GROUP BY d.SECTOR_CODE, d.SECTOR_NAME ORDER BY ead_nette DESC LIMIT 5;
```
Question : Exposition brute des prêts, en livres sterling
```sql
SELECT SUM(e.GROSS_EAD_AMT) / fx.MID_RT AS ead_brute_gbp FROM LM_EXPO_RESULT AS e JOIN LM_MKT_FX_RATE AS fx ON fx.FROM_CURRENCY_CODE = 'GBP' AND fx.TO_CURRENCY_CODE = 'EUR' WHERE e.INSTRUMENT_TYPE_CD = 'LOAN' LIMIT 200;
```
Question : Les 3 garants qui couvrent le plus gros montant, avec leur nombre de garanties
```sql
SELECT a.GUARANTOR_CPTY_CODE, c.COUNTERPARTY_NAME, COUNT(DISTINCT a.CRM_CODE) AS nb_garanties, SUM(a.ALLOCATED_AMT) AS montant_alloue FROM LM_EXPO_CRM_ALLOCATION AS a JOIN LM_REF_COUNTERPARTY AS c ON c.SNAPSHOT_KEY = a.SNAPSHOT_KEY AND c.COUNTERPARTY_CODE = a.GUARANTOR_CPTY_CODE WHERE a.CRM_TYPE_CD = 'GUARANTEE' GROUP BY a.GUARANTOR_CPTY_CODE, c.COUNTERPARTY_NAME ORDER BY montant_alloue DESC LIMIT 3;
```"""

# Conventions propres a une base, donnees au modele en plus du schema. Source pour Limyx :
# STRUCTURE_BASE.pdf, chapitre 2 (« Les regles de jointure a connaitre »), verifiees sur les
# donnees. Ce sont des regles GENERALES de la base, pas des reponses a des questions.
CONVENTIONS = {
    "limyx": """\
- Montants : tous en euros (REPORTING_CCY = 'EUR'). CURRENCY_CODE est la devise d'origine de l'opération, pas celle du montant : ne convertis rien, sauf si la question demande une autre devise. Conversion : LM_MKT_FX_RATE donne 1 FROM_CURRENCY_CODE = MID_RT EUR ; un montant en euros vaut donc montant / MID_RT dans la devise FROM_CURRENCY_CODE.
- Lignes de transfert de garantie (INSTRUMENT_TYPE_CD = 'GUARANTEE') : ce ne sont pas des instruments ; elles portent le risque transféré au garant (COUNTERPARTY_CODE = le garant), et le même montant figure déjà chez le débiteur dans GUARANTEE_OUT_AMT.
  * EAD NETTE (SUM(EAD_AMT)) : AUCUN filtre sur INSTRUMENT_TYPE_CD, les lignes GUARANTEE restent dans la somme (c'est le risque porté par le garant).
  * EAD BRUTE (GROSS_EAD_AMT), montants couverts (COLLATERAL_AMT, GUARANTEE_OUT_AMT), nombre d'instruments : exclus-les, sinon double comptage. Si la même requête calcule aussi l'EAD nette, n'exclus pas dans le WHERE : SUM(CASE WHEN INSTRUMENT_TYPE_CD <> 'GUARANTEE' THEN GROSS_EAD_AMT ELSE 0 END).
- Code d'instrument : INSTRUMENT_CODE = 'CODE|PORTEFEUILLE|...|DATE'. Pour un instrument donné par son code, filtre INSTRUMENT_CODE LIKE 'CODE|%' (avec le séparateur |) ; sans le |, d'autres codes qui commencent pareil sont ramenés.
- Pays : « pays de risque » = LM_EXPO_RESULT.RISK_COUNTRY_CODE (vide sur la moitié des lignes) ; « pays de résidence », « résident(e)s », « pays de la contrepartie » = LM_REF_COUNTERPARTY.COUNTRY_CODE (toujours renseigné).
- Arbres, à remonter avec WITH RECURSIVE jusqu'au niveau demandé : secteurs NACE classe (10.91) -> groupe -> division -> section (C) par PARENT_SECTOR_CODE (section : SECTOR_LEVEL_NB IS NULL ; la lettre de section n'est pas dans le code de classe) ; régions : pays -> LM_REF_COUNTRY.REGION_CODE -> PARENT_REGION_CODE jusqu'à la zone dont le parent est 'WORLD' (= continent ; un pays peut pointer directement vers un continent) ; types d'instrument : PARENT_INSTRUMENT_TYPE_CODE jusqu'à 'ON_BALANCE' (bilan) ou 'OFF_BALANCE' (hors bilan) ; attention, GUARANTEE est rangé sous OFF_BALANCE : un filtre hors bilan ne l'exclut pas. La récursion part TOUJOURS du référentiel (LM_REF_SECTOR, LM_REF_REGION, LM_REF_INSTRUMENT_TYPE), jamais de LM_EXPO_RESULT (sinon chaque ligne d'exposition est dupliquée et les montants multipliés).
- Groupes de contreparties : LM_REF_COUNTERPARTY_LINK (SOURCE_CPTY_CODE = mère, TARGET_CPTY_CODE = fille), liens IS_ACTIVE_FLAG = 1, LINK_END_DT IS NULL, LINK_TYPE_CD IN ('CONTROL', 'GROUP'). La tête de groupe est l'ancêtre sans mère : remonte avec WITH RECURSIVE.
- Sûretés et garanties : LM_EXPO_CRM_ALLOCATION (une ligne par protection et par exposition couverte). Une même protection (CRM_CODE) couvre plusieurs expositions : compte les protections avec COUNT(DISTINCT CRM_CODE). GUARANTOR_CPTY_CODE = le garant, COUNTERPARTY_CODE = le débiteur couvert. Jointure avec LM_EXPO_RESULT sur INSTRUMENT_TYPE_CD et INSTRUMENT_CODE.
- Snapshot : quand deux tables ont SNAPSHOT_KEY, la jointure porte aussi sur SNAPSHOT_KEY.
- Référentiels : IS_ACTIVE_FLAG = 0 signale une ligne supprimée ; pour compter des contreparties, liens, etc., filtre IS_ACTIVE_FLAG = 1.
- Échelles : _RT est un ratio (1 = 100 %), _PCT un pourcentage de 0 à 100.""",
}


def conventions_for(db_path) -> str:
    return CONVENTIONS.get(Path(db_path).stem.lower(), "") if db_path else ""


# Gabarit d'entrainement de XiYanSQL-QwenCoder (fiche Hugging Face, version chinoise) :
# question au debut ET a la fin, M-Schema, « 参考信息 » = informations de reference,
# prompt termine par ```sql. Utilise automatiquement si le nom du modele contient « xiyan ».
XIYAN_TEMPLATE = (
    "你是一名{dialect}专家，现在需要阅读并理解下面的【数据库schema】描述，以及可能用到的"
    "【参考信息】，并运用{dialect}知识生成sql语句回答【用户问题】。\n"
    "【用户问题】\n{question}\n\n"
    "【数据库schema】\n{db_schema}\n\n"
    "【参考信息】\n{evidence}\n\n"
    "【用户问题】\n{question}\n\n"
    "```sql")


def build_prompt_xiyan(question: str, mschema: str, dialect: str = "SQLite",
                       values: Optional[List[Dict]] = None, hors_livraison: str = "",
                       conventions: str = "") -> str:
    """Meme contenu que build_prompt (regles, hors livraison, valeurs trouvees), range dans
    le format d'origine de XiYan : tout ce qui n'est pas le schema va dans 【参考信息】."""
    evidence = [RULES.replace("LIMIT 200", f"LIMIT {MAX_ROWS}"),
                "norm() existe dans la base : minuscules + sans accents, pour COMPARER seulement."]
    if conventions:
        evidence.append(conventions)
    if hors_livraison:
        evidence.append(hors_livraison.strip())
    if values:
        evidence.append("Valeurs réelles trouvées : " + "; ".join(
            f"{v['table']}.{v['colonne']} = '{v['valeur']}'" for v in values))
    return XIYAN_TEMPLATE.format(dialect=dialect, question=question, db_schema=mschema,
                                 evidence="\n".join(evidence))


def build_prompt(question: str, mschema: str, dialect: str = "SQLite",
                 values: Optional[List[Dict]] = None, hors_livraison: str = "",
                 model: str = "", conventions: str = "") -> str:
    if "xiyan" in (model or "").lower():
        return build_prompt_xiyan(question, mschema, dialect, values, hors_livraison,
                                  conventions)
    conv = f"【Conventions de la base】\n{conventions}\n\n" if conventions else ""
    found = ""
    if values:
        found = ("【Valeurs trouvées dans la base】 (valeurs réelles proches des mots de la "
                 "question, à utiliser telles quelles si elles correspondent au sens)\n"
                 + "\n".join(f"- {v['table']}.{v['colonne']} = '{v['valeur']}'  "
                             f"(question : « {v['texte_question']} »)" for v in values)
                 + "\n\n")
    rules = RULES.replace("LIMIT 200", f"LIMIT {MAX_ROWS}")
    examples = EXAMPLES.replace("LIMIT 200", f"LIMIT {MAX_ROWS}")
    return (
        f"Tu es un expert {dialect}. Lis le schéma de la base (format M-Schema) puis écris "
        f"UNE requête {dialect} qui répond à la question de l'analyste.\n"
        "Réponds uniquement avec la requête dans un bloc ```sql```, sans explication.\n\n"
        f"【Règles】\n{rules}\n"
        "- norm() est une fonction disponible dans la base : minuscules + sans accents. "
        "Utilise-la seulement pour COMPARER (WHERE, ON, HAVING), jamais sur les colonnes "
        "affichées après SELECT : les valeurs doivent rester telles qu'en base.\n"
        "- Ajoute seulement les filtres demandés dans la question, n'en invente pas.\n"
        "- Quand tu listes des entités (contreparties, instruments...) après une jointure, utilise "
        "SELECT DISTINCT pour ne pas les répéter.\n"
        "- « aucun », « sans », « non lié », « vide » sur une colonne : utilise IS NULL "
        "(pas = '').\n"
        "- « jamais », « aucun(e) » portant sur une AUTRE table (ex. instruments sans sûreté) : "
        "utilise NOT EXISTS (SELECT 1 FROM ... WHERE ...), pas LEFT JOIN ... IS NULL.\n"
        "- Dans une répartition (GROUP BY), garde le groupe NULL (valeur non renseignée) : il "
        "fait partie de la réponse. Regroupe donc sur la colonne de la table principale et "
        "rattache le libellé par LEFT JOIN (un JOIN simple ferait disparaître le groupe NULL). "
        "Dans une sous-requête MAX/MIN seulement, exclus la clé NULL (WHERE colonne IS NOT NULL).\n"
        # ---- Phase 3 : forme du resultat ----
        "- Forme du résultat : pour chaque entité listée ou regroupée (contrepartie, pays, "
        "secteur, entité juridique, type...), renvoie son CODE et son LIBELLÉ (nom) quand un "
        "référentiel le donne. Pour une entité précise demandée (une contrepartie, un "
        "instrument), renvoie aussi son code.\n"
        "- Mets toujours dans le SELECT la mesure qui sert à trier, classer ou filtrer "
        "(ex. ORDER BY SUM(EAD_AMT) -> SUM(EAD_AMT) AS ead_nette dans le SELECT).\n"
        "- Dans une répartition (GROUP BY) ou un total filtré, ajoute COUNT(*) AS nb_lignes.\n"
        # ---- Forme du resultat : completude et niveau de detail ----
        "- Réponds à TOUT ce que demande la question : chaque quantité demandée (montant, "
        "nombre de..., nom, code) est une colonne du SELECT final. Avec une CTE, ne perds pas "
        "dans le SELECT final les mesures calculées dans la CTE.\n"
        "- Part, taux, ratio, pourcentage : renvoie le numérateur, le dénominateur ET le taux "
        "en pourcentage (100.0 * numérateur / dénominateur).\n"
        "- Montant composé de plusieurs colonnes (ex. part couverte = sûretés + garanties) : "
        "renvoie chaque composante et le total.\n"
        "- Niveau de détail : GROUP BY seulement si la question demande une répartition "
        "(« par X », « selon X », « chaque X », « répartition », un classement). Regroupe "
        "alors sur le seul code de l'axe X au niveau demandé (+ son libellé), jamais sur un "
        "niveau plus fin ni sur une autre colonne. Sans répartition demandée, une question "
        "portant sur un ensemble (« les secteurs A et B », « les contreparties d'un pays ») "
        "attend UN total sur une ligne.\n"
        "- Si la mesure demandée (chiffre d'affaires, salaire, note...) n'est pas une colonne "
        "du schéma, réponds HORS_BASE : ne la remplace jamais par une autre mesure.\n"
        "- Pour « le plus / le moins », renvoie toutes les égalités (sous-requête MAX/MIN), "
        "pas LIMIT 1.\n"
        "- Les dates sont du texte AAAA-MM-JJ ; utilise strftime() ou des comparaisons de texte.\n\n"
        f"【Exemples】\n{examples}\n\n"
        f"【Schéma de la base】\n{mschema}\n\n"
        f"{conv}"
        f"{hors_livraison}"
        f"{found}"
        f"【Question】\n{question}\n"
    )


# =============================================================================
#  Extraction, validation et reecriture du SQL
# =============================================================================
def extract_sql(text: str) -> str:
    text = re.sub(r"<think>.*?</think>", "", text, flags=re.S | re.I)
    m = re.search(r"```(?:sql|sqlite)?\s*(.*?)```", text, flags=re.S | re.I)
    if m:
        text = m.group(1)
    else:
        # Prompt termine par ```sql (gabarit XiYan) : la reponse commence directement par le
        # SQL et ne contient que le ``` de FERMETURE -> on coupe a cet endroit
        text = text.split("```", 1)[0]
    m = re.search(r"\b(with|select)\b.*", text, flags=re.S | re.I)
    sql = (m.group(0) if m else text).strip()
    return sql.rstrip().rstrip(";").strip()


def _mask_strings(sql: str) -> str:
    """Remplace le contenu des chaines par '' pour analyser la structure sans faux positifs."""
    return re.sub(_STRING, "''", sql)


def is_hors_base(sql: str) -> bool:
    return bool(re.match(r"^\s*select\s+'HORS_BASE'", sql, flags=re.I))


def validate_sql(sql: str) -> Tuple[bool, str]:
    """Regles 1 et 6 : un seul SELECT, aucun mot interdit, pas de SELECT *."""
    if not sql.strip():
        return False, "Requête vide."
    masked = _mask_strings(sql)
    if ";" in masked:
        return False, "Une seule requête est autorisée (point-virgule intermédiaire)."
    if "--" in masked or "/*" in masked:
        return False, "Les commentaires SQL sont interdits."
    first = re.match(r"^\s*([A-Za-z]+)", masked)
    if not first or first.group(1).lower() not in ("select", "with"):
        return False, "Seules les requêtes SELECT sont autorisées."
    low = masked.lower()
    for w in FORBIDDEN:
        if re.search(rf"\b{w}\b", low):
            return False, f"Mot-clé interdit : {w.upper()}."
    if re.search(r"\bselect\s+(?:distinct\s+|all\s+)?\*|\w\.\*", low):
        return False, "SELECT * est interdit : liste seulement les colonnes utiles."
    return True, ""


def enforce_limit(sql: str, max_rows: Optional[int] = None) -> str:
    """Regle 6 : LIMIT final ajoute s'il manque, ramene a max_rows s'il est plus grand.
    Un LIMIT plus petit ecrit par le modele (ex. « les 5 premiers » -> LIMIT 5) est garde."""
    max_rows = max_rows or MAX_ROWS
    m = re.search(r"\blimit\s+(\d+)(\s+offset\s+\d+)?\s*$", _mask_strings(sql), flags=re.I)
    if not m:
        return f"{sql} LIMIT {max_rows}"
    if int(m.group(1)) > max_rows:
        return sql[:m.start(1)] + str(max_rows) + sql[m.end(1):]
    return sql


def apply_norm(sql: str, text_columns, schema: Optional[DbSchema] = None) -> str:
    """Regles 2 et 4 : si le modele oublie norm(), on l'ajoute.
    colonne_texte = 'v'        -> norm(colonne_texte) = norm('v')
    colonne_texte IN ('a','b') -> norm(colonne_texte) IN (norm('a'), norm('b'))
    colonne_texte LIKE '%v%'   -> norm(colonne_texte) LIKE norm('%v%')
    norm(col) = 'v'            -> norm(col) = norm('v')
    Seules les colonnes TEXT sont concernees (jamais les montants ou les dates numeriques)."""
    text_columns = {c.lower() for c in text_columns}
    col_re = r"(?<![\w.'])((?:\w+\.)?\w+)"

    def is_text(col: str) -> bool:
        return col.split(".")[-1].lower() in text_columns

    def wrap_list(items: str) -> str:
        vals = re.findall(_STRING, items)
        return ", ".join(f"norm({v})" for v in vals)

    # col = 'v' / col != 'v' / col <> 'v'
    def eq(m):
        col, op, val = m.group(1), m.group(2), m.group(3)
        return f"norm({col}) {op} norm({val})" if is_text(col) else m.group(0)
    sql = re.sub(col_re + r"\s*(=|!=|<>)\s*(" + _STRING + ")", eq, sql)

    # col [NOT] IN ('a', 'b')
    def inn(m):
        col, op, items = m.group(1), m.group(2), m.group(3)
        if not is_text(col):
            return m.group(0)
        return f"norm({col}) {op.upper()} ({wrap_list(items)})"
    sql = re.sub(col_re + r"\s+((?:not\s+)?in)\s*\(\s*(" + _STRING + r"(?:\s*,\s*" + _STRING
                 + r")*)\s*\)", inn, sql, flags=re.I)

    # col [NOT] LIKE 'v'
    def like(m):
        col, op, val = m.group(1), m.group(2), m.group(3)
        return f"norm({col}) {op.upper()} norm({val})" if is_text(col) else m.group(0)
    sql = re.sub(col_re + r"\s+((?:not\s+)?like)\s+(" + _STRING + ")", like, sql, flags=re.I)

    # norm(col) = 'v' (valeur non normalisee)
    sql = re.sub(r"(norm\([^()]*\))\s*(=|!=|<>)\s*(" + _STRING + ")",
                 lambda m: f"{m.group(1)} {m.group(2)} norm({m.group(3)})", sql, flags=re.I)
    sql = re.sub(r"(norm\([^()]*\))\s+((?:not\s+)?in)\s*\(\s*(" + _STRING + r"(?:\s*,\s*"
                 + _STRING + r")*)\s*\)",
                 lambda m: f"{m.group(1)} {m.group(2).upper()} ({wrap_list(m.group(3))})",
                 sql, flags=re.I)
    if schema is not None:
        sql = unwrap_exact_codes(sql, schema)
    return fix_empty_values(sql)


def _canonical(v: str) -> bool:
    """Code ecrit en forme canonique : ASCII, sans minuscule (GUARANTEE, FR, TK_LN00001|%)."""
    return v.isascii() and v == v.upper()


def _literal(s: str) -> str:
    return s[1:-1].replace("''", "'")


def unwrap_exact_codes(sql: str, schema: DbSchema) -> str:
    """Performance : norm(col) = norm('CODE') -> col = 'CODE' quand le code est deja ecrit
    exactement comme dans la base. norm() est une fonction Python appelee a chaque ligne et
    elle empeche SQLite d'utiliser ses index : dans une sous-requete correlee, la requete
    pouvait depasser la limite de temps. On ne retire norm() que si c'est sans risque :
      - colonne a liste de valeurs (Examples) : la valeur y figure a l'identique ;
      - colonne de codes sans liste (identifiants) : les valeurs reelles sont toutes en
        majuscules (Format) et la valeur ecrite aussi."""
    alias = _aliases(sql)

    def keys_for(col: str) -> List[str]:
        """Cles "TABLE.COL" visees : par l'alias s'il y en a un, sinon toutes les tables."""
        a, _, name = col.rpartition(".")
        tables = [alias[a.lower()]] if a and a.lower() in alias else schema.tables
        return [f"{t}.{c}" for t in tables for c, _, _ in schema.columns.get(
            next((x for x in schema.tables if x.lower() == t.lower()), t), [])
                if c.lower() == name.lower()]

    def raw_ok(col: str, literals: List[str], like: bool) -> bool:
        keys = keys_for(col)
        if not keys:
            return False
        stored = []
        for k in keys:
            stored += schema.examples.get(k, []) or schema.formats.get(k, [])
        if not stored:
            return False
        if like:   # LIKE de SQLite ignore deja la casse (ASCII) : il suffit d'eviter les accents
            return all(v.isascii() for v in literals) and all(str(s).isascii() for s in stored)
        if not all(_canonical(v) for v in literals):
            return False
        if all(k in schema.examples for k in keys):          # liste complete : valeur exacte
            return all(any(v in schema.examples[k] for k in keys) for v in literals)
        return all(_canonical(str(s)) for s in stored)       # codes : tous en majuscules

    col = r"((?:\w+\.)?\w+)"

    # Egalite entre DEUX colonnes (jointure, correlation) : les deux codes viennent de la base,
    # deja identiques ; norm() y coutait un appel Python par couple de lignes (jusqu'a ~1 milliard).
    sql = re.sub(r"norm\(\s*" + col + r"\s*\)\s*=\s*norm\(\s*" + col + r"\s*\)",
                 lambda m: f"{m.group(1)} = {m.group(2)}", sql, flags=re.I)

    def cmp_(m):
        c, op, val = m.group(1), m.group(2), m.group(3)
        like = "like" in op.lower()
        return f"{c} {op} {val}" if raw_ok(c, [_literal(val)], like) else m.group(0)
    sql = re.sub(r"norm\(\s*" + col + r"\s*\)\s*(=|!=|<>|(?:not\s+)?like)\s*norm\(\s*(" + _STRING
                 + r")\s*\)", cmp_, sql, flags=re.I)

    def in_(m):
        c, op, items = m.group(1), m.group(2), m.group(3)
        vals = re.findall(r"norm\(\s*(" + _STRING + r")\s*\)", items)
        if vals and raw_ok(c, [_literal(v) for v in vals], False):
            return f"{c} {op} ({', '.join(vals)})"
        return m.group(0)
    sql = re.sub(r"norm\(\s*" + col + r"\s*\)\s+((?:not\s+)?in)\s*\(((?:\s*norm\(\s*" + _STRING
                 + r"\s*\)\s*,?)+)\)", in_, sql, flags=re.I)
    return sql


def fix_empty_values(sql: str) -> str:
    """« aucun / sans / vide » : le modele ecrit souvent col = '' alors qu'en base la valeur
    manquante est NULL. On accepte les deux :
        norm(col) = norm('')   -> (col IS NULL OR col = '')
        norm(col) <> norm('')  -> (col IS NOT NULL AND col <> '')"""
    sql = re.sub(r"norm\(\s*((?:\w+\.)?\w+)\s*\)\s*=\s*norm\(''\)",
                 r"(\1 IS NULL OR \1 = '')", sql, flags=re.I)
    sql = re.sub(r"norm\(\s*((?:\w+\.)?\w+)\s*\)\s*(?:!=|<>)\s*norm\(''\)",
                 r"(\1 IS NOT NULL AND \1 <> '')", sql, flags=re.I)
    return sql


# =============================================================================
#  Regle 5 : jointures seulement via les cles etrangeres
# =============================================================================
_SQL_WORDS = {"on", "where", "join", "left", "right", "inner", "outer", "cross", "full",
              "group", "order", "limit", "using", "natural", "as", "union", "having", "select"}


def _aliases(sql: str) -> Dict[str, str]:
    """alias (et nom de table) -> nom de table, d'apres les FROM / JOIN de la requete."""
    out: Dict[str, str] = {}
    for m in re.finditer(r"\b(?:from|join)\s+\"?(\w+)\"?(?:\s+(?:as\s+)?(\w+))?",
                         _mask_strings(sql), flags=re.I):
        table, alias = m.group(1), m.group(2)
        out[table.lower()] = table
        if alias and alias.lower() not in _SQL_WORDS:
            out[alias.lower()] = table
    return out


def fk_path(schema: DbSchema, start: str, goal: str, max_len: int = 4) -> List[Tuple[str, str]]:
    """Plus court chemin de cles etrangeres entre deux tables :
    liste de conditions de jointure ('a.x', 'b.y')."""
    graph: Dict[str, List[Tuple[str, str, str]]] = {}
    for t, c, rt, rc in schema.foreign_keys:
        graph.setdefault(t.lower(), []).append((rt, f"{t}.{c}", f"{rt}.{rc}"))
        graph.setdefault(rt.lower(), []).append((t, f"{rt}.{rc}", f"{t}.{c}"))
    prev = {start.lower(): None}
    queue = [start.lower()]
    while queue:
        node = queue.pop(0)
        if node == goal.lower():
            path = []
            while prev[node] is not None:
                parent, cond = prev[node]
                path.append(cond)
                node = parent
            return path[::-1]
        for nxt, a, b in graph.get(node, []):
            if nxt.lower() not in prev:
                prev[nxt.lower()] = (node, (a, b))
                queue.append(nxt.lower())
    return []


def check_joins(sql: str, schema: DbSchema) -> List[str]:
    """Renvoie les conditions a.x = b.y qui ne correspondent a aucune cle etrangere.
    Acceptees : une cle etrangere (dans un sens ou l'autre), deux colonnes qui pointent
    vers la meme cle (ex. e.ID_TIERS = d.ID_TIERS), ou deux colonnes de meme nom."""
    if not schema.foreign_keys:
        return []          # base sans cles etrangeres declarees : rien a verifier
    alias = _aliases(sql)
    target: Dict[str, str] = {}
    fk_pairs = set()
    for t, c, rt, rc in schema.foreign_keys:
        a, b = f"{t}.{c}".lower(), f"{rt}.{rc}".lower()
        fk_pairs |= {(a, b), (b, a)}
        target[a] = b

    def canon(col: str) -> str:
        return target.get(col, col)

    problems = []
    for m in re.finditer(r"(?<![\w.])(\w+)\.(\w+)\s*=\s*(\w+)\.(\w+)(?![\w.(])",
                         _mask_strings(sql)):
        a1, c1, a2, c2 = m.groups()
        t1, t2 = alias.get(a1.lower()), alias.get(a2.lower())
        if not t1 or not t2 or t1.lower() == t2.lower():
            continue
        left, right = f"{t1}.{c1}".lower(), f"{t2}.{c2}".lower()
        if ((left, right) in fk_pairs or canon(left) == canon(right)
                or c1.lower() == c2.lower()):
            continue
        path = fk_path(schema, t1, t2)
        hint = (" Chemin correct : " + ", ".join(f"{x} = {y}" for x, y in path) + "."
                if path else "")
        problems.append(f"La jointure {m.group(0)} ne passe par aucune clé étrangère "
                        f"(règle 5).{hint}")
    return problems


# =============================================================================
#  « Le plus / le moins » : ne pas cacher les egalites avec LIMIT 1
# =============================================================================
_SUPERLATIVE = re.compile(r"\b(le|la|les)\s+(plus|moins)\b|\bmaxim|\bminim|\bmeilleur|\bpire",
                          re.I)
_EXPLICIT_N = re.compile(r"\b(top|les|premiers?|premieres?)\s+\d+\b|\b\d+\s+(premiers?|"
                         r"premieres?|meilleurs?)\b", re.I)


def hides_ties(question: str, sql: str) -> bool:
    """Vrai si la question demande « le plus / le moins » et que le SQL coupe avec
    ORDER BY ... LIMIT 1 (une seule ligne, meme s'il y a des ex aequo)."""
    q = norm(question)
    if not _SUPERLATIVE.search(q) or _EXPLICIT_N.search(q):
        return False
    return bool(re.search(r"\border\s+by\b[^;]*\blimit\s+1\s*$", _mask_strings(sql), re.I))


def _allowed_values(col: str, sql: str, schema: DbSchema) -> List[str]:
    """Valeurs possibles de la colonne DANS SA TABLE (retrouvee par l'alias de la requete).
    Une meme colonne peut exister dans plusieurs tables avec des valeurs differentes
    (Limyx : LM_REF_LEGAL_ENTITY.COUNTERPARTY_CODE a 3 valeurs, LM_EXPO_RESULT en a 10 000).
    Sans table certaine, on ne verifie pas (liste vide) : mieux vaut ne rien bloquer."""
    alias = _aliases(sql)
    examples = {k.lower(): v for k, v in schema.examples.items()}
    if "." in col:
        a, c = col.split(".", 1)
        tables = [alias[a.lower()]] if a.lower() in alias else []
    else:
        c = col
        tables = [t for t in set(alias.values())
                  if any(n.lower() == c.lower() for n, _, _ in schema.columns.get(t, []))]
    if not tables:
        return []
    lists = [examples.get(f"{t}.{c}".lower()) for t in tables]
    if any(lst is None for lst in lists):     # une des tables n'a pas de liste fermee
        return []
    return [v for lst in lists for v in lst]


def find_unknown_values(sql: str, schema: DbSchema) -> List[Dict]:
    """Regle 3 : chaque valeur comparee a une colonne avec Examples doit exister dans la liste."""
    pairs: List[Tuple[str, str]] = []
    for m in re.finditer(r"norm\(\s*((?:\w+\.)?\w+)\s*\)\s*(?:=|!=|<>)\s*norm\((" + _STRING
                         + r")\)", sql, flags=re.I):
        pairs.append((m.group(1), m.group(2)))
    for m in re.finditer(r"norm\(\s*((?:\w+\.)?\w+)\s*\)\s+(?:not\s+)?in\s*\(((?:\s*norm\("
                         + _STRING + r"\)\s*,?)+)\)", sql, flags=re.I):
        for v in re.findall(_STRING, m.group(2)):
            pairs.append((m.group(1), v))

    unknown = []
    for col, lit in pairs:
        value = lit[1:-1].replace("''", "'")
        allowed = _allowed_values(col, sql, schema)
        if allowed and norm(value) not in {norm(a) for a in allowed}:
            unknown.append({"colonne": col.split(".")[-1], "valeur": value,
                            "valeurs_possibles": allowed})
    return unknown


# =============================================================================
#  Controles metier sur le SQL (« poste 2 ») : les conventions de la base, VERIFIEES par le
#  code au lieu d'etre seulement ecrites dans le prompt. Chaque controle renvoie
#  (identifiant, message) ; le message est renvoye au modele qui corrige sa requete.
# =============================================================================
def _ref(col: str) -> str:
    """Motif d'une colonne, ecrite seule, prefixee par un alias, ou entouree de norm()."""
    return rf"(?:norm\(\s*)?(?:\w+\.)?{col}\b\)?"


def empty_columns_used(sql: str, schema: DbSchema) -> List[str]:
    """Methode D : colonnes TOUJOURS VIDES lues par la requete (alias.colonne resolu)."""
    alias = _aliases(sql)
    used = []
    for a, col in re.findall(r"(?<![\w.])(\w+)\.(\w+)", _mask_strings(sql)):
        t = alias.get(a.lower())
        if t:
            real = next((x for x in schema.tables if x.lower() == t.lower()), t)
            key = next((k for k in schema.empty_columns if k.lower() == f"{real}.{col}".lower()), None)
            if key and key not in used:
                used.append(key)
    return used


def business_checks(sql: str, schema: DbSchema, db_path,
                    question: str = "") -> List[Tuple[str, str]]:
    if Path(db_path).stem.lower() != "limyx":
        return []
    s = _mask_strings(sql)              # structure sans le contenu des chaines
    low, problems = sql.lower(), []

    # C1 - code d'instrument concatene : = 'TK_LN00001' ne trouve rien
    for m in re.finditer(_ref("INSTRUMENT_CODE") + r"\s*=\s*(?:norm\(\s*)?'([^'|]+)'", sql, re.I):
        problems.append(("C1_CODE_INSTRUMENT",
                         f"INSTRUMENT_CODE est une clé concaténée ('CODE|PORTEFEUILLE|...|DATE') : "
                         f"= '{m.group(1)}' ne trouve rien. Utilise INSTRUMENT_CODE LIKE "
                         f"'{m.group(1)}|%' (avec le séparateur |)."))
        break

    # C2 - EAD brute ou montants couverts sommes sans exclure les lignes GUARANTEE
    sums_gross = re.search(r"sum\s*\(\s*(?:\w+\.)?(gross_ead_amt|collateral_amt|guarantee_out_amt)",
                           s, re.I)
    # deja traite : INSTRUMENT_TYPE_CD (ou LEAF) compare a 'GUARANTEE', ou filtre sur un type /
    # une classe de la taxonomie (= 'LOAN', = 'ON_BALANCE'... exclut deja GUARANTEE)
    type_col = r"(?:instrument_type_cd|instrument_leaf_cd|instrument_type_code|parent_instrument_type_code)"
    handles_guarantee = re.search(type_col + r"\)?\s*(?:<>|!=|not\s+in|=|in)\s*\(?\s*(?:norm\(\s*)?'guarantee'",
                                  low)
    # (OFF_BALANCE et ALL_INSTRUMENT contiennent GUARANTEE dans la taxonomie : ils n'excluent rien)
    type_filter = None
    for m in re.finditer(type_col + r"\)?\s*(?:=\s*(?:norm\(\s*)?'[^']*'|in\s*\([^)]*\))", low):
        if not re.search(r"'(off_balance|all_instrument|guarantee)'", m.group(0)):
            type_filter = m
            break
    if sums_gross and not handles_guarantee and not type_filter:
        problems.append(("C2_DOUBLE_COMPTAGE",
                         f"SUM({sums_gross.group(1).upper()}) compte aussi les lignes "
                         "INSTRUMENT_TYPE_CD = 'GUARANTEE' (double comptage). Pour l'EAD brute et les "
                         "montants couverts, exclus-les : SUM(CASE WHEN INSTRUMENT_TYPE_CD <> "
                         "'GUARANTEE' THEN ... ELSE 0 END). L'EAD nette (EAD_AMT) les garde."))

    # C3 - repartition : un JOIN simple vers un referentiel fait disparaitre le groupe NULL
    if re.search(r"\bgroup\s+by\b", s, re.I):
        alias = _aliases(sql)
        for m in re.finditer(r"(?<!left\s)(?<!left outer\s)\bjoin\s+(\w+)(?:\s+as)?\s+(\w+)\s+on\s+"
                             r"(\w+)\.(\w+)\s*=\s*(\w+)\.(\w+)", s, re.I):
            for a, c in ((m.group(3), m.group(4)), (m.group(5), m.group(6))):
                t = alias.get(a.lower(), "")
                if t.lower() != m.group(1).lower() and \
                        schema.null_pct.get(f"{t.upper()}.{c.upper()}", 0) > 0:
                    problems.append(("C3_GROUPE_NULL",
                                     f"{t}.{c} est vide sur {schema.null_pct[f'{t.upper()}.{c.upper()}']:.0f} % "
                                     f"des lignes : le JOIN vers {m.group(1)} fait disparaître ce groupe "
                                     "de la répartition. Utilise LEFT JOIN et regroupe sur "
                                     f"{t}.{c}."))
                    break
            if problems and problems[-1][0] == "C3_GROUPE_NULL":
                break

    # C4 - conversion inversee : 1 FROM = MID_RT EUR, donc euros -> devise = / MID_RT
    if re.search(r"\*\s*(?:\w+\.)?mid_rt\b|\bmid_rt\s*\*", s, re.I):
        problems.append(("C4_CONVERSION",
                         "Les montants sont en euros et MID_RT donne 1 FROM_CURRENCY_CODE = MID_RT "
                         "EUR : pour exprimer des euros dans la devise FROM_CURRENCY_CODE, DIVISE par "
                         "MID_RT (ne multiplie pas)."))

    # C6 - section NACE par sa lettre : la lettre n'est pas dans les codes portes par les expositions
    if re.search(r"sector_code\)?\s+like\s+(?:norm\(\s*)?'[a-u]%'", low):
        problems.append(("C6_SECTION_NACE",
                         "La lettre de section NACE n'apparaît pas dans les codes de secteur des "
                         "expositions (ce sont des classes comme 10.91) : SECTOR_CODE LIKE 'X%' ne "
                         "trouve pas la section. Remonte l'arbre avec WITH RECURSIVE depuis "
                         "LM_REF_SECTOR (PARENT_SECTOR_CODE) jusqu'au code de section."))

    # C7 - continent : niveau de LM_REF_REGION juste sous WORLD, a atteindre par l'arbre
    if re.search(r"\bcontinent", question, re.I) and "world" not in low and \
            not re.search(r"'(amer|apac|emea|antarctica)'", low):
        problems.append(("C7_CONTINENT",
                         "Un continent est une zone de LM_REF_REGION dont PARENT_REGION_CODE = "
                         "'WORLD'. Le REGION_CODE d'un pays est souvent une sous-région : remonte "
                         "PARENT_REGION_CODE avec WITH RECURSIVE jusqu'à la zone dont le parent est "
                         "'WORLD'."))

    # C8 - arbre parcouru depuis les expositions : chaque ligne est dupliquee a chaque niveau
    rec = re.search(r"\bwith\s+recursive\b(.*?)\bunion\b", s, re.I | re.S)
    if rec and re.search(r"\bfrom\s+lm_expo_result\b|\bjoin\s+lm_expo_result\b", rec.group(1), re.I):
        problems.append(("C8_RECURSION_EXPO",
                         "Ton WITH RECURSIVE part de LM_EXPO_RESULT : chaque ligne d'exposition est "
                         "dupliquée à chaque niveau de l'arbre. Fais partir la récursion du "
                         "référentiel seul (ex. SELECT SECTOR_CODE AS start_code, SECTOR_CODE AS code "
                         "FROM LM_REF_SECTOR UNION ALL ... remonter PARENT_...), puis joins "
                         "LM_EXPO_RESULT une seule fois sur start_code."))

    # C5 - « le plus / le moins » : la mesure du MAX/MIN doit figurer dans le SELECT final
    final = _final_select(s)
    for m in re.finditer(r"(?:\w+\.)?(\w+)\s*(?:=|>=|<=)\s*\(\s*select\s+(?:max|min)\s*\(", s, re.I):
        col = m.group(1)
        if re.search(r"(_key|_dt|_date|_id)$", col, re.I):   # filtre technique, pas une mesure
            continue
        if final is not None and not re.search(r"\b" + re.escape(col) + r"\b", final, re.I):
            problems.append(("C5_MESURE_ABSENTE",
                             f"Tu filtres sur la valeur maximale/minimale de {col}, mais {col} "
                             "n'apparaît pas dans le SELECT final : ajoute-la, c'est la valeur "
                             "qui justifie la réponse."))
            break
    return problems


def _final_select(sql: str) -> Optional[str]:
    """Liste des colonnes du SELECT de plus haut niveau (hors CTE et sous-requetes)."""
    depth, last, low = 0, None, sql.lower()
    for i, ch in enumerate(low):
        if ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
        elif depth == 0 and low.startswith("select", i) and (i == 0 or not low[i - 1].isalnum()):
            last = i
    if last is None:
        return None
    depth = 0
    for j in range(last, len(low)):
        if low[j] == "(":
            depth += 1
        elif low[j] == ")":
            depth -= 1
        elif depth == 0 and re.match(r"\bfrom\b", low[j:]) and not low[j - 1].isalnum():
            return sql[last:j]
    return sql[last:]


# =============================================================================
#  Execution et journalisation
# =============================================================================
def log_query(sql: str, status: str) -> None:
    LOG_FILE.parent.mkdir(parents=True, exist_ok=True)
    clean = " ".join(sql.split())
    with open(LOG_FILE, "a", encoding="utf-8") as f:
        f.write(f"{datetime.now().isoformat(timespec='seconds')} | T2S {status} | {clean}\n")


def run_select(sql: str, db_path: Path = None, allowed_tables=None):
    """Valide puis execute un SELECT en lecture seule. Renvoie (colonnes, lignes).
    Leve ValueError (refus de securite) ou sqlite3.Error (erreur SQL)."""
    ok, msg = validate_sql(sql)
    if not ok:
        log_query(sql, f"REFUSEE ({msg})")
        raise ValueError(msg)
    con = connect(db_path, allowed_tables if allowed_tables is not None else ALLOWED_TABLES)
    # Limite de temps : une requete trop lourde (jointure geante, LIKE sur 92 000 lignes...)
    # bloquait tout le programme. SQLite appelle ce gestionnaire toutes les 10 000
    # instructions ; renvoyer 1 interrompt la requete (sqlite3.OperationalError "interrupted").
    deadline = time.time() + config.SQL_TIMEOUT_S
    con.set_progress_handler(lambda: 1 if time.time() > deadline else 0, 10_000)
    try:
        cur = con.execute(sql)
        cols = [d[0] for d in cur.description]
        rows = cur.fetchmany(MAX_ROWS)
    except sqlite3.Error as e:
        log_query(sql, f"ERREUR ({e})")
        raise
    finally:
        con.close()
    log_query(sql, f"OK ({len(rows)} lignes)")
    return cols, rows


# =============================================================================
#  Appel du modele
# =============================================================================
NUM_CTX = config.NUM_CTX   # taille de contexte donnee au modele (en tokens)


def _think_value(raw: str):
    """config.SQL_THINK -> valeur du champ « think » d'Ollama (None = reglage du modele)."""
    raw = (raw or "").strip().lower()
    if not raw:
        return None
    return {"true": True, "false": False}.get(raw, raw)   # "low" / "medium" / "high" (gpt-oss)


def ask_llm(model: str, messages: list) -> str:
    payload = {"model": model, "messages": messages, "stream": False,
               "options": {"temperature": 0, "num_ctx": NUM_CTX}}
    think = _think_value(config.SQL_THINK)
    if think is not None:
        payload["think"] = think       # raisonnement : false (qwen3) ou low/medium/high (gpt-oss)
    r = requests.post(f"{OLLAMA_URL}/api/chat", json=payload, timeout=300)
    r.raise_for_status()
    text = r.json()["message"]["content"]
    return re.sub(r"<think>.*?</think>", "", text, flags=re.S).strip()


# =============================================================================
#  Boucle principale
# =============================================================================
_schema_cache: Dict[str, DbSchema] = {}


def get_schema(db_path: Path = None) -> DbSchema:
    db_path = Path(db_path or DB_PATH)
    key = f"{db_path}:{db_path.stat().st_mtime if db_path.exists() else 0}"
    if key not in _schema_cache:
        _schema_cache[key] = DbSchema(db_path, allowed_tables=ALLOWED_TABLES)
    return _schema_cache[key]


_linking_cache: Dict[str, tuple] = {}


def get_linking_tools(db_path: Path = None, embed_fn=None):
    """(SchemaLinker, ValueIndex) pour une base : construits une fois, embeddings en cache."""
    try:
        from src.schema_linking import Embedder, SchemaLinker, ValueIndex
    except ImportError:
        from schema_linking import Embedder, SchemaLinker, ValueIndex
    db_path = Path(db_path or DB_PATH)
    key = str(db_path)
    if key not in _linking_cache:
        schema = get_schema(db_path)
        emb = Embedder(OLLAMA_URL, config.EMBED_MODEL, embed_fn=embed_fn,
                       cache_path=None if embed_fn else
                       config.DATA_DIR / "cache" / f"emb_{db_path.stem}.json")
        _linking_cache[key] = (SchemaLinker(schema, emb), ValueIndex(schema))
    return _linking_cache[key]


def solve(question: str, model: str = None, db_path: Path = None,
          with_answer: bool = True, verbose: bool = False,
          llm: Callable[[str, list], str] = None,
          linking: Optional[bool] = None, embed_fn=None) -> Dict:
    """Question -> SQL -> resultat.

    linking : None = automatique (active si la base a >= LINKING_MIN_TABLES tables),
              True / False pour forcer. Avec linking, seules les tables utiles et les
              valeurs trouvees dans la question sont envoyees au modele.

    status : 'ok'             requete executee (rows peut etre vide)
             'precision'      question ambigue : res['lectures'] = questions reformulees
             'refus'          garde d'entree : question refusee, SANS appel au modele
             'hors_livraison' garde d'entree : notion absente de la livraison, SANS appel
             'hors_base'      le modele dit que la base ne peut pas repondre (regle 7)
             'valeur_absente' une valeur demandee n'existe pas dans la base
             'echec'          aucune requete valide apres les corrections
    """
    model = model or SQL_MODEL
    llm = llm or ask_llm
    db_path = Path(db_path or DB_PATH)
    schema = get_schema(db_path)

    def log(*a):
        if verbose:
            print(*a)

    res = {"status": "echec", "question": question, "sql": "", "sql_brut": "",
           "cols": [], "rows": [], "answer": "", "attempts": 0, "erreurs": [],
           "tables_selectionnees": [], "valeurs_trouvees": []}

    # Garde d'entree, AVANT tout appel au modele :
    #   1. mots-cles (guard.py) : refus + notions hors livraison connues
    #   2. sens (semantic_guard.py) : rattrape les synonymes ; sautee si serveur coupe
    #   3. hors domaine (guard.py) en DERNIER : semantic_guard donne une meilleure raison
    #      (« valeur de marche non livree ») qu'un simple « hors sujet »
    verdict = guard.check(question, db_path, domaine=False)
    if not verdict and config.GUARD_SEMANTIC:
        verdict = semantic_guard.check(question, db_path, embed_fn)
    if not verdict:
        verdict = guard.check_domaine(question, db_path)
    if verdict:
        log(f"[Garde] {verdict['status']} ({verdict['regle']}, mot : '{verdict['mot']}')")
        log_query(f"-- {question}", f"{verdict['status'].upper()} ({verdict['regle']})")
        res.update(status=verdict["status"], regle=verdict["regle"], answer=verdict["answer"])
        return res

    # Question ambigue : on demande une precision au lieu de choisir une lecture en silence
    amb = ambiguity.detect(question, db_path, llm=llm,
                           schema_text=schema.to_mschema() if config.AMBIGUITY_LLM else "")
    if amb:
        log(f"[Precision] {amb['regle']} : {amb['question_a_poser']}")
        log_query(f"-- {question}", f"PRECISION ({amb['regle']})")
        res.update(status="precision", regle=amb["regle"], answer=amb["answer"],
                   question_a_poser=amb["question_a_poser"], lectures=amb["lectures"])
        return res
    hors_livraison = guard.prompt_section(db_path)

    use_linking = linking if linking is not None else \
        len(schema.tables) >= config.LINKING_MIN_TABLES
    if use_linking:
        # Le linking a besoin du serveur d'embeddings : s'il ne repond pas, on continue avec
        # le schema complet (mode degrade) au lieu de faire echouer toute la question.
        try:
            linker, value_index = get_linking_tools(db_path, embed_fn)
            hits = value_index.search(question)
            tables = linker.link(question, extra_tables=[h["table"] for h in hits])
        except Exception as e:
            log(f"[Linking] indisponible ({type(e).__name__}) : schema complet")
            use_linking = False
    if use_linking:
        res.update(tables_selectionnees=tables, valeurs_trouvees=hits)
        log(f"[Linking] tables : {tables}")
        for h in hits:
            log(f"[Valeur] {h['table']}.{h['colonne']} = '{h['valeur']}' <- '{h['texte_question']}'")
        prompt = build_prompt(question, schema.to_mschema(tables), values=hits,
                              hors_livraison=hors_livraison, model=model,
                              conventions=conventions_for(db_path))
    else:
        prompt = build_prompt(question, schema.to_mschema(), hors_livraison=hors_livraison,
                              model=model, conventions=conventions_for(db_path))
    res["prompt_tokens_estimes"] = len(prompt) // 3
    messages = [{"role": "user", "content": prompt}]
    values_feedback_done = empty_feedback_done = False
    joins_feedback_done = ties_feedback_done = empty_cols_feedback_done = False
    checks_done = set()

    for attempt in range(MAX_RETRIES + 1):
        raw = llm(model, messages)
        res["attempts"] = attempt + 1
        sql = extract_sql(raw)
        res["sql_brut"] = sql
        log(f"[SQL modele] {sql}")

        def retry(msg: str):
            res["erreurs"].append(msg)
            log(f"[Correction demandee] {msg}")
            messages.extend([{"role": "assistant", "content": raw},
                             {"role": "user", "content": msg}])

        # Regle 7 : question hors base
        if is_hors_base(sql):
            log_query(sql, "HORS_BASE")
            res.update(status="hors_base", sql=sql,
                       answer=guard.explain_hors_base(question, db_path))
            return res

        ok, msg = validate_sql(sql)
        if not ok:
            log_query(sql, f"REFUSEE ({msg})")
            retry(f"Requête refusée : {msg} Corrige-la en respectant les règles.")
            continue

        # Regle 6 : « le plus / le moins » avec LIMIT 1 cache les ex aequo (verifie AVANT
        # d'ajouter le LIMIT de securite, pour ne voir que celui ecrit par le modele)
        if not ties_feedback_done and hides_ties(question, sql):
            ties_feedback_done = True
            retry("ORDER BY ... LIMIT 1 cache les égalités (ex aequo). Renvoie toutes les "
                  "lignes à égalité, par exemple avec HAVING / WHERE ... = (SELECT MAX(...) "
                  "...) ou (SELECT MIN(...) ...), sans LIMIT 1.")
            continue

        sql = enforce_limit(apply_norm(sql, schema.text_columns, schema))
        res["sql"] = sql

        # Regle 5 : jointures seulement via les cles etrangeres
        bad_joins = check_joins(sql, schema)
        if bad_joins and not joins_feedback_done:
            joins_feedback_done = True
            retry(" ".join(bad_joins) + " Corrige les jointures en suivant les "
                  "【Foreign keys】 (ajoute les tables intermédiaires si besoin).")
            continue

        # Methode D : une colonne TOUJOURS VIDE ne peut pas donner de reponse juste
        empty = empty_columns_used(sql, schema)
        if empty:
            if not empty_cols_feedback_done:
                empty_cols_feedback_done = True
                retry(f"Ces colonnes sont TOUJOURS VIDES dans ce snapshot : {', '.join(empty)}. "
                      "N'utilise pas ces colonnes. Si la question en a besoin, réponds "
                      "SELECT 'HORS_BASE' AS erreur;")
                continue
            log_query(sql, f"COLONNE_VIDE ({', '.join(empty)})")
            res.update(status="hors_base", sql=sql,
                       answer="Je ne peux pas répondre : la question a besoin de colonnes qui ne "
                              f"sont pas renseignées dans ce snapshot ({', '.join(empty)}).")
            return res

        # Controles metier (conventions de la base) : chacun n'est demande qu'une fois
        todo = [(cid, msg) for cid, msg in business_checks(sql, schema, db_path, question)
                if cid not in checks_done]
        if todo:
            checks_done.update(cid for cid, _ in todo)
            retry(" ".join(msg for _, msg in todo) + " Corrige la requête.")
            continue

        unknown = find_unknown_values(sql, schema)
        if unknown:
            detail = "; ".join(f"'{u['valeur']}' n'existe pas dans {u['colonne']} "
                               f"(valeurs possibles : {', '.join(u['valeurs_possibles'])})"
                               for u in unknown)
            if not values_feedback_done:
                values_feedback_done = True
                retry(f"{detail}. Choisis une valeur de la liste qui correspond au sens de "
                      "la question. Si aucune ne correspond, réponds SELECT 'HORS_BASE' AS erreur;")
                continue
            log_query(sql, f"VALEUR_ABSENTE ({detail})")
            res.update(status="valeur_absente", valeurs_absentes=unknown,
                       answer="Valeur absente de la base : " + detail + ".")
            return res

        try:
            cols, rows = run_select(sql, db_path)
        except ValueError as e:
            retry(f"Requête refusée : {e} Corrige-la.")
            continue
        except sqlite3.Error as e:
            hint = ""
            if "no such" in str(e) or "not authorized" in str(e):
                hint = " Utilise uniquement les tables et colonnes du schéma, écrites à l'identique."
            elif "interrupted" in str(e):
                hint = (f" La requête a dépassé {config.SQL_TIMEOUT_S} s : simplifie-la (filtre "
                        "avant de joindre, évite les jointures sur LIKE ou sur des fonctions, "
                        "utilise EXISTS ou IN avec une sous-requête).")
            retry(f"Erreur SQLite : {e}.{hint} Corrige la requête.")
            continue

        res.update(status="ok", cols=cols, rows=rows)
        if not rows and not empty_feedback_done and attempt < MAX_RETRIES:
            # Un resultat vide peut etre juste, on laisse au modele une seule verification
            empty_feedback_done = True
            msg = ("Le résultat est vide. Vérifie les tables, les jointures et les valeurs. ")
            if re.search(r"\b(max|min)\s*\(", sql, re.I) and re.search(r"\bgroup\s+by\b", sql, re.I):
                msg += ("Attention : dans ta sous-requête MAX/MIN, le GROUP BY compte aussi le "
                        "groupe où la clé est NULL ; ajoute WHERE <clé> IS NOT NULL dans la "
                        "sous-requête. ")
            retry(msg + "Si la requête est correcte, renvoie-la identique.")
            continue
        break

    if res["status"] != "ok":
        res["answer"] = ("Je n'ai pas réussi à écrire une requête valide. Dernière erreur : "
                         + (res["erreurs"][-1] if res["erreurs"] else "inconnue"))
        return res

    log(f"[SQL execute] {res['sql']}")
    n = len(res["rows"])
    log(f"[Resultat] {res['cols']} -> {n} ligne(s)"
        + (f"  (limite atteinte : {MAX_ROWS}, utilise --limit pour en voir plus)"
           if n >= MAX_ROWS else ""))
    for row in res["rows"][:SHOW_ROWS]:
        log("   ", row)
    if n > SHOW_ROWS:
        log(f"    ... {n - SHOW_ROWS} autre(s) ligne(s) non affichee(s) (option --show)")

    if with_answer:
        res["answer"] = write_answer(question, res, llm, db_name=schema.db_id)
    return res


def write_answer(question: str, res: Dict, llm=None, db_name: str = "") -> str:
    llm = llm or ask_llm
    return llm(ANSWER_MODEL, [
        {"role": "system", "content":
            "Réponds en français, clairement et brièvement. Utilise seulement le résultat "
            "fourni, n'invente aucun chiffre. Si le résultat est vide, dis que l'information "
            "n'existe pas dans la base. "
            f"Cite la source : « base SQL {db_name or 'interrogée'}, table(s) … ». "
            "Ne propose jamais d'exécuter du SQL."},
        {"role": "user", "content":
            f"Question : {question}\nRequête : {res['sql']}\n"
            f"Colonnes : {res['cols']}\nNombre total de lignes : {len(res['rows'])}\n"
            f"Résultat : {res['rows'][:ANSWER_ROWS]}"}])


def set_limits(max_rows: Optional[int] = None, show_rows: Optional[int] = None) -> None:
    """Change les limites pour toute la session (utilise par --limit / --show)."""
    global MAX_ROWS, SHOW_ROWS
    if max_rows:
        if max_rows < 1:
            raise SystemExit("--limit doit etre >= 1")
        MAX_ROWS = max_rows
    if show_rows is not None:
        SHOW_ROWS = max(0, show_rows)


def main():
    sys.stdout.reconfigure(encoding="utf-8")
    p = argparse.ArgumentParser()
    p.add_argument("question", nargs="?", help="Question (sinon mode interactif)")
    p.add_argument("--model", default=SQL_MODEL, help="Modele text-to-SQL")
    p.add_argument("--no-answer", action="store_true", help="Sans reponse en francais")
    p.add_argument("--show-prompt", action="store_true", help="Affiche le prompt envoye")
    p.add_argument("--db", default=str(DB_PATH), help="Base SQLite a interroger")
    p.add_argument("--linking", choices=["auto", "on", "off"], default="auto",
                   help="Schema linking (auto : active pour les grandes bases)")
    p.add_argument("--limit", type=int, default=MAX_ROWS,
                   help=f"Lignes max renvoyees par la base (defaut {MAX_ROWS})")
    p.add_argument("--show", type=int, default=SHOW_ROWS,
                   help=f"Lignes affichees a l'ecran (defaut {SHOW_ROWS})")
    args = p.parse_args()
    set_limits(args.limit, args.show)
    db = Path(args.db)
    linking = {"auto": None, "on": True, "off": False}[args.linking]

    print(f"Modele SQL : {args.model} | Modele reponse : {ANSWER_MODEL} | Base : {db} | "
          f"Limite : {MAX_ROWS} lignes (affichees : {SHOW_ROWS})")
    questions = [args.question] if args.question else iter(
        lambda: input("\nQuestion (vide pour quitter) : ").strip(), "")
    for q in questions:
        r = solve(q, model=args.model, db_path=db, with_answer=not args.no_answer,
                  verbose=True, linking=linking)
        if args.show_prompt and "prompt_tokens_estimes" in r:
            print(f"[Prompt ~{r['prompt_tokens_estimes']} tokens]")
        print(f"[Statut] {r['status']}")
        if r["answer"]:
            print(f"[Reponse] {r['answer']}")
        # Question ambigue : l'analyste choisit une lecture, puis on repond a la question
        # reformulee (complete en elle-meme, aucune memoire de conversation necessaire)
        while r["status"] == "precision" and sys.stdin.isatty():
            choix = input("Votre choix (numéro, ou réponse libre ; vide pour passer) : ").strip()
            if not choix:
                break
            if choix.isdigit() and 1 <= int(choix) <= len(r["lectures"]):
                q2 = r["lectures"][int(choix) - 1]["question"]
            else:                      # reponse en texte libre -> le LLM reecrit la question
                q2 = ambiguity.rewrite(r["question"], r["question_a_poser"], choix, ask_llm)
            print(f"\n[Question reformulee] {q2}")
            r = solve(q2, model=args.model, db_path=db, with_answer=not args.no_answer,
                      verbose=True, linking=linking)
            print(f"[Statut] {r['status']}")
            if r["answer"]:
                print(f"[Reponse] {r['answer']}")


if __name__ == "__main__":
    try:
        main()
    except requests.exceptions.ConnectionError:
        print(f"\n[Erreur] Serveur Ollama injoignable ({OLLAMA_URL}).\n"
              "Le tunnel SSH vers le GPU de SUP'COM est-il ouvert ? Ouvre-le dans un autre "
              "terminal (laisse-le ouvert), puis relance la question.")
        sys.exit(1)
    except KeyboardInterrupt:
        sys.exit(130)
