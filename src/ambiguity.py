"""
ambiguity.py - Detecte les questions AMBIGUES et propose une precision, AVANT d'ecrire le SQL.

Une question est ambigue si plusieurs lectures raisonnables donnent des chiffres differents
(QUESTIONS_NL_SQL.pdf, A01-A08). Repondre directement = un « faux silencieux » une fois sur
deux. Le bon comportement : demander une precision en proposant les lectures possibles.

Deux couches :

  1. REGLES (glossaire Limyx + verification en base) : rapides, sures, sans modele.
     Une regle = des declencheurs, des mots qui « levent » l'ambiguite, une question a poser
     et des lectures (questions reformulees SANS ambiguite). Certaines regles consultent la
     base : « TK_CP02415 » n'est ambigu que si c'est une tete de groupe.

  2. LLM (facultatif, config.AMBIGUITY_LLM) : le prompt de type AmbiSQL, pour les ambiguites
     que les regles ne connaissent pas. Il recoit les CONVENTIONS de la banque pour ne pas
     signaler ce qui est deja tranche (ex. un classement « les plus exposees » = EAD nette).
     A mesurer avec bench_text2sql.py : un LLM a tendance a voir de l'ambiguite partout.

La question reformulee est complete en elle-meme : apres le choix de l'utilisateur, on la
renvoie a solve() telle quelle, sans memoire de conversation.

Usage direct :
    python src/ambiguity.py "Quelle est notre exposition sur la France ?"
    python src/ambiguity.py --llm "Quelle est l'exposition par region ?"
"""
import json
import re
import sqlite3
import sys
from pathlib import Path
from typing import Callable, Dict, List, Optional

BASE_DIR = Path(__file__).resolve().parent.parent
if str(BASE_DIR) not in sys.path:
    sys.path.insert(0, str(BASE_DIR))

import config
try:
    from src.guard import norm
except ImportError:
    from guard import norm

SNAPSHOT = "P20260709001"

# Noms francais des pays les plus cites (les noms de la base sont en anglais)
PAYS_FR = {"france": "France", "allemagne": "Germany", "espagne": "Spain", "italie": "Italy",
           "royaume-uni": "United Kingdom of Great Britain and Northern Ireland",
           "etats-unis": "United States of America", "tunisie": "Tunisia", "maroc": "Morocco",
           "algerie": "Algeria", "belgique": "Belgium", "suisse": "Switzerland",
           "chine": "China", "japon": "Japan", "inde": "India", "bresil": "Brazil",
           "pays-bas": "Netherlands", "portugal": "Portugal", "canada": "Canada",
           "luxembourg": "Luxembourg", "irlande": "Ireland", "grece": "Greece"}

DEVISES = {"dollar": ("USD", "dollars"), "usd": ("USD", "dollars"),
           "livre": ("GBP", "livres sterling"), "gbp": ("GBP", "livres sterling")}


# =============================================================================
#  Couche 1 : regles (glossaire Limyx). Ordre = du plus precis au plus general ;
#  une seule regle repond (une seule precision a la fois).
# =============================================================================
RULES = [
    {"id": "BILAN",
     "declencheurs": [r"\bau bilan\b", r"\bexposition (de|du) bilan\b"],
     "leve": [r"taxonomie", r"\bclasse", r"composante", r"on_balance", r"part tiree"],
     "precision": "Parlez-vous de la part au bilan de chaque opération (part tirée des lignes "
                  "de crédit comprise), ou des instruments classés au bilan (prêts, titres, comptes) ?",
     "lectures": [
         ("Composante de bilan de chaque opération",
          "Quel est le montant total des composantes de bilan (ON_BALANCE_AMT) des opérations, "
          "hors lignes de transfert de garantie ?"),
         ("Instruments classés au bilan par la taxonomie",
          "Quelle est l'exposition brute des instruments que la taxonomie classe au bilan (ON_BALANCE) ?")]},
    {"id": "DEVISE",
     "declencheurs": [r"\ben (dollars?|usd|livres?( sterling)?|gbp)\b"],
     # Un pourcentage, une part ou un nombre ne dependent pas de la devise d'expression :
     # seule reste la lecture « operations libellees en ... », il n'y a rien a demander.
     "leve": [r"libell", r"d'origine", r"exprim", r"converti", r"\bpourcentage\b",
              r"\bproportion\b", r"\bratio\b", r"\bpart (de|du|des|d')", r"\bcombien\b",
              r"\bnombre d"],
     "precision": "Parlez-vous des expositions libellées en {devise_nom}, ou de l'exposition "
                  "totale ? Le montant doit-il être exprimé en euros (devise de restitution) ou "
                  "converti en {devise_nom} ?",
     "lectures": [
         ("Opérations libellées en {devise_nom}, montant en euros",
          "Quelle est l'exposition nette sur les opérations libellées en {devise_nom}, exprimée en euros ?"),
         ("Opérations libellées en {devise_nom}, montant converti",
          "Quelle est l'exposition nette sur les opérations libellées en {devise_nom}, exprimée en {devise_nom} ?"),
         ("Tout le portefeuille, converti en {devise_nom}",
          "Quelle est l'exposition nette totale du portefeuille, convertie en {devise_nom} ?")]},
    {"id": "AGROALIMENTAIRE",
     "declencheurs": [r"agro-?alimentaire", r"agro-?industri"],
     "leve": [r"\bnace 10\b", r"division (nace )?10\b", r"divisions? (nace )?10 et 11", r"boissons"],
     "precision": "Par « agroalimentaire », entendez-vous la division NACE 10 (produits "
                  "alimentaires) seule, ou aussi la division 11 (boissons) ?",
     "lectures": [
         ("Division NACE 10 seule",
          "Quelle est l'exposition nette sur la division NACE 10 (fabrication de produits "
          "alimentaires), tous niveaux compris ?"),
         ("Divisions NACE 10 et 11",
          "Quelle est l'exposition nette sur les divisions NACE 10 et 11 (produits alimentaires "
          "et boissons), tous niveaux compris ?")]},
    {"id": "NOM_CONTREPARTIE",
     "declencheurs": ["<NUMERO>"],               # « la contrepartie 12 »
     "leve": [],
     "condition": "plusieurs_candidats",
     "precision": "Plusieurs contreparties correspondent à « {numero} » ({candidats}…) : "
                  "laquelle visez-vous, par son code ou son nom exact ?",
     "lectures": [
         ("La contrepartie au nom exact ({code_exact})",
          "Quelle est l'exposition nette sur la contrepartie {code_exact} ?"),
         ("Toutes les contreparties dont le nom contient « {numero} »",
          "Quelle est l'exposition nette cumulée de toutes les contreparties dont le nom "
          "contient « {numero} » ?")]},
    {"id": "GROUPE",
     "declencheurs": ["<CODE_CPTY>"],
     "leve": [r"\bseule?\b", r"sans (ses )?filiales", r"\bgroupe\b", r"consolid", r"filiales? comprises?"],
     "condition": "tete_de_groupe",
     "precision": "{code} est la tête d'un groupe de {n} contreparties exposées : voulez-vous la "
                  "contrepartie seule, ou le groupe consolidé ?",
     "lectures": [
         ("La contrepartie seule",
          "Quelle est l'exposition nette sur la seule contrepartie {code}, sans ses filiales ?"),
         ("Le groupe consolidé",
          "Quelle est l'exposition nette consolidée du groupe dont {code} est la tête, toutes "
          "filiales comprises ?")]},
    {"id": "PAYS",
     "declencheurs": ["<PAYS>", r"\bpar pays\b"],
     "leve": [r"pays de risque", r"\bresid", r"pays de residence", r"\brisk_country"],
     "precision": "Par pays de risque de l'exposition, ou par pays de résidence de la contrepartie ?",
     "lectures": [
         ("Pays de risque de l'exposition (lecture par défaut des limites pays)",
          "Quelle est l'exposition nette dont le pays de risque est {pays} ?"),
         ("Pays de résidence de la contrepartie",
          "Quelle est l'exposition nette sur les contreparties résidentes en {pays} ?")],
     "lectures_par_pays": [
         ("Pays de risque de l'exposition (lecture par défaut des limites pays)",
          "Quelle est l'exposition nette par pays de risque ?"),
         ("Pays de résidence de la contrepartie",
          "Quelle est l'exposition nette par pays de résidence des contreparties ?")]},
    {"id": "EXPOSITION_TOTALE",
     "declencheurs": [r"\bexposition (totale|globale|du portefeuille)\b",
                      r"\bmontant (total )?de (notre |l')exposition\b"],
     "leve": [r"\bbrute", r"\bnette", r"\bavant\b", r"\bapres\b", r"attenu", r"garants? compris"],
     "precision": "Voulez-vous l'exposition brute (avant sûretés et garanties) ou nette (après) ? "
                  "Dans l'exposition nette, faut-il compter le risque reporté sur les garants ?",
     "lectures": [
         ("Brute, avant sûretés et garanties",
          "Quelle est l'exposition brute du portefeuille, avant sûretés et garanties ?"),
         ("Nette des débiteurs, sans le risque reporté sur les garants",
          "Quelle est l'exposition nette des débiteurs, après déduction des sûretés et des "
          "garanties, sans compter le risque reporté sur les garants ?"),
         ("Nette du portefeuille, risque reporté sur les garants compris (écrans de l'application)",
          "Quelle est l'exposition nette du portefeuille après atténuation, risque reporté sur "
          "les garants compris ?")]},
]


# =============================================================================
#  Entites et verifications en base
# =============================================================================
_country_cache: Dict[str, List] = {}


def _countries(con, key: str) -> List:
    """[(regex, nom affiche, code ISO)] : alias francais d'abord, puis noms anglais de la base."""
    if key not in _country_cache:
        codes = {name: code for code, name in
                 con.execute("SELECT COUNTRY_CODE, COUNTRY_NAME FROM LM_REF_COUNTRY")}
        out = [(re.compile(rf"\b{re.escape(fr)}\b"), fr.title(), codes[en])
               for fr, en in PAYS_FR.items() if en in codes]
        for name, code in codes.items():
            short = norm(name.split("(")[0].split(",")[0])
            if len(short) >= 4:
                out.append((re.compile(rf"\b{re.escape(short)}\b"), name, code))
        _country_cache[key] = out
    return _country_cache[key]


def extract_entities(q: str, con, key: str) -> Dict:
    ent: Dict = {}
    m = re.search(r"\btk_cp\d{5}\b", q)
    if m:
        ent["code"] = m.group(0).upper()
    m = re.search(r"\bcontrepartie (?:n[°o]?\s*)?(\d+)\b", q)
    if m:
        ent["numero"] = m.group(1)
    for rx, name, code in _countries(con, key):
        if rx.search(q):
            ent["pays"] = f"{name} ({code})"
            break
    m = re.search(r"\ben (dollars?|usd|livres?|gbp)\b", q)
    if m:
        ent["devise"], ent["devise_nom"] = DEVISES[m.group(1).rstrip("s")]
    return ent


def tete_de_groupe(con, ent) -> Optional[Dict]:
    """TK_CPxxxxx n'est ambigu que s'il a des filiales exposees (regle 2.6)."""
    if "code" not in ent:
        return None
    n = con.execute(f"""
        WITH RECURSIVE arbre(cpty) AS (
          SELECT ?
          UNION ALL
          SELECT l.TARGET_CPTY_CODE FROM arbre a
            JOIN LM_REF_COUNTERPARTY_LINK l ON l.SOURCE_CPTY_CODE = a.cpty
           WHERE l.SNAPSHOT_KEY = '{SNAPSHOT}' AND l.IS_ACTIVE_FLAG = 1
             AND l.LINK_END_DT IS NULL AND l.LINK_TYPE_CD IN ('CONTROL', 'GROUP'))
        SELECT COUNT(DISTINCT r.COUNTERPARTY_CODE)
          FROM LM_EXPO_RESULT r JOIN arbre a ON a.cpty = r.COUNTERPARTY_CODE
         WHERE r.SNAPSHOT_KEY = '{SNAPSHOT}'""", (ent["code"],)).fetchone()[0]
    return {"n": n} if n > 1 else None


def plusieurs_candidats(con, ent) -> Optional[Dict]:
    """« la contrepartie 12 » : cherche les candidats EN BASE (les noms ne vont jamais au modele)."""
    if "numero" not in ent:
        return None
    n = ent["numero"]
    rows = con.execute("SELECT COUNTERPARTY_CODE, COUNTERPARTY_NAME FROM LM_REF_COUNTERPARTY "
                       "WHERE SNAPSHOT_KEY = ? AND COUNTERPARTY_NAME LIKE '%' || ? || '%' "
                       "ORDER BY LENGTH(COUNTERPARTY_NAME), COUNTERPARTY_NAME",
                       (SNAPSHOT, n)).fetchall()
    if len(rows) <= 1:
        return None
    exact = next((c for c, name in rows if re.search(rf"\b{n}$", name)), rows[0][0])
    return {"code_exact": exact, "candidats": ", ".join(name for _, name in rows[:4])}


CONDITIONS = {"tete_de_groupe": tete_de_groupe, "plusieurs_candidats": plusieurs_candidats}


def _triggered(rule: Dict, q: str, ent: Dict) -> bool:
    for d in rule["declencheurs"]:
        if d == "<PAYS>" and "pays" in ent:
            return True
        if d == "<CODE_CPTY>" and "code" in ent:
            return True
        if d == "<NUMERO>" and "numero" in ent:
            return True
        if not d.startswith("<") and re.search(d, q):
            return True
    return False


def detect_rules(question: str, db_path) -> Optional[Dict]:
    if Path(db_path).stem.lower() != "limyx":
        return None
    q = norm(question)
    con = sqlite3.connect(f"file:{Path(db_path).as_posix()}?mode=ro", uri=True)
    try:
        ent = extract_entities(q, con, str(db_path))
        for rule in RULES:
            if not _triggered(rule, q, ent):
                continue
            if any(re.search(m, q) for m in rule["leve"]):
                continue                                   # deja precise par l'utilisateur
            vals = dict(ent)
            if rule.get("condition"):
                extra = CONDITIONS[rule["condition"]](con, ent)
                if extra is None:
                    continue                               # la base dit : pas ambigu ici
                vals.update(extra)
            lectures = rule["lectures"]
            if rule["id"] == "PAYS" and "pays" not in ent:
                lectures = rule["lectures_par_pays"]
            try:
                return {"regle": rule["id"], "question_a_poser": rule["precision"].format(**vals),
                        "lectures": [{"label": l.format(**vals), "question": r.format(**vals)}
                                     for l, r in lectures]}
            except KeyError:                               # entite manquante pour le gabarit
                continue
    finally:
        con.close()
    return None


# =============================================================================
#  Couche 2 : detecteur LLM (prompt de type AmbiSQL), facultatif
# =============================================================================
CONVENTIONS = """\
- Un classement (« les plus exposé(e)s », « top 10 ») sans autre précision se fait sur l'exposition NETTE (EAD_AMT).
- « Exposition nette par X » ou « exposition brute » : la mesure est précisée, ce n'est PAS ambigu.
- Tous les montants sont en euros (REPORTING_CCY = EUR) ; « devise d'origine » = CURRENCY_CODE.
- « pays de risque » = RISK_COUNTRY_CODE ; « pays de résidence » = LM_REF_COUNTERPARTY.COUNTRY_CODE.
- Le snapshot est unique (P20260709001) : la période n'est jamais ambiguë.
- Un code exact (TK_CP00012, TK_LN00001) désigne une seule entité.
- Une question qui demande une notion ABSENTE de la base n'est pas ambiguë : ne la signale pas."""

LLM_PROMPT = """Tu es un détecteur d'ambiguïté pour un système Text-to-SQL bancaire.
Une expression est AMBIGUË si elle peut mener à PLUSIEURS requêtes SQL qui donnent des
RÉSULTATS DIFFÉRENTS. Ne signale rien qui soit tranché par les conventions ci-dessous.
Dans le doute, réponds [] : demander une précision inutile est aussi une erreur.

Types d'ambiguïté :
Liés à la base :
- schema_reference : l'expression peut correspondre à plusieurs tables / colonnes
- value_reference : l'expression peut ne pas correspondre exactement aux valeurs stockées
- missing_sql_keyword : le tri, le regroupement, le filtre ou la limite ne sont pas clairs
Liés au raisonnement :
- knowledge_source : on ne sait pas si la réponse vient de la base ou de connaissances générales
- missing_context : une information nécessaire au raisonnement manque
- conflicting_knowledge : la question suppose quelque chose de faux ou de contraire aux données
- temporal_spatial_scope : la période ou le niveau géographique n'est pas clair

Conventions de la banque (déjà tranchées, donc PAS ambiguës) :
{conventions}

Exemple :
Question : « Quel est le client le plus ancien ? »
Sortie : [{{"phrase": "le plus ancien", "type": "schema_reference",
          "raison": "peut viser l'âge du client ou sa date d'entrée en relation",
          "question_a_poser": "Le plus ancien par l'âge ou par la date d'entrée en relation ?",
          "lectures": ["Quel est le client le plus âgé ?",
                       "Quel est le client entré en relation le plus tôt ?"]}}]

Schéma de la base (avec des valeurs d'exemple) :
{schema}

Question : {question}

Réponds UNIQUEMENT par une liste JSON. Réponds [] si la question est claire.
Chaque lecture doit être une question complète, sans ambiguïté, en français."""


def _parse_json_list(text: str) -> List[Dict]:
    m = re.search(r"\[.*\]", text, flags=re.S)
    if not m:
        return []
    try:
        data = json.loads(m.group(0))
    except json.JSONDecodeError:
        return []
    return [d for d in data if isinstance(d, dict)] if isinstance(data, list) else []


def detect_llm(question: str, schema_text: str, llm: Callable, model: str) -> Optional[Dict]:
    raw = llm(model, [{"role": "user", "content": LLM_PROMPT.format(
        conventions=CONVENTIONS, schema=schema_text, question=question)}])
    for item in _parse_json_list(raw):
        lectures = [l for l in item.get("lectures", []) if isinstance(l, str) and l.strip()]
        if len(set(lectures)) >= 2 and item.get("question_a_poser"):   # au moins 2 vraies lectures
            return {"regle": f"LLM_{item.get('type', 'inconnu')}",
                    "question_a_poser": item["question_a_poser"],
                    "lectures": [{"label": l, "question": l} for l in lectures[:4]],
                    "phrase": item.get("phrase", ""), "raison": item.get("raison", "")}
    return None


REWRITE_PROMPT = """Réécris la question de l'utilisateur pour qu'elle n'ait PLUS AUCUNE ambiguïté,
en utilisant sa réponse à la demande de précision.
Règles :
- Garde l'intention d'origine.
- Si deux contraintes se contredisent, la plus récente l'emporte.
- Utilise les noms de colonnes ou les valeurs explicites quand l'utilisateur les a choisis.
- N'ajoute aucune contrainte que l'utilisateur n'a pas donnée.

Question d'origine : {question}
Précision demandée : {precision}
Réponse de l'utilisateur : {answer}

Réponds UNIQUEMENT par la question réécrite, en français, sur une seule ligne."""


def rewrite(question: str, precision: str, answer: str, llm: Callable,
            model: str = None) -> str:
    """Reponse en TEXTE LIBRE a une demande de precision -> question sans ambiguite.
    (Quand l'utilisateur choisit un numero, la lecture est deja une question reformulee.)"""
    raw = llm(model or config.AMBIGUITY_MODEL, [{"role": "user", "content": REWRITE_PROMPT.format(
        question=question, precision=precision, answer=answer)}])
    line = next((l.strip() for l in raw.strip().splitlines() if l.strip()), "")
    return line.strip("«»\"' ") or f"{question} ({answer})"


# =============================================================================
#  Point d'entree
# =============================================================================
def detect(question: str, db_path, llm: Callable = None, schema_text: str = "",
           use_llm: bool = None, model: str = None) -> Optional[Dict]:
    """None si la question est claire ; sinon {status: 'precision', regle, question_a_poser,
    lectures: [{label, question}], answer}."""
    d = detect_rules(question, db_path)
    use_llm = config.AMBIGUITY_LLM if use_llm is None else use_llm
    if d is None and use_llm and llm and schema_text:
        try:
            d = detect_llm(question, schema_text, llm, model or config.AMBIGUITY_MODEL)
        except Exception:
            d = None                       # serveur coupe : on n'arrete pas la question
    if d is None:
        return None
    d["status"] = "precision"
    d["answer"] = d["question_a_poser"] + "\n" + "\n".join(
        f"  {i}. {l['label']}" for i, l in enumerate(d["lectures"], 1))
    return d


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    args = sys.argv[1:]
    use_llm = "--llm" in args
    q = " ".join(a for a in args if a != "--llm")
    llm = schema_text = None
    if use_llm:
        from src import text2sql
        llm, schema_text = text2sql.ask_llm, text2sql.get_schema().to_mschema()
    d = detect(q, config.RISKOVER_DB_PATH, llm=llm, schema_text=schema_text, use_llm=use_llm)
    if not d:
        print("Question claire : elle passe au text-to-SQL")
    else:
        print(f"[{d['regle']}] {d['answer']}")
        for i, l in enumerate(d["lectures"], 1):
            print(f"     -> {i}. {l['question']}")
