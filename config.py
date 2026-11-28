"""
Configuration centralisée du projet rag_bancaire.
Toutes les variables clés et chemins de fichiers sont définis ici.
"""

from pathlib import Path
import os

# Chemins de base du projet
BASE_DIR = Path(__file__).resolve().parent

# Base Limyx (extraction RisKover, snapshot P20260709001), chargee depuis les CSV de livraison
# N'importe quelle autre base SQLite peut etre interrogee avec --db chemin/vers/base.db
# (ou $env:RISKOVER_DB_PATH).
DB_DIR = BASE_DIR / "db"
RISKOVER_DB_PATH = Path(os.getenv("RISKOVER_DB_PATH", DB_DIR / "limyx.db"))

# Limites de lignes (modifiables aussi avec --limit et --show)
MAX_ROWS = int(os.getenv("MAX_ROWS", "200"))      # lignes max renvoyees par la base (LIMIT)
SHOW_ROWS = int(os.getenv("SHOW_ROWS", "10"))     # lignes affichees a l'ecran
ANSWER_ROWS = int(os.getenv("ANSWER_ROWS", "50"))  # lignes donnees au modele qui redige la reponse

# Logs
LOGS_DIR = BASE_DIR / "logs"
QUERY_LOG_PATH = LOGS_DIR / "queries.log"

# Dossiers de données
DATA_DIR = BASE_DIR / "data"          # data/cache : vecteurs bge-m3 (recalcules si absents)

# Serveur Ollama SUP'COM via tunnel SSH :
#   ssh -N -L 11435:127.0.0.1:11434 <utilisateur>@<adresse-serveur>
# (port local 11435 car le port 11434 est deja pris par l'Ollama installe sur le PC)
OLLAMA_URL = os.getenv("OLLAMA_URL", "http://localhost:11435")

# Modele qui redige les reponses en francais (et, plus tard, l'agent)
MODEL_NAME = os.getenv("MODEL_NAME", "qwen3:14b")

# Modele text-to-SQL (prompt au format M-Schema).
# Benchmark du 10/11/2026 : qwen2.5-coder:14b 24/25 (1.3 s/question), gpt-oss 25/25 (3.6 s),
# qwen3:14b 24/25 (16.8 s).
SQL_MODEL = os.getenv("SQL_MODEL", "qwen2.5-coder:14b")

# Modele d'embeddings (schema linking, garde par le sens ; plus tard le RAG)
EMBED_MODEL = os.getenv("EMBED_MODEL", "bge-m3")

# Schema linking (bge-m3) : le modele ne recoit que les tables utiles + les valeurs trouvees
# dans la question. Active des que la base a au moins LINKING_MIN_TABLES tables.
#   1  -> TOUJOURS active (choix du projet, ~+0.5 s/question)
#   20 -> seulement pour les grandes bases
# Desactiver ponctuellement : --linking off
LINKING_MIN_TABLES = int(os.getenv("LINKING_MIN_TABLES", "1"))


# =============================================================================
#  Garde d'entree par le SENS (semantic_guard.py), en plus des mots-cles de guard.py
# =============================================================================
# La question est transformee en vecteur (EMBED_MODEL) et comparee a des phrases-types
# « hors livraison » et « traitables ». Elle est bloquee seulement si elle est nettement
# plus proche du camp hors livraison :
#     meilleur_score_hors >= GUARD_SEUIL  ET  meilleur_score_hors - score_ok >= GUARD_MARGE
# Valeurs a CALIBRER avec : python src/calibrate_guard.py  (serveur bge-m3 necessaire)
GUARD_SEMANTIC = os.getenv("GUARD_SEMANTIC", "1") == "1"      # 0 = mots-cles seuls
GUARD_SEUIL = float(os.getenv("GUARD_SEUIL", "0.70"))
GUARD_MARGE = float(os.getenv("GUARD_MARGE", "0.05"))

# =============================================================================
#  Questions ambigues (ambiguity.py) : demander une precision AVANT d'ecrire le SQL
# =============================================================================
# 1. Regles du glossaire Limyx (toujours actives, sans modele).
# 2. Detecteur LLM (prompt type AmbiSQL) : DESACTIVE par defaut, car un LLM voit souvent de
#    l'ambiguite partout. L'activer ($env:AMBIGUITY_LLM = "1") puis mesurer avec
#    bench_text2sql.py : aucune precision ne doit etre demandee sur les 21 questions claires.
AMBIGUITY_LLM = os.getenv("AMBIGUITY_LLM", "0") == "1"
AMBIGUITY_MODEL = os.getenv("AMBIGUITY_MODEL", MODEL_NAME)
