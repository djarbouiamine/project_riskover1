"""
semantic_guard.py - Garde d'entree par le SENS (vecteurs bge-m3), apres les mots-cles de guard.py.

Probleme : les mots-cles ne voient que des MOTS. « Quand les prets seront-ils rembourses ? »
ne contient ni « echeance » ni « maturite » : guard.py la laisse passer, et le modele risque
d'inventer une reponse avec une colonne qui ressemble.

Solution : comparer le SENS de la question a des phrases-types, rangees en deux camps.
  - camp NON : une liste par notion hors livraison (MATURITE, LIMITES, NOTATION...) ;
  - camp OUI : des questions traitables sur la base livree.

  1. Une fois : chaque phrase-type -> vecteur (bge-m3), garde en cache disque.
  2. Par question : question -> vecteur ; similarite cosinus avec toutes les phrases-types ;
     score d'une categorie = meilleure similarite avec une de ses phrases.
  3. Decision : bloquee (hors_livraison) seulement si
         score_non >= SEUIL                 (elle ressemble vraiment a une notion absente)
     ET  score_non - score_oui >= MARGE     (elle ressemble PLUS au camp NON qu'au camp OUI)
     Le 2e test evite de bloquer « exposition par pays » (traitable) parce qu'elle ressemble
     a « exposition par notation » (non traitable) : la structure de phrase est la meme.

SEUIL et MARGE se reglent avec src/calibrate_guard.py (config.GUARD_SEUIL / GUARD_MARGE).
Les refus (securite, ecriture, mots de passe) restent dans guard.py : ils ne dependent
jamais d'un score.
Si le serveur d'embeddings ne repond pas, cette garde est sautee (mode degrade : mots-cles
seuls + section « Hors livraison » du prompt).

Usage direct :
    python src/semantic_guard.py "Quand les prets seront-ils rembourses ?"
"""
import math
import sys
import time
from pathlib import Path
from typing import Callable, Dict, List, Optional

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
        "credit rating of the obligors",
    ],
    "MATURITE": [
        "date de remboursement final des crédits",
        "crédits qui se terminent dans les prochaines années",
        "durée restant à courir avant la fin des prêts",
        "répartition des opérations selon leur horizon de fin",
        "loans maturing before a given date",
    ],
    "BUSINESS_UNIT": [
        "répartition par département ou direction de la banque",
        "exposition de chaque équipe commerciale",
        "activité de chaque agence ou division interne",
        "exposure by organisational unit of the bank",
    ],
    "PERTE_ATTENDUE": [
        "montant que la banque s'attend à perdre sur ses crédits",
        "probabilité que la contrepartie fasse faillite",
        "taux de perte si l'emprunteur ne paie pas",
        "coût du risque prévisionnel du portefeuille",
        "expected credit loss of the portfolio",
    ],
    "RWA": [
        "capital réglementaire à mettre de côté",
        "ratio de solvabilité et besoin en capital",
        "actifs pondérés selon Bâle III",
        "regulatory capital requirement",
    ],
    "STRESS": [
        "que se passerait-il si la valeur des garanties chutait",
        "effet d'une crise sur le portefeuille",
        "simulation d'un scénario défavorable",
        "what if collateral values dropped sharply",
    ],
    "VALEUR_MARCHE": [
        "prix actuel des biens donnés en garantie",
        "valeur estimée des actifs nantis avant décote",
        "combien valent les sûretés sur le marché",
        "market value of the pledged collateral",
    ],
    "ENCOURS_DEVISE": [
        "montant restant dû dans la monnaie du contrat",
        "capital restant à rembourser en devise locale",
        "solde du prêt en dollars avant conversion",
        "outstanding balance in original currency",
    ],
    "CARACTERISTIQUES_INSTRUMENT": [
        "rémunération ou intérêt payé par l'emprunteur",
        "date de signature du contrat de prêt",
        "conditions financières des crédits accordés",
        "interest rate charged on the loans",
    ],
    "LIMITES": [
        "plafonds de risque autorisés par contrepartie",
        "contreparties au-delà de leur enveloppe autorisée",
        "utilisation des autorisations de crédit",
        "breach of the approved risk limit",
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
    ],
}

RULESETS = {"limyx": LIMYX_PHRASES}


def _unit(v: List[float]) -> List[float]:
    n = math.sqrt(sum(x * x for x in v)) or 1.0
    return [x / n for x in v]


def _cos(a: List[float], b: List[float]) -> float:
    return sum(x * y for x, y in zip(a, b))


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

    def scores(self, question: str) -> Dict[str, tuple]:
        """{categorie: (meilleure similarite, phrase-type la plus proche)}"""
        self._load()
        qv = _unit(self.embedder.embed([question], save=False)[0])
        out = {}
        for cat, vecs in self._vectors.items():
            sims = [_cos(qv, v) for v in vecs]
            k = max(range(len(sims)), key=sims.__getitem__)
            out[cat] = (sims[k], self.phrases[cat][k])
        return out

    def decide(self, scores: Dict[str, tuple], seuil: float, marge: float) -> Optional[Dict]:
        non = {c: s for c, s in scores.items() if c != OK}
        cat = max(non, key=lambda c: non[c][0])
        s_non, phrase = non[cat]
        s_ok = scores[OK][0]
        if s_non >= seuil and s_non - s_ok >= marge:
            return {"categorie": cat, "score": round(s_non, 3), "score_ok": round(s_ok, 3),
                    "phrase": phrase}
        return None


_cache: Dict[str, SemanticGuard] = {}


def get(db_path, embed_fn=None) -> Optional[SemanticGuard]:
    phrases = RULESETS.get(Path(db_path).stem.lower()) if db_path else None
    if not phrases:
        return None
    key = f"{Path(db_path).stem}|{id(embed_fn) if embed_fn else ''}"
    if key not in _cache:
        _cache[key] = SemanticGuard(phrases, embed_fn)
    return _cache[key]


def check(question: str, db_path, embed_fn=None, seuil: float = None,
          marge: float = None) -> Optional[Dict]:
    """None si la question passe ; sinon un verdict au meme format que guard.check().
    Toute erreur d'acces au serveur d'embeddings -> None (mode degrade)."""
    sg = get(db_path, embed_fn)
    if sg is None:
        return None
    seuil = config.GUARD_SEUIL if seuil is None else seuil
    marge = config.GUARD_MARGE if marge is None else marge
    if time.time() < sg.down_until:         # serveur en panne recemment : on n'attend pas
        return None
    try:
        d = sg.decide(sg.scores(question), seuil, marge)
    except Exception:                       # serveur coupe, timeout... : on n'arrete rien
        sg.down_until = time.time() + RETRY_AFTER_S     # « disjoncteur » : pause de 60 s
        return None
    if not d:
        return None
    rule = next((r for r in guard.rules_for(db_path)["hors_livraison"]
                 if r["id"] == d["categorie"]), None)
    raison = rule["raison"] if rule else "cette notion n'est pas dans les données livrées"
    debloquer = rule["debloquer"] if rule else "compléter la livraison"
    return {"status": "hors_livraison", "regle": f"SENS_{d['categorie']}",
            "mot": f"« {d['phrase']} » ({d['score']:.2f} contre {d['score_ok']:.2f} pour le camp OK)",
            "answer": f"Je ne peux pas répondre à cette question avec les données livrées : "
                      f"{raison}. Ce qui la rendrait traitable : {debloquer}."}


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    q = " ".join(sys.argv[1:])
    sg = get(config.RISKOVER_DB_PATH)
    sc = sg.scores(q)
    for cat, (s, p) in sorted(sc.items(), key=lambda x: -x[1][0])[:5]:
        print(f"  {cat:28} {s:.3f}  « {p} »")
    print(check(q, config.RISKOVER_DB_PATH) or "OK : la question passe au text-to-SQL")
