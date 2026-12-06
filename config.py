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
SQL_TIMEOUT_S = int(os.getenv("SQL_TIMEOUT_S", "30"))  # duree max d'une requete SQL (secondes)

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
# Benchmark Limyx du 30/11/2026 (37 questions SQL, bon / faux / temps total) :
#   qwen2.5-coder:14b 19 / 17 / 272 s   qwen3:14b 25 / 12 / 1803 s
#   gpt-oss           22 / 9 puis 25 / 11 / ~700 s  -> le moins de reponses fausses
# Puis regles de forme + controles C5-C8 (text2sql.business_checks), gpt-oss :
#   28 bons / 3 abstentions / 6 faux, RS(10) = -21 (depart : -386) ; 14/14 questions N ;
#   jeu M (12 questions ecrites apres les reglages) : 8 bons / 3 abstentions / 1 faux
SQL_MODEL = os.getenv("SQL_MODEL", "gpt-oss:latest")
# Raisonnement du modele SQL (champ « think » d'Ollama) : vide = reglage du modele,
# "false" = sans reflexion (qwen3 plus rapide), "low" / "medium" / "high" (gpt-oss)
SQL_THINK = os.getenv("SQL_THINK", "")
# Contexte du modele SQL (tokens) : le prompt fait ~5 000 tokens et gpt-oss reflechit avant de
# repondre ; avec 8 192, sa reflexion remplissait le contexte -> reponse vide (« Requete vide »).
NUM_CTX = int(os.getenv("NUM_CTX", "16384"))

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
# Valeurs CALIBREES le 30/11/2026 avec : python src/calibrate_guard.py --llm
# (157 cas : 93 traitables, 64 a bloquer -> 0 faux positif, 60/64 detections,
#  18 appels LLM sur 157 questions). A refaire si les phrases-types changent.
GUARD_SEMANTIC = os.getenv("GUARD_SEMANTIC", "1") == "1"      # 0 = mots-cles seuls
GUARD_SEUIL = float(os.getenv("GUARD_SEUIL", "0.55"))
GUARD_MARGE = float(os.getenv("GUARD_MARGE", "0.02"))
# Score d'une categorie = moyenne de ses K meilleures phrases-types (1 = le maximum seul)
GUARD_TOPK = int(os.getenv("GUARD_TOPK", "2"))
# Zone de doute : ni bloquee ni nettement OK -> un LLM tranche (1 appel, seulement dans ce cas).
# Le LLM SEUL bloquerait des questions traitables : il ne sert que dans cette zone.
GUARD_LLM = os.getenv("GUARD_LLM", "1") == "1"                 # 0 = pas de juge LLM
GUARD_SEUIL_DOUTE = float(os.getenv("GUARD_SEUIL_DOUTE", "0.50"))
GUARD_MARGE_DOUTE = float(os.getenv("GUARD_MARGE_DOUTE", "-0.03"))
GUARD_LLM_MODEL = os.getenv("GUARD_LLM_MODEL", MODEL_NAME)

# =============================================================================
#  Questions ambigues (ambiguity.py) : demander une precision AVANT d'ecrire le SQL
# =============================================================================
# 1. Regles du glossaire Limyx (toujours actives, sans modele).
# 2. Detecteur LLM (prompt type AmbiSQL) : DESACTIVE par defaut, car un LLM voit souvent de
#    l'ambiguite partout. L'activer ($env:AMBIGUITY_LLM = "1") puis mesurer avec
#    bench_text2sql.py : aucune precision ne doit etre demandee sur les 21 questions claires.
AMBIGUITY_LLM = os.getenv("AMBIGUITY_LLM", "0") == "1"
AMBIGUITY_MODEL = os.getenv("AMBIGUITY_MODEL", MODEL_NAME)

# =============================================================================
#  Catalogue semantique (planificateur.py) : le modele REMPLIT un plan, le code ecrit le SQL
# =============================================================================
# Double lecture : chaque lecteur remplit le plan sans voir l'autre ; si les plans ne
# donnent pas les memes chiffres, on demande a l'utilisateur de choisir.
# Un lecteur s'ecrit modele/variante[/think] (A = plan direct, B = reformulation puis plan),
# separes par des virgules. Un seul lecteur = pas de double lecture.
PLAN_LECTEURS = os.getenv("PLAN_LECTEURS", f"{SQL_MODEL}/A,{SQL_MODEL}/B")
# Sortie structuree d'Ollama : "schema" (JSON limite aux noms du catalogue), "json", "aucun"
PLAN_FORMAT = os.getenv("PLAN_FORMAT", "schema")
# Meme question + meme snapshot + meme catalogue -> meme plan, donc meme chiffre
# (fichier data/cache/plans_<base>.json ; 0 = toujours relire la question)
PLAN_CACHE = os.getenv("PLAN_CACHE", "1") == "1"
# solve() passe d'abord par le catalogue (reponse verifiee) ; le text-to-SQL libre ne sert
# que hors catalogue (reponse marquee « non verifiee »). 0 = text-to-SQL libre seul.
PLAN_ACTIF = os.getenv("PLAN_ACTIF", "1") == "1"
# Requetes de reference (src/requetes_reference.json, validees par un expert) : meme
# question -> plan valide reutilise ; question proche -> montree au modele comme exemple.
# Desactivees automatiquement pendant les benchmarks (bench_plan.py).
PLAN_REFERENCES = os.getenv("PLAN_REFERENCES", "1") == "1"
# Hors catalogue, le SQL libre est ecrit DEUX fois (la seconde avec un autre echantillonnage).
# Resultats differents -> aucun chiffre (statut « incertain ») plutot qu'un chiffre douteux.
# 0 = une seule redaction (plus rapide, moins prudent).
SQL_LIBRE_DOUBLE = os.getenv("SQL_LIBRE_DOUBLE", "1") == "1"
