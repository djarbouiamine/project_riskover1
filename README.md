# Text-to-SQL RisKover - Assistant IA pour analyste crédit

Projet tutoré INDP3 - SIA (SUP'COM × RisKover).

L'analyste pose une question en français. Le système écrit une requête SQL, la vérifie,
l'exécute **en lecture seule** sur la base, puis rédige une réponse qui cite sa source.
C'est l'**outil SQL** de l'agent prévu dans le document de recherche (section 5.4) ;
l'outil RAG (documents) viendra plus tard.

---

## 1. Modèles retenus et résultats

| Rôle | Modèle (Ollama, serveur GPU SUP'COM) |
|---|---|
| Écrire la requête SQL | **`qwen2.5-coder:14b`** |
| Choisir les tables utiles (schema linking) | **`bge-m3`** (embeddings multilingues) |
| Rédiger la réponse en français | **`qwen3:14b`** |

**Base interrogée** : `db/limyx.db`, extraction Limyx du snapshot P20260709001
(12 tables, 129 233 lignes, montants en EUR, données synthétiques).

**Pourquoi ce modèle ?** Lors des premiers essais, comparé à `gpt-oss` (20b) et `qwen3:14b`,
il obtenait le même score, il était **de 1,7 à 13 fois plus rapide** et n'inventait jamais de
réponse sur les questions pièges.

**Score sur Limyx** : à mesurer avec `python src/bench_text2sql.py` (57 cas : 21 questions,
7 ambiguës, 10 hors livraison, 3 à refuser, lectures des ambiguës). Test « oracle » (le modèle
renvoie la requête de référence) : **57/57**, donc la chaîne gardes → précision → SQL → notation
fonctionne ; reste à mesurer le vrai modèle.

---

## 2. Fonctionnement

```
Question en français
   │
   ├─ 0. Gardes : refus / hors livraison (mots-clés puis sens)  ──► réponse sans SQL
   │     Question ambiguë ?  ──► demande de précision (lectures numérotées)
   ├─ 1. Schema linking (bge-m3) : tables utiles + valeurs réelles trouvées dans la question
   ├─ 2. Prompt : 7 règles + description des tables (format M-Schema) + valeurs trouvées
   ├─ 3. qwen2.5-coder écrit la requête SQL
   ├─ 4. Vérifications et corrections automatiques par le code (voir tableau des règles)
   ├─ 5. Exécution en lecture seule  ──► erreur ? le modèle reçoit l'erreur et corrige (3 fois max)
   └─ 6. qwen3 rédige la réponse à partir du résultat, avec la source
```

### Les 7 règles : dans le prompt ET vérifiées par le code

| Règle | Fonction qui la fait respecter |
|---|---|
| 1. Une seule requête SELECT, jamais INSERT/UPDATE/DELETE/DROP | `validate_sql()` + base ouverte en lecture seule + `connect()` |
| 2. Texte : toujours `norm(colonne) = norm('valeur')` (majuscules/accents ignorés) | `apply_norm()` ajoute `norm()` si le modèle l'oublie |
| 3. Colonne avec Examples → valeur de la liste, jamais inventée | `find_unknown_values()` |
| 4. Identifiants comparés avec `norm()` aussi | `apply_norm()` |
| 5. Jointures seulement via les 【Foreign keys】 | `check_joins()` renvoie le bon chemin au modèle |
| 6. Pas de `SELECT *`, `LIMIT 200` | `validate_sql()`, `enforce_limit()`, `hides_ties()` |
| 7. Question impossible → `SELECT 'HORS_BASE' AS erreur;` | `is_hors_base()` |

---

## 3. Rôle de chaque fichier et de chaque fonction

```text
rag_bancaire/
├── config.py                    Réglages
├── requirements.txt             Dépendances (requests, openpyxl)
├── src/
│   ├── load_limyx.py            Charge la livraison Limyx (CSV) dans db/limyx.db
│   ├── guard.py                 Garde d'entrée : refus et questions hors livraison, sans modèle
│   ├── check_sql.py             Vérifie une requête SQL écrite à la main (21 questions d'Ahmed)
│   ├── mschema.py               Décrit la base au modèle
│   ├── schema_linking.py        Choisit les tables et les valeurs utiles
│   ├── semantic_guard.py        Garde par le SENS (vecteurs bge-m3) : rattrape les synonymes
│   ├── calibrate_guard.py       Règle SEUIL et MARGE de la garde par le sens
│   ├── ambiguity.py             Questions ambiguës : demande une précision (règles + LLM facultatif)
│   ├── bench_text2sql.py        Note le text-to-SQL sur les 57 questions d'Ahmed (score RS de TrustSQL)
│   └── text2sql.py              Moteur principal (outil SQL)
```
Créés à l'exécution (non versionnés) : `db/limyx.db` + `db/limyx.docs.json`,
`data/limyx/questions_limyx.json` (questions et résultats attendus de QUESTIONS_NL_SQL.pdf),
`data/cache/` (vecteurs bge-m3), `logs/queries.log` (journal d'audit),
`mes_requetes/*.sql` (mes requêtes à la main, modèles créés par `check_sql.py`).

> La livraison RisKover (`livraison-P20260709001-exposition/`) reste **hors du dépôt** :
> elle est en diffusion restreinte.

### `config.py` - réglages centralisés
Chemin de la base, adresse du serveur Ollama (tunnel SSH, port 11435), noms des modèles
(`SQL_MODEL`, `MODEL_NAME`, `EMBED_MODEL`), schema linking (`LINKING_MIN_TABLES`),
limites de lignes (`MAX_ROWS`, `SHOW_ROWS`, `ANSWER_ROWS`). Tout se change aussi par
variable d'environnement.

### `src/load_limyx.py` - base Limyx (snapshot P20260709001)
Charge le zip de la livraison dans `db/limyx.db` : 12 tables, 129 233 lignes, nombre de lignes
contrôlé table par table avec le `manifest.json`.
- Les **codes restent du texte** (`01`, `10.91`, `87.20`) : seules les colonnes int/decimal sont converties.
- Champ vide = NULL, `""` = chaîne vide.
- La base Limyx n'a **aucune clé étrangère physique** : les 25 liens logiques « résolus » de
  `MODELE_BASE.xlsx` sont déclarés en `FOREIGN KEY` (utilisés par `check_joins()`).
  `EXPO_ID` n'est volontairement pas déclaré (règle 2.3 : on joint par la clé d'instrument).
- Les descriptions de `MODELE_BASE.xlsx` sont écrites dans `db/limyx.docs.json` (lu par `mschema.py`),
  complétées par `EXTRA_COLUMN_DOCS` pour les colonnes sans description (ex. `MID_RT` = valeur du taux).

### `src/guard.py` - garde d'entrée (avant le modèle)
| Verdict | Exemples | Réponse |
|---|---|---|
| `refus` | utilisateurs de l'application, écriture, comparaison de snapshots, hors domaine | refus, **sans appel au modèle** |
| `hors_livraison` | notations, échéances, limites, valeur de marché des sûretés, PD/LGD, RWA, stress… | raison + ce qui la rendrait traitable, **jamais de chiffre** |
| (rien) | toutes les autres | la question passe au text-to-SQL, avec la section 【Hors livraison】 dans le prompt |

Testée sur les 41 questions d'Ahmed et leurs lectures, plus 15 reformulations : 72/72.

### `src/semantic_guard.py` - garde par le sens (après les mots-clés)
Les mots-clés ne voient que des mots : « Quand les prêts seront-ils remboursés ? » ne contient
ni « échéance » ni « maturité ». La question est transformée en vecteur (bge-m3) et comparée à
des **phrases-types** en deux camps : NON (une liste par notion hors livraison) et OUI (questions
traitables). Elle est bloquée seulement si
`score_NON ≥ GUARD_SEUIL` **et** `score_NON − score_OUI ≥ GUARD_MARGE`.
Le second test évite de bloquer « exposition par pays » parce qu'elle ressemble à « exposition
par notation ». Les refus restent en mots-clés (sécurité). Serveur coupé : garde sautée, avec une
pause de 60 s avant de réessayer (mode dégradé).

### `src/calibrate_guard.py` - régler SEUIL et MARGE
Calcule les similarités une fois pour les questions d'Ahmed et des reformulations (jamais
recopiées dans les phrases-types), essaie toutes les combinaisons et conseille le réglage
avec **0 faux positif** et le maximum de détections.

### `src/ambiguity.py` - questions ambiguës (avant le SQL)
Une question ambiguë (« exposition sur la France » : pays de risque ou de résidence ?) reçoit
une **demande de précision** avec des lectures numérotées ; chaque lecture est une question
reformulée complète, renvoyée telle quelle au text-to-SQL.
1. **Règles** (glossaire Limyx, toujours actives) : BILAN, DEVISE, AGROALIMENTAIRE,
   NOM_CONTREPARTIE, GROUPE, PAYS, EXPOSITION_TOTALE. Certaines vérifient la base :
   `TK_CP02415` n'est ambigu que parce que c'est une tête de groupe (15 membres exposés).
2. **Détecteur LLM** (prompt de type AmbiSQL, `AMBIGUITY_LLM=1`), désactivé par défaut :
   à mesurer avec `bench_text2sql.py` (aucune précision ne doit être demandée sur les 21 questions).

Testé : 69/69 (7 ambiguës détectées, 37 questions claires d'Ahmed + 12 à moi sans fausse alerte).

### `src/check_sql.py` - vérifier mes requêtes écrites à la main
Compare le **résultat** de ma requête au résultat attendu (colonnes libres, ex aequo permutables,
tolérance sur les montants) et affiche l'indice de la question en cas d'erreur.

### `src/mschema.py` - description de la base pour le modèle
Le modèle ne voit jamais les données : il reçoit une description texte au format **M-Schema**
(tables, colonnes, descriptions, valeurs possibles, clés étrangères).

| Fonction | Rôle |
|---|---|
| `DbSchema` | Lit la base une fois : tables, colonnes, clés étrangères, colonnes texte |
| `DbSchema.to_mschema(tables)` | Écrit le M-Schema de toute la base ou seulement des tables choisies |
| `DbSchema.examples_for_column()` | Valeurs réelles d'une colonne (≤ 20 valeurs → « Examples ») |
| `DbSchema.table_doc()` / `column_doc()` | Description métier d'une table / colonne |

### `src/schema_linking.py` - choisir les tables et les valeurs utiles
Avant d'appeler le modèle SQL, on sélectionne ce qui est utile à la question.

| Fonction | Rôle |
|---|---|
| `Embedder.embed()` | Transforme des textes en vecteurs avec **bge-m3** (cache disque) |
| `SchemaLinker.score_tables()` | Score de chaque table : similarité de sens (cosinus) + mots communs + bonus table reliée − malus table technique |
| `SchemaLinker.link()` | Garde les meilleures tables et ajoute les tables « pont » pour les relier (plus court chemin de clés étrangères) |
| `ValueIndex.search()` | Retrouve dans la question les **valeurs réelles** de la base, même avec fautes ou pluriels (« dollar americain » → `'US Dollar'`) |
| `norm()`, `tokens()`, `keywords()` | Normalisation du texte (minuscules, sans accents, mots utiles) |

### `src/text2sql.py` - moteur principal

| Fonction | Rôle |
|---|---|
| `solve()` | **Chef d'orchestre** : linking → prompt → modèle → vérifications → exécution → corrections → réponse |
| `build_prompt()` | Construit le prompt : 7 règles + exemples + M-Schema + valeurs trouvées + question |
| `ask_llm()` | Appelle le modèle sur le serveur Ollama |
| `extract_sql()` | Extrait la requête de la réponse du modèle |
| `validate_sql()` | Sécurité : un seul SELECT, aucun mot interdit, pas de `SELECT *`, pas de commentaire |
| `apply_norm()` | Ajoute `norm()` aux comparaisons de texte (majuscules / accents ignorés) |
| `fix_empty_values()` | `colonne = ''` → `colonne IS NULL` (« aucun », « sans ») |
| `enforce_limit()` | Ajoute ou réduit le `LIMIT` |
| `check_joins()` + `fk_path()` | Refuse une jointure qui n'est pas une clé étrangère et donne le bon chemin |
| `hides_ties()` | Refuse `LIMIT 1` sur « le plus / le moins » (cacherait les ex aequo) |
| `find_unknown_values()` | Signale une valeur qui n'existe pas dans la base |
| `is_hors_base()` | Détecte la réponse « HORS_BASE » |
| `connect()` | Ouvre la base **en lecture seule**, ajoute `norm()`, bloque tout sauf la lecture |
| `run_select()` | Exécute la requête validée et la journalise |
| `log_query()` | Écrit chaque requête dans `logs/queries.log` (traçabilité) |
| `write_answer()` | Fait rédiger la réponse en français par qwen3, sans inventer de chiffres |
| `get_schema()`, `get_linking_tools()` | Chargent une fois le schéma et les outils de linking |
| `set_limits()`, `main()` | Options `--limit` / `--show` et ligne de commande |

---

## 4. Installation et utilisation

```powershell
cd rag_bancaire
python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -r requirements.txt
python src/load_limyx.py                  # charge la livraison Limyx (une seule fois)
python src/check_sql.py --liste           # les 21 questions (+ lectures des ambiguës)
python src/check_sql.py Q01               # vérifie mes_requetes/Q01.sql
python src/check_sql.py --tout            # vérifie toutes mes requêtes
python src/calibrate_guard.py             # règle la garde par le sens (tunnel ouvert)
python src/bench_text2sql.py --details    # NOTE du text-to-SQL sur les questions d'Ahmed (tunnel ouvert)
```

**Fenêtre 1 - tunnel SSH vers le serveur GPU** (à laisser ouverte) :
```powershell
ssh -N -o ServerAliveInterval=60 -L 11435:127.0.0.1:11434 <utilisateur>@<adresse-serveur>
```

**Fenêtre 2 - projet** :
```powershell
python src/text2sql.py                                          # poser des questions
python src/text2sql.py "Combien de contreparties actives ?"     # une question
```

| Option | Rôle | Défaut |
|---|---|---|
| `--model` | Modèle SQL | `qwen2.5-coder:14b` |
| `--db` | Base SQLite à interroger | `db/limyx.db` |
| `--linking on/off` | Schema linking | activé |
| `--limit N` / `--show N` | Lignes renvoyées / affichées | 200 / 10 |
| `--no-answer` | Sans réponse rédigée | - |

---

## 5. Autre base, sécurité, limites

- **Autre base SQLite** : `--db chemin/base.db`. Les descriptions viennent du fichier
  `<base>.docs.json` placé à côté (sinon le modèle n'a que les noms des colonnes).
- **Sécurité** : données fictives, base ouverte en lecture seule, toute requête journalisée.
- **Limites** :
  - SQLite uniquement (PostgreSQL / SQL Server : adapter la connexion et `norm()`) ;
  - aucun système text-to-SQL n'est fiable à 100 % : l'analyste vérifie la requête et la source affichées.
