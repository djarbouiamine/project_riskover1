"""
load_limyx.py - Charge la livraison Limyx (snapshot P20260709001) dans SQLite : db/limyx.db

Entrees (livrees par RisKover, jamais versionnees) :
  - limyx-P20260709001-exposition-csv.zip : 12 CSV + manifest.json (colonnes, types, cles) ;
  - MODELE_BASE.xlsx (optionnel) : descriptions des tables / colonnes -> db/limyx.docs.json,
    lu par mschema.py pour decrire la base au modele.

Regles de la livraison (STRUCTURE_BASE.pdf, section 1) respectees :
  - separateur « ; », UTF-8, en-tete ; champ vide = NULL, "" = chaine vide ;
  - les CODES restent du TEXTE (« 01 », « 87.20 », « 10.91 » ne deviennent pas des nombres) :
    seules les colonnes int / bigint / decimal du manifest sont converties ;
  - cle primaire du manifest ;
  - la base n'a AUCUNE cle etrangere physique : les liens logiques valides de MODELE_BASE.xlsx
    (onglet Liens, statut « resolu ») sont declares ici en FOREIGN KEY, pour que le
    text-to-SQL connaisse les jointures autorisees (check_joins / fk_path).
    Exclus volontairement : les colonnes vides, LM_REF_LEGAL_ENTITY.COUNTERPARTY_CODE
    (0 % resolu) et EXPO_ID (regle 2.3 : renumerote a chaque calcul -> on joint par la cle
    d'instrument INSTRUMENT_TYPE_CD + INSTRUMENT_CODE).

Usage (depuis rag_bancaire) :
    python src/load_limyx.py
    python src/load_limyx.py --zip chemin/vers/archive.zip --xlsx chemin/vers/MODELE_BASE.xlsx
"""
import argparse
import csv
import io
import json
import sqlite3
import sys
import time
import zipfile
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent
if str(BASE_DIR) not in sys.path:
    sys.path.insert(0, str(BASE_DIR))
import config

DELIVERY = BASE_DIR.parent / "livraison-P20260709001-exposition" / "livraison-P20260709001-exposition"
DEFAULT_ZIP = DELIVERY / "limyx-P20260709001-exposition-csv.zip"
DEFAULT_XLSX = DELIVERY / "MODELE_BASE.xlsx"

# Liens logiques declares en cles etrangeres : (table, colonnes, table cible, colonnes cible)
FOREIGN_KEYS = [
    # Moteur d'exposition -> referentiel
    ("LM_EXPO_RESULT", ["COUNTERPARTY_CODE"], "LM_REF_COUNTERPARTY", ["COUNTERPARTY_CODE"]),
    ("LM_EXPO_RESULT", ["RISK_COUNTRY_CODE"], "LM_REF_COUNTRY", ["COUNTRY_CODE"]),
    ("LM_EXPO_RESULT", ["REGION_CODE"], "LM_REF_REGION", ["REGION_CODE"]),
    ("LM_EXPO_RESULT", ["SECTOR_CODE"], "LM_REF_SECTOR", ["SECTOR_CODE"]),
    ("LM_EXPO_RESULT", ["CURRENCY_CODE"], "LM_REF_CURRENCY", ["CURRENCY_CODE"]),
    ("LM_EXPO_RESULT", ["INSTRUMENT_TYPE_CD"], "LM_REF_INSTRUMENT_TYPE", ["INSTRUMENT_TYPE_CODE"]),
    ("LM_EXPO_RESULT", ["INSTRUMENT_LEAF_CD"], "LM_REF_INSTRUMENT_TYPE", ["INSTRUMENT_TYPE_CODE"]),
    ("LM_EXPO_RESULT", ["LEGAL_ENTITY_CODE"], "LM_REF_LEGAL_ENTITY", ["LEGAL_ENTITY_CODE"]),
    ("LM_EXPO_RESULT", ["SOURCE_LEGAL_ENTITY_CODE"], "LM_REF_LEGAL_ENTITY", ["LEGAL_ENTITY_CODE"]),
    # Allocation des suretes / garanties -> exposition (cle d'instrument, regle 2.2) et contreparties
    ("LM_EXPO_CRM_ALLOCATION", ["INSTRUMENT_TYPE_CD", "INSTRUMENT_CODE"], "LM_EXPO_RESULT",
     ["INSTRUMENT_TYPE_CD", "INSTRUMENT_CODE"]),
    ("LM_EXPO_CRM_ALLOCATION", ["COUNTERPARTY_CODE"], "LM_REF_COUNTERPARTY", ["COUNTERPARTY_CODE"]),
    ("LM_EXPO_CRM_ALLOCATION", ["GUARANTOR_CPTY_CODE"], "LM_REF_COUNTERPARTY", ["COUNTERPARTY_CODE"]),
    ("LM_EXPO_CRM_ALLOCATION", ["LEGAL_ENTITY_CODE"], "LM_REF_LEGAL_ENTITY", ["LEGAL_ENTITY_CODE"]),
    # Referentiel
    ("LM_REF_COUNTERPARTY", ["COUNTERPARTY_TYPE_CD"], "LM_REF_COUNTERPARTY_TYPE", ["COUNTERPARTY_TYPE_CD"]),
    ("LM_REF_COUNTERPARTY", ["COUNTRY_CODE"], "LM_REF_COUNTRY", ["COUNTRY_CODE"]),
    ("LM_REF_COUNTERPARTY", ["SECTOR_CODE"], "LM_REF_SECTOR", ["SECTOR_CODE"]),
    ("LM_REF_COUNTERPARTY_LINK", ["SOURCE_CPTY_CODE"], "LM_REF_COUNTERPARTY", ["COUNTERPARTY_CODE"]),
    ("LM_REF_COUNTERPARTY_LINK", ["TARGET_CPTY_CODE"], "LM_REF_COUNTERPARTY", ["COUNTERPARTY_CODE"]),
    ("LM_REF_COUNTRY", ["REGION_CODE"], "LM_REF_REGION", ["REGION_CODE"]),
    # Arbres (une colonne parent dans la table elle-meme)
    ("LM_REF_SECTOR", ["PARENT_SECTOR_CODE"], "LM_REF_SECTOR", ["SECTOR_CODE"]),
    ("LM_REF_REGION", ["PARENT_REGION_CODE"], "LM_REF_REGION", ["REGION_CODE"]),
    ("LM_REF_INSTRUMENT_TYPE", ["PARENT_INSTRUMENT_TYPE_CODE"], "LM_REF_INSTRUMENT_TYPE",
     ["INSTRUMENT_TYPE_CODE"]),
    ("LM_REF_LEGAL_ENTITY", ["PARENT_LEGAL_ENTITY_CODE"], "LM_REF_LEGAL_ENTITY", ["LEGAL_ENTITY_CODE"]),
    # Donnees de marche
    ("LM_MKT_FX_RATE", ["FROM_CURRENCY_CODE"], "LM_REF_CURRENCY", ["CURRENCY_CODE"]),
    ("LM_MKT_FX_RATE", ["TO_CURRENCY_CODE"], "LM_REF_CURRENCY", ["CURRENCY_CODE"]),
]

# Index sur les colonnes de jointure / filtre les plus utilisees
INDEXES = [
    ("LM_EXPO_RESULT", ["INSTRUMENT_TYPE_CD", "INSTRUMENT_CODE"]),
    ("LM_EXPO_RESULT", ["COUNTERPARTY_CODE"]),
    ("LM_EXPO_RESULT", ["SECTOR_CODE"]),
    ("LM_EXPO_RESULT", ["RISK_COUNTRY_CODE"]),
    ("LM_EXPO_CRM_ALLOCATION", ["INSTRUMENT_TYPE_CD", "INSTRUMENT_CODE"]),
    ("LM_EXPO_CRM_ALLOCATION", ["COUNTERPARTY_CODE"]),
    ("LM_REF_COUNTERPARTY_LINK", ["TARGET_CPTY_CODE"]),
    # 30/11/2026 : sous-requetes et arbres de groupes (requetes coupees a 30 s sans eux)
    ("LM_REF_COUNTERPARTY_LINK", ["SOURCE_CPTY_CODE"]),
    ("LM_EXPO_CRM_ALLOCATION", ["CRM_TYPE_CD"]),
    ("LM_EXPO_CRM_ALLOCATION", ["GUARANTOR_CPTY_CODE"]),
    ("LM_EXPO_CRM_ALLOCATION", ["CRM_CODE"]),
    ("LM_EXPO_RESULT", ["CURRENCY_CODE"]),
    ("LM_REF_COUNTERPARTY", ["COUNTRY_CODE"]),
]


def sqlite_type(sql_server_type: str) -> str:
    """Type SQL Server du manifest -> affinite SQLite. Tout ce qui n'est pas un nombre reste TEXT."""
    t = sql_server_type.lower()
    if t.startswith(("int", "bigint", "smallint", "tinyint", "bit")):
        return "INTEGER"
    if t.startswith(("decimal", "numeric", "float", "real", "money")):
        return "REAL"
    return "TEXT"                    # char, varchar, nvarchar, date, datetime2...


def converter(sqlite_t: str):
    if sqlite_t == "INTEGER":
        return int
    if sqlite_t == "REAL":
        return float
    return None


def create_table(con: sqlite3.Connection, t: dict) -> None:
    cols = [f'    "{c["name"]}" {sqlite_type(c["type"])}{"" if c["nullable"] else " NOT NULL"}'
            for c in t["columns"]]
    cols.append("    PRIMARY KEY (" + ", ".join(f'"{k}"' for k in t["primary_key"]) + ")")
    for table, src, target, dst in FOREIGN_KEYS:
        if table == t["table"]:
            cols.append(f'    FOREIGN KEY ({", ".join(src)}) REFERENCES "{target}" ({", ".join(dst)})')
    con.execute(f'CREATE TABLE "{t["table"]}" (\n' + ",\n".join(cols) + "\n)")


def load_table(con: sqlite3.Connection, z: zipfile.ZipFile, root: str, t: dict) -> int:
    convs = [converter(sqlite_type(c["type"])) for c in t["columns"]]
    names = [c["name"] for c in t["columns"]]
    with z.open(f"{root}/{t['file']}") as raw:
        # QUOTE_NOTNULL : un champ vide NON quote est lu comme None (= NULL),
        # un champ "" quote reste une chaine vide (format du manifest)
        reader = csv.reader(io.TextIOWrapper(raw, encoding="utf-8", newline=""),
                            delimiter=";", quoting=csv.QUOTE_NOTNULL)
        header = next(reader)
        if header != names:
            raise SystemExit(f"{t['table']} : colonnes du CSV differentes du manifest")
        rows = ([None if v is None else f(v) if f else v for v, f in zip(row, convs)]
                for row in reader)
        ph = ", ".join("?" * len(names))
        cur = con.executemany(f'INSERT INTO "{t["table"]}" VALUES ({ph})', rows)
    return cur.rowcount


EXTRA_COLUMN_DOCS = {
    "LM_MKT_FX_RATE.MID_RT": "Exchange rate value (mid): 1 FROM_CURRENCY_CODE = MID_RT TO_CURRENCY_CODE. "
                             "Select it whenever the question asks for the rate.",
    "LM_MKT_FX_RATE.FROM_CURRENCY_CODE": "Source currency of the rate.",
    "LM_MKT_FX_RATE.TO_CURRENCY_CODE": "Target currency of the rate.",
    # ---- Phase 1 (30/11/2026) : faits verifies dans la base, completes a la description ----
    "LM_EXPO_RESULT.INSTRUMENT_TYPE_CD":
        "GUARANTEE rows are not instruments: they carry the exposure transferred to a "
        "guarantor (COUNTERPARTY_CODE = the guarantor); the same amount is also in the "
        "guaranteed obligor's own row as GUARANTEE_OUT_AMT.",
    "LM_EXPO_RESULT.INSTRUMENT_CODE":
        "Concatenated key 'deal|portfolio|date'; one deal can be split into several rows "
        "(TK_LN00001_c001, TK_LN00001_c002...). GUARANTEE rows: 'GUARANTEE|guarantor|obligor'.",
    "LM_EXPO_RESULT.COUNTERPARTY_CODE": "On GUARANTEE rows, this is the guarantor.",
    "LM_EXPO_RESULT.RISK_COUNTRY_CODE":
        "Not the residence country: residence is LM_REF_COUNTERPARTY.COUNTRY_CODE.",
    "LM_REF_COUNTERPARTY.COUNTRY_CODE": "Country of residence of the counterparty.",
    "LM_REF_COUNTERPARTY.SECTOR_CODE": "NACE class of the counterparty (LM_REF_SECTOR).",
    "LM_REF_SECTOR.SECTOR_CODE":
        "NACE code: section letter (A, C...), division '10', group '10.9', class '10.91'.",
    "LM_REF_SECTOR.SECTOR_LEVEL_NB": "NULL = section (top), 1 = division, 2 = group, 3 = class.",
    "LM_REF_SECTOR.PARENT_SECTOR_CODE":
        "Parent node: class -> group -> division -> section (NULL for a section).",
    "LM_REF_SECTOR.SECTOR_NAME": "English NACE label.",
    "LM_REF_COUNTRY.REGION_CODE":
        "Sub-region of the country in LM_REF_REGION (a few territories point directly to a "
        "continent-level area, e.g. AQ -> ANTARCTICA).",
    "LM_REF_REGION.PARENT_REGION_CODE":
        "Parent area: WORLD > AMER / EMEA / APAC / ANTARCTICA > sub-regions (WEU, NA...).",
    "LM_REF_INSTRUMENT_TYPE.PARENT_INSTRUMENT_TYPE_CODE":
        "Parent type: ALL_INSTRUMENT > ON_BALANCE / OFF_BALANCE > types > sub-types.",
    "LM_REF_COUNTERPARTY_LINK.SOURCE_CPTY_CODE": "Parent company (mother) of the link.",
    "LM_REF_COUNTERPARTY_LINK.TARGET_CPTY_CODE": "Child company (subsidiary) of the link.",
    "LM_REF_LEGAL_ENTITY.PARENT_LEGAL_ENTITY_CODE": "Parent legal entity in the bank's group.",
}


def build_docs(xlsx: Path, out: Path) -> int:
    """MODELE_BASE.xlsx -> limyx.docs.json (descriptions lues par mschema.py)."""
    try:
        import openpyxl
    except ImportError:
        print("   (openpyxl absent : pas de descriptions ; pip install openpyxl)")
        return 0
    wb = openpyxl.load_workbook(xlsx, read_only=True, data_only=True)
    tables, columns = {}, {}
    rows = list(wb["Tables"].iter_rows(values_only=True))
    h = rows[0]
    for r in rows[1:]:
        d = dict(zip(h, r))
        if d.get("Table"):
            tables[d["Table"]] = d.get("Rôle") or ""
    rows = list(wb["Colonnes"].iter_rows(values_only=True))
    h = rows[0]
    desc_col = next(c for c in h if c and c.startswith("Description"))
    for r in rows[1:]:
        d = dict(zip(h, r))
        if d.get("Table") and d.get("Colonne") and d.get(desc_col):
            columns[f"{d['Table']}.{d['Colonne']}"] = str(d[desc_col]).strip()
    # Colonnes sans description dans MODELE_BASE.xlsx, ou description a completer
    for k, v in EXTRA_COLUMN_DOCS.items():
        if not columns.get(k):
            columns[k] = v
        elif v not in columns[k]:
            columns[k] = f"{columns[k].rstrip()} {v}"
    out.write_text(json.dumps({"tables": tables, "columns": columns}, ensure_ascii=False,
                              indent=1), encoding="utf-8")
    return len(columns)


def main():
    sys.stdout.reconfigure(encoding="utf-8")
    p = argparse.ArgumentParser()
    p.add_argument("--zip", default=str(DEFAULT_ZIP))
    p.add_argument("--xlsx", default=str(DEFAULT_XLSX))
    p.add_argument("--db", default=str(config.RISKOVER_DB_PATH))
    args = p.parse_args()

    db = Path(args.db)
    db.parent.mkdir(parents=True, exist_ok=True)
    if db.exists():
        db.unlink()
    t0 = time.time()
    z = zipfile.ZipFile(args.zip)
    manifest_path = next(n for n in z.namelist() if n.endswith("manifest.json"))
    root = manifest_path.rsplit("/", 1)[0]
    manifest = json.loads(z.read(manifest_path).decode("utf-8"))

    con = sqlite3.connect(db)
    total = 0
    for t in manifest["tables"]:
        create_table(con, t)
        n = load_table(con, z, root, t)
        total += n
        statut = "OK" if n == t["rows"] else f"ECART (manifest : {t['rows']})"
        print(f"   {t['table']:<28} {n:>7} lignes  {statut}")
        if n != t["rows"]:
            raise SystemExit("Arret : nombre de lignes different du manifest")
    for table, cols in INDEXES:
        con.execute(f'CREATE INDEX "ix_{table}_{"_".join(cols)}" ON "{table}" ({", ".join(cols)})')
    con.execute("ANALYZE")          # statistiques : SQLite choisit mieux ses index
    con.commit()

    # Verification des liens declares : part des valeurs renseignees qui trouvent leur cible
    print("\nCles etrangeres declarees (liens logiques) :")
    for table, src, target, dst in FOREIGN_KEYS:
        on = " AND ".join(f't."{s}" = c."{d}"' for s, d in zip(src, dst))
        filled, ok = con.execute(
            f'SELECT COUNT(*), SUM(EXISTS (SELECT 1 FROM "{target}" c WHERE {on})) '
            f'FROM "{table}" t WHERE t."{src[0]}" IS NOT NULL').fetchone()
        pct = f"{100 * (ok or 0) / filled:.0f} %" if filled else "vide"
        print(f"   {table}.{'+'.join(src)} -> {target} : {pct} ({ok or 0}/{filled})")
    con.close()

    n_docs = build_docs(Path(args.xlsx), db.with_suffix(".docs.json")) if Path(args.xlsx).exists() else 0
    print(f"\n{len(manifest['tables'])} tables, {total} lignes -> {db} "
          f"({db.stat().st_size / 1e6:.0f} Mo, {time.time() - t0:.0f} s)")
    if n_docs:
        print(f"{n_docs} descriptions de colonnes -> {db.with_suffix('.docs.json')}")


if __name__ == "__main__":
    main()
