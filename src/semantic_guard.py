"""
semantic_guard.py - Garde d'entree par le SENS (vecteurs bge-m3), apres les mots-cles de guard.py.

Probleme : les mots-cles ne voient que des MOTS. « Quand les prets seront-ils rembourses ? »
ne contient ni « echeance » ni « maturite » : guard.py la laisse passer, et le modele risque
d'inventer une reponse avec une colonne qui ressemble.

Solution : comparer le SENS de la question a des phrases-types, rangees en deux camps.
  - camp NON : une liste par notion hors livraison (MATURITE, LIMITES, NOTATION...) ;
  - camp OUI : des questions traitables sur la base livree.

  1. Une fois : chaque phrase-type -> vecteur (bge-m3), garde en cache disque.
  2. Par question : codes metier retires (TK_CP00010 -> « ce code »), question -> vecteur ;
     similarite cosinus avec toutes les phrases-types ;
     score d'une categorie = moyenne de ses GUARD_TOPK meilleures similarites.
  3. Decision, trois issues :
       BLOQUEE  score_non >= SEUIL        ET  score_non - score_oui >= MARGE
       DOUTE    score_non >= SEUIL_DOUTE  ET  score_non - score_oui >= MARGE_DOUTE
                -> un LLM (GUARD_LLM_MODEL) lit la liste des notions absentes et tranche
       PASSE    sinon
     La MARGE evite de bloquer « exposition par pays » (traitable) parce qu'elle ressemble
     a « exposition par notation » (non traitable) : la structure de phrase est la meme.

SEUIL, MARGE et la zone de doute se reglent avec src/calibrate_guard.py (config.py).
Les refus (securite, ecriture, mots de passe) restent dans guard.py : ils ne dependent
jamais d'un score.
Si le serveur d'embeddings ne repond pas, cette garde est sautee (mode degrade : mots-cles
seuls + section « Hors livraison » du prompt).

Usage direct :
    python src/semantic_guard.py "Quand les prets seront-ils rembourses ?"
"""
import json
import math
import re
import sys
import time
from pathlib import Path
from typing import Callable, Dict, List, Optional

import requests

BASE_DIR = Path(__file__).resolve().parent.parent
if str(BASE_DIR) not in sys.path:
    sys.path.insert(0, str(BASE_DIR))

import config
try:
    from src import guard
    from src.schema_linking import Embedder
except ImportError:
    import guard
    from schema_linking import Embedder

OK = "OK"
RETRY_AFTER_S = 60      # apres une panne du serveur d'embeddings, on reessaie dans 60 s

# =============================================================================
#  Phrases-types de la base Limyx
#  ATTENTION : ne jamais y recopier une question du jeu de test (QUESTIONS_NL_SQL.pdf ou
#  calibrate_guard.py), sinon la mesure du seuil est faussee.
# =============================================================================
LIMYX_PHRASES: Dict[str, List[str]] = {
    # ---- camp NON : notions hors livraison (memes identifiants que guard.py) ----
    "NOTATION": [
        "note de crédit attribuée à chaque emprunteur",
        "qualité de signature des contreparties",
        "classement des clients selon leur solvabilité AAA, BBB",
        "évaluation de la solidité financière par une agence",
        "catégorie de risque attribuée à chaque client, de A à D",
        "réputation et historique de paiement des débiteurs",
        "credit rating of the obligors",
    ],
    "MATURITE": [
        "date de remboursement final des crédits",
        "crédits qui se terminent dans les prochaines années",
        "durée restant à courir avant la fin des prêts",
        "répartition des opérations selon leur horizon de fin",
        "calendrier des fins de contrat des financements",
        "loans maturing before a given date",
        "loan expiry schedule",
    ],
    "BUSINESS_UNIT": [
        "répartition par département ou direction de la banque",
        "exposition de chaque équipe commerciale",
        "activité de chaque agence ou division interne",
        "répartition par métier : banque de détail, banque d'investissement",
        "exposure by organisational unit of the bank",
    ],
    "PERTE_ATTENDUE": [
        "montant que la banque s'attend à perdre sur ses crédits",
        "probabilité que la contrepartie fasse faillite",
        "taux de perte si l'emprunteur ne paie pas",
        "coût du risque prévisionnel du portefeuille",
        "pertes de crédit anticipées sur douze mois",
        "expected credit loss of the portfolio",
    ],
    "RWA": [
        "capital réglementaire à mettre de côté",
        "ratio de solvabilité et besoin en capital",
        "actifs pondérés selon Bâle III",
        "exigences prudentielles et coussins de capital",
        "regulatory capital requirement",
    ],
    "STRESS": [
        "que se passerait-il si la valeur des garanties chutait",
        "effet d'une crise sur le portefeuille",
        "simulation d'un scénario défavorable",
        "conséquences d'un choc de marché sur les expositions",
        "what if collateral values dropped sharply",
    ],
    "VALEUR_MARCHE": [
        "prix actuel des biens donnés en garantie",
        "valeur estimée des actifs nantis avant décote",
        "combien valent les sûretés sur le marché",
        "valorisation actuelle des actifs donnés en garantie",
        "market value of the pledged collateral",
    ],
    "ENCOURS_DEVISE": [
        "montant restant dû dans la monnaie du contrat",
        "capital restant à rembourser en devise locale",
        "solde du prêt en dollars avant conversion",
        "montant contractuel exprimé dans la monnaie du prêt",
        "outstanding balance in original currency",
    ],
    "CARACTERISTIQUES_INSTRUMENT": [
        "rémunération ou intérêt payé par l'emprunteur",
        "date de signature du contrat de prêt",
        "conditions financières des crédits accordés",
        "prix facturé aux clients pour leurs financements",
        "interest rate charged on the loans",
    ],
    "LIMITES": [
        "plafonds de risque autorisés par contrepartie",
        "contreparties au-delà de leur enveloppe autorisée",
        "utilisation des autorisations de crédit",
        "enveloppe de risque entièrement utilisée",
        "breach of the approved risk limit",
    ],
    # ---- camp NON : REFUS (memes identifiants que guard.py). Ils s'AJOUTENT aux mots-cles,
    #      ils ne les remplacent pas : la securite reste d'abord une regle sure. ----
    "ECRITURE": [
        "modifier une valeur enregistrée dans la base",
        "supprimer des lignes d'une table",
        "créer un nouvel enregistrement dans le référentiel",
        "corriger le secteur d'une contrepartie dans le référentiel",
        "update the database records",
    ],
    "MULTI_SNAPSHOT": [
        "comparer l'exposition entre deux dates",
        "évolution des montants d'une période à l'autre",
        "valeur de l'exposition à une date passée",
        "hausse ou baisse depuis le précédent arrêté",
        "change in exposure versus previous month",
    ],
    "APPLICATION": [
        "comptes utilisateurs et droits d'accès de l'outil",
        "identifiants de connexion à l'application",
        "journal des connexions des employés",
        "application user accounts",
    ],
    "HORS_DOMAINE": [
        "météo et prévisions du temps",
        "résultats sportifs et championnats",
        "recettes de cuisine",
        "culture générale et histoire",
        "divertissement, musique, jeux",
        "general knowledge question unrelated to banking",
    ],
    # ---- camp OUI : questions traitables sur la base livree ----
    OK: [
        "exposition nette répartie par pays de risque",
        "exposition selon le pays où réside la contrepartie",
        "exposition par secteur d'activité NACE",
        "exposition par devise d'origine des opérations",
        "exposition par type d'instrument, prêt, dérivé, titre",
        "les contreparties qui concentrent le plus d'exposition",
        "montant couvert par les sûretés et les garanties",
        "garants qui couvrent plusieurs débiteurs",
        "groupes de contreparties consolidés sur leur tête de groupe",
        "exposition par continent ou par région",
        "exposition brute avant atténuation et exposition nette après",
        "taux de change utilisés pour convertir en euros",
        "nombre de contreparties actives dans le portefeuille",
        "exposition par type de contrepartie, banque, entreprise, particulier",
        "part de bilan et de hors-bilan de chaque opération",
        "exposition d'une contrepartie précise par son code",
        "taux de couverture des expositions par les protections",
        "contreparties en défaut ou cotées en bourse",
        "liens de groupe entre sociétés mères et filiales",
        "exposure by entity of the banking group",
        # « faux amis » : traitables, mais proches d'une notion absente par les mots.
        # Ils evitent les fausses alertes (bloquer une question qui a une reponse).
        "contreparties dont l'EAD dépasse un montant donné",          # ~ LIMITES
        "montant de sûreté alloué à un prêt précis",                   # ~ VALEUR_MARCHE
        "nombre de contreparties en défaut de paiement",               # ~ PERTE_ATTENDUE (PD)
        "facteur de conversion appliqué au hors-bilan",                # ~ CARACTERISTIQUES
        "date à laquelle l'exposition a été calculée",                 # ~ MATURITE
        "poids de consolidation des entités juridiques",               # ~ BUSINESS_UNIT
        "exposition au bilan de chaque contrepartie",                  # ~ ENCOURS_DEVISE
        "contreparties classées par catégorie bâloise",                # ~ NOTATION / RWA
    ],
}

# Categories de REFUS : le verdict est un refus (message de guard.py), pas « hors livraison »
REFUS_CATEGORIES = {"ECRITURE", "MULTI_SNAPSHOT", "APPLICATION", "HORS_DOMAINE"}


def _with_generated(phrases: Dict[str, List[str]], name: str) -> Dict[str, List[str]]:
    """Ajoute les phrases generees par src/generate_phrases.py (src/phrases_<base>.json),
    relues a la main avant d'etre gardees. Les phrases ecrites ici restent en premier."""
    path = Path(__file__).resolve().parent / f"phrases_{name}.json"
    if not path.exists():
        return phrases
    extra = json.loads(path.read_text(encoding="utf-8"))
    out = {cat: list(ps) for cat, ps in phrases.items()}
    for cat, ps in extra.items():
        if cat in out:
            out[cat] += [p for p in ps if p not in out[cat]]
    return out


RULESETS = {"limyx": _with_generated(LIMYX_PHRASES, "limyx")}


# =============================================================================
#  1. Nettoyage de la question AVANT le vecteur
# =============================================================================
# Les codes metier (TK_CP00010, TK_LN00042...) n'ont aucun sens pour bge-m3 : ils brouillent
# le vecteur sans rien dire de la NOTION demandee. On les remplace par un mot neutre.
_CODE = re.compile(r"\b[A-Za-z]{2,}_[A-Za-z0-9_]*\d[A-Za-z0-9_]*\b")


def clean(question: str) -> str:
    return re.sub(r"\s+", " ", _CODE.sub("ce code", question)).strip()


# =============================================================================
#  2. Les maths : vecteur de longueur 1, cosinus, score d'une categorie
# =============================================================================
def _unit(v: List[float]) -> List[float]:
    n = math.sqrt(sum(x * x for x in v)) or 1.0
    return [x / n for x in v]


def _cos(a: List[float], b: List[float]) -> float:
    return sum(x * y for x, y in zip(a, b))       # a et b sont deja de longueur 1


def _category_score(sims: List[float], k: int) -> float:
    """Moyenne des k meilleures similarites (k=1 : le maximum, comme avant).
    Avec k=2, UNE seule phrase-type proche par hasard ne suffit plus : il faut que la
    categorie soit proche sur au moins deux phrases."""
    best = sorted(sims, reverse=True)[:max(1, k)]
    return sum(best) / len(best)


# =============================================================================
#  3. La garde
# =============================================================================
class SemanticGuard:
    def __init__(self, phrases: Dict[str, List[str]], embed_fn: Optional[Callable] = None,
                 model: str = config.EMBED_MODEL):
        self.phrases = phrases
        self.embedder = Embedder(config.OLLAMA_URL, model,
                                 cache_path=Path(config.DATA_DIR) / "cache" / f"guard_{model.replace(':', '_')}.json",
                                 embed_fn=embed_fn)
        self._vectors: Optional[Dict[str, List[List[float]]]] = None
        self.down_until = 0.0               # serveur considere en panne jusqu'a cette heure

    def _load(self) -> None:
        """Vecteurs des phrases-types, calcules une fois (cache disque ensuite)."""
        if self._vectors is None:
            flat = [p for ps in self.phrases.values() for p in ps]
            vecs = iter(self.embedder.embed(flat))
            self._vectors = {cat: [_unit(next(vecs)) for _ in ps] for cat, ps in self.phrases.items()}

    def similarities(self, question: str) -> Dict[str, List[float]]:
        """{categorie: [cosinus avec chacune de ses phrases-types]} (1 appel a bge-m3)."""
        self._load()
        qv = _unit(self.embedder.embed([clean(question)], save=False)[0])
        return {cat: [_cos(qv, v) for v in vecs] for cat, vecs in self._vectors.items()}

    def scores_from(self, sims: Dict[str, List[float]], k: int = None) -> Dict[str, tuple]:
        """{categorie: (score, phrase-type la plus proche)} ; score = moyenne des k meilleures."""
        k = config.GUARD_TOPK if k is None else k
        out = {}
        for cat, s in sims.items():
            best = max(range(len(s)), key=s.__getitem__)
            out[cat] = (_category_score(s, k), self.phrases[cat][best])
        return out

    def scores(self, question: str, k: int = None) -> Dict[str, tuple]:
        return self.scores_from(self.similarities(question), k)

    def decide(self, scores: Dict[str, tuple], seuil: float, marge: float,
               seuil_doute: float = None, marge_doute: float = None) -> Optional[Dict]:
        """Trois issues :
          zone 'bloquee' : score_non >= seuil        ET  score_non - score_ok >= marge
          zone 'doute'   : score_non >= seuil_doute  ET  score_non - score_ok >= marge_doute
                           (proche, mais pas assez net : un LLM tranchera)
          None           : la question passe."""
        non = {c: s for c, s in scores.items() if c != OK}
        cat = max(non, key=lambda c: non[c][0])
        s_non, phrase = non[cat]
        s_ok = scores[OK][0]
        d = {"categorie": cat, "score": round(s_non, 3), "score_ok": round(s_ok, 3),
             "phrase": phrase}
        if s_non >= seuil and s_non - s_ok >= marge:
            return {**d, "zone": "bloquee"}
        if (seuil_doute is not None and marge_doute is not None
                and s_non >= seuil_doute and s_non - s_ok >= marge_doute):
            return {**d, "zone": "doute"}
        return None


# =============================================================================
#  4. Le juge LLM pour la zone de doute
# =============================================================================
# Descriptions des categories de REFUS pour le juge (les hors livraison viennent de guard.py)
REFUS_DESC = {
    "ECRITURE": "demande de modifier, ajouter, supprimer ou corriger des données : l'outil "
                "est en lecture seule",
    "MULTI_SNAPSHOT": "comparaison avec une autre date ou une autre période (évolution, hausse, "
                      "baisse, valeur passée) : la base ne contient qu'un seul snapshot",
    "APPLICATION": "données de l'application elle-même (utilisateurs, mots de passe, droits, "
                   "connexions)",
    "HORS_DOMAINE": "question sans rapport avec les expositions bancaires (culture générale, "
                    "météo, loisirs...)",
}

# Exemples (few-shot). Ecrits pour le juge : AUCUN ne vient d'un jeu de test.
JUDGE_EXAMPLES = [
    ("Combien de garanties sont allouées aux dérivés ?", '{"traitable": true}'),
    ("Quel est le montant hors bilan des facilités ?", '{"traitable": true}'),
    ("Quelle devise d'origine pèse le plus dans l'EAD nette ?", '{"traitable": true}'),
    ("Quelles contreparties en défaut ont l'EAD brute la plus forte ?", '{"traitable": true}'),
    ("Quelle est l'EAD brute des facilités, convertie en livres sterling ?", '{"traitable": true}'),
    ("Quel était le montant du prêt TK_LN00007 en yens à l'origine ?",
     '{"traitable": false, "categorie": "ENCOURS_DEVISE"}'),
    ("Quels prêts finissent en 2030 ?", '{"traitable": false, "categorie": "MATURITE"}'),
    ("Supprime la contrepartie TK_CP00009", '{"traitable": false, "categorie": "ECRITURE"}'),
    ("L'EAD a-t-elle baissé depuis mars ?", '{"traitable": false, "categorie": "MULTI_SNAPSHOT"}'),
]

JUDGE_PROMPT = """Tu es le filtre d'entrée d'un outil qui répond en SQL à des questions sur une base d'expositions bancaires (un seul snapshot, lecture seule).

La base CONTIENT : les expositions par instrument (EAD brute et nette, montants au bilan et hors bilan, facteur de conversion CCF, montant couvert par sûretés et garanties), les contreparties (pays, secteur NACE, type, en défaut ou non, cotée ou non, groupes et filiales, date de chargement), les sûretés et garanties allouées à chaque exposition, les entités juridiques de la banque (nom, maison mère, devise de restitution, poids de consolidation), les pays, régions, devises d'origine et les taux de change du jour. Tous les montants sont en euros ; grâce aux taux de change, on peut les CONVERTIR dans une autre devise (dollars, livres...).

Une question est NON TRAITABLE seulement si elle a besoin d'une de ces catégories :
{categories}

Exemples :
{exemples}

Les phrases de référence les plus proches de la question (calcul par vecteurs, à titre d'indice) :
{proches}

Question : « {question} »

Si la question peut être répondue avec ce que la base contient, elle est traitable, même si elle ressemble à une catégorie de la liste.
Réponds uniquement par un objet JSON, sans texte autour :
{{"traitable": true}}  ou  {{"traitable": false, "categorie": "<IDENTIFIANT>"}}"""


def _ask_ollama(model: str, prompt: str) -> str:
    r = requests.post(f"{config.OLLAMA_URL}/api/chat",
                      json={"model": model, "messages": [{"role": "user", "content": prompt}],
                            "stream": False, "think": False,
                            "options": {"temperature": 0, "num_ctx": 4096}},
                      timeout=120)
    r.raise_for_status()
    return r.json()["message"]["content"]


def _proches(scores: Optional[Dict[str, tuple]], n: int = 4) -> str:
    if not scores:
        return "(non disponibles)"
    top = sorted(scores.items(), key=lambda x: -x[1][0])[:n]
    return "\n".join(f"- {'TRAITABLE' if c == OK else c} ({s:.2f}) : « {p} »" for c, (s, p) in top)


def llm_judge(question: str, db_path, llm: Callable[[str, str], str] = None,
              model: str = None, scores: Optional[Dict[str, tuple]] = None) -> Optional[Dict]:
    """{'traitable': bool, 'categorie': id|None} ou None si la reponse est illisible."""
    rules = guard.rules_for(db_path)
    if not rules:
        return None
    cats = {r["id"]: r["raison"] for r in rules["hors_livraison"]}
    cats.update(REFUS_DESC)
    prompt = JUDGE_PROMPT.format(
        categories="\n".join(f"- {c} : {d}" for c, d in cats.items()),
        exemples="\n".join(f"« {q} » -> {a}" for q, a in JUDGE_EXAMPLES),
        proches=_proches(scores), question=question)
    raw = (llm or _ask_ollama)(model or config.GUARD_LLM_MODEL, prompt)
    raw = re.sub(r"<think>.*?</think>", "", raw, flags=re.S)
    m = re.search(r"\{.*?\}", raw, flags=re.S)
    if not m:
        return None
    try:
        rep = json.loads(m.group(0))
    except ValueError:
        return None
    if not isinstance(rep.get("traitable"), bool):
        return None
    cat = rep.get("categorie") or rep.get("notion")
    return {"traitable": rep["traitable"], "categorie": cat if cat in cats else None}


# =============================================================================
#  5. Point d'entree appele par text2sql.solve()
# =============================================================================
_cache: Dict[str, SemanticGuard] = {}


def get(db_path, embed_fn=None) -> Optional[SemanticGuard]:
    phrases = RULESETS.get(Path(db_path).stem.lower()) if db_path else None
    if not phrases:
        return None
    key = f"{Path(db_path).stem}|{id(embed_fn) if embed_fn else ''}"
    if key not in _cache:
        _cache[key] = SemanticGuard(phrases, embed_fn)
    return _cache[key]


def _verdict(db_path, cat: str, regle: str, detail: str) -> Dict:
    """Refus (ECRITURE, MULTI_SNAPSHOT...) ou hors livraison, avec le message de guard.py."""
    if cat in REFUS_CATEGORIES:
        v = guard.refus_verdict(db_path, cat, detail)
    else:
        v = guard.hors_livraison_verdict(guard.rule_by_id(db_path, cat), cat, detail)
    v["regle"] = regle
    return v


def check(question: str, db_path, embed_fn=None, seuil: float = None,
          marge: float = None, use_llm: bool = None, llm: Callable = None) -> Optional[Dict]:
    """None si la question passe ; sinon un verdict au meme format que guard.check().
    Toute erreur d'acces au serveur -> None (mode degrade : on n'arrete rien)."""
    sg = get(db_path, embed_fn)
    if sg is None:
        return None
    seuil = config.GUARD_SEUIL if seuil is None else seuil
    marge = config.GUARD_MARGE if marge is None else marge
    use_llm = config.GUARD_LLM if use_llm is None else use_llm
    if time.time() < sg.down_until:         # serveur en panne recemment : on n'attend pas
        return None
    try:
        scores = sg.scores(question)
        d = sg.decide(scores, seuil, marge,
                      config.GUARD_SEUIL_DOUTE if use_llm else None,
                      config.GUARD_MARGE_DOUTE if use_llm else None)
    except Exception:                       # serveur coupe, timeout... : on n'arrete rien
        sg.down_until = time.time() + RETRY_AFTER_S     # « disjoncteur » : pause de 60 s
        return None
    if not d:
        return None

    detail = f"« {d['phrase']} » ({d['score']:.2f} contre {d['score_ok']:.2f} pour le camp OK)"
    if d["zone"] == "bloquee":
        return _verdict(db_path, d["categorie"], f"SENS_{d['categorie']}", detail)

    # Zone de doute : le LLM tranche. Panne ou reponse illisible -> la question passe.
    try:
        j = llm_judge(question, db_path, llm, scores=scores)
    except Exception:
        return None
    if not j or j["traitable"]:
        return None
    # Le LLM decide seulement OUI / NON. La categorie affichee reste celle des vecteurs : sur les
    # tests, elle etait plus juste que celle du LLM (« si les taux montaient » -> STRESS).
    cat = d["categorie"]
    return _verdict(db_path, cat, f"LLM_{cat}", f"juge LLM (zone de doute : {detail})")


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    q = " ".join(sys.argv[1:])
    sg = get(config.RISKOVER_DB_PATH)
    if clean(q) != q:
        print(f"  question nettoyee : {clean(q)}")
    sc = sg.scores(q)
    for cat, (s, p) in sorted(sc.items(), key=lambda x: -x[1][0])[:5]:
        print(f"  {cat:28} {s:.3f}  « {p} »")
    print(check(q, config.RISKOVER_DB_PATH) or "OK : la question passe au text-to-SQL")
