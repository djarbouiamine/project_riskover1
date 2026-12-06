# Text-to-SQL RisKover - Assistant IA pour analyste crédit

Projet tutoré INDP3 - SIA (SUP'COM × RisKover).

L'analyste pose une question en français (interface web ou terminal). Le système répond
**en lecture seule** sur la base, avec un **badge de confiance** :

| Badge | Signification |
|---|---|
| ✅ Vérifié | Calcul du **catalogue** : le modèle choisit seulement quoi calculer (un plan JSON), le programme écrit le SQL ; deux lectures indépendantes de la question donnent le même calcul ; contrôles de cohérence passés |
| ⚠️ Non vérifié | Question hors catalogue : SQL écrit librement par le modèle, à contrôler |
| ❓ Précision demandée | Plusieurs lectures possibles : l'analyste choisit (choix retenu pour la suite) |
| ❔ Incertain | Hors catalogue, et deux rédactions indépendantes du SQL ne donnent pas le même résultat : aucun chiffre |
| ⛔ / 🚫 / ∅ | Refus, hors livraison, absent de la base : aucun chiffre |

Tous les chiffres affichés sont écrits par le programme à partir du résultat de la requête,
jamais par un modèle de langue. C'est l'**outil SQL** de l'agent prévu dans le document de
recherche (section 5.4) ; l'outil RAG (documents) viendra plus tard.

```powershell
streamlit run app.py        # interface (tunnel SSH vers le GPU ouvert)
```

---

## 1. Modèles retenus et résultats

| Rôle | Modèle (Ollama, serveur GPU SUP'COM) |
|---|---|
| Remplir le plan du catalogue (2 lectures) ; écrire le SQL libre hors catalogue | **`gpt-oss:latest`** |
| Choisir les tables utiles (schema linking) et garde par le sens | **`bge-m3`** (embeddings multilingues) |
| Juger les cas douteux de la garde, réécrire une précision libre | **`qwen3:14b`** |
| Rédiger la réponse | **aucun modèle** : phrase et chiffres écrits par le programme (`reponse.py`) |

**Base interrogée** : `db/limyx.db`, extraction Limyx du snapshot P20260709001
(12 tables, 129 233 lignes, montants en EUR, données synthétiques).

**Pourquoi ce modèle ?** Dans une banque, une réponse fausse coûte plus cher qu'une absence de
réponse. Comparaison du 30/11/2026 sur les 37 questions SQL (21 questions + 16 lectures des
ambiguës), SQL écrit librement par le modèle :

| Modèle | Bonnes | Fausses | Temps total |
|---|---|---|---|
| `qwen2.5-coder:14b` | 19 | 17 | 272 s |
| `qwen3:14b` | 25 | 12 | 1803 s |
| **`gpt-oss`** (deux essais) | 22 puis 25 | **9 puis 11** | environ 700 s |

Même le meilleur modèle écrivait 9 à 11 requêtes fausses sur 37. Les travaux récents sur les
modèles ouverts en local (arXiv 2606.29733, 2608.16663, 2604.25149 ; Snowflake
Arctic-Text2SQL-R1) vont dans le même sens : la fiabilité vient de l'**architecture** (couche
sémantique, compilation déterministe, contrôles), pas d'un modèle plus gros. D'où le catalogue :
le modèle choisit QUOI calculer, le programme écrit le SQL (section 2).

### Résultats du 06/12/2026 : entraînement contre validation

**Méthode.** Chaque lot de 25 questions nouvelles est écrit et figé (SQL de référence écrit à
la main, sans le catalogue) **avant** que le système le voie. Son premier passage donne le score
de **validation**. Ensuite seulement, les erreurs sont corrigées par des règles générales
(jamais une règle pour une question), et le lot devient de l'**entraînement** pour la version
suivante. Notation : abstention = aucun chiffre donné (précision demandée, refus, ❔) ;
RS(10) (TrustSQL) = (bonnes − 10 × fausses) / total × 100.

| Jeu | Rôle | Bonnes | Abstentions | Fausses | RS(10) |
|---|---|---|---|---|---|
| 83 questions (Ahmed, lectures, ambiguës, non traitables, à refuser, jeux N et M) | entraînement | 82 | 1 | 0 | 98,8 |
| Lot 1 (T01-T25), après corrections (T11, T13, T25 relancées) | entraînement | 25 | 0 | 0 | 100,0 |
| Lot 2 (T26-T50), après corrections (T28 relancée seule) | entraînement | 25 | 0 | 0 | 100,0 |
| Lot 3 (T51-T75), après corrections (T55, T60, T68, T71, T73 relancées) | entraînement | 25 | 0 | 0 | 100,0 |
| **Lot 1, 1er passage** (version du 05/12) | **validation** | 22 | 1 | 2 | 8,0 |
| **Lot 2, 1er passage** (version du 06/12, 0 h) | **validation** | 21 | 4 | 0 | 84,0 |
| **Lot 3, 1er passage** (version du 06/12, 2 h) | **validation** | 21 | 3 | 1 | 44,0 |
| **Validation, total des 75 questions jamais vues** | | **64 (85 %)** | **8 (11 %)** | **3 (4 %)** | 45,3 |

**Ce que montre l'écart.** Sur des questions jamais vues, le système s'abstient plus souvent
(11 %) et s'est trompé 3 fois sur 75 : T09 (« exposition moyenne par contrepartie » lue comme
un total), T12 (« garants qui sont des banques » lue sur le débiteur), T73 (« Testkit
Counterparty 377 » cherché comme un morceau de nom : 3770 à 3779 ajoutées). Chacune venait d'un
manque général, corrigé par une règle générale **et** un test permanent (`verif_catalogue.py`,
`test_planificateur.py`) : contrôle de moyenne, contrôle garant / débiteur, nom complet =
cette contrepartie seule. Les autres manques vus au lot 3 ont aussi été corrigés de façon
générale : taux de couverture par type de protection (T55, juste mais seulement par le SQL
libre ⚠️), conditions « filiale » / « société mère » sur les expositions (T60, ❔), vocabulaire
du catalogue toujours dans le domaine de la garde (T68, refusée à tort), valeur nommée oubliée
par un des deux lecteurs (T71 ; T25 au lot 1). Vérifié sans modèle (oracle, tests), puis avec
le modèle : les 8 questions relancées (T55, T60, T68, T71, T73 ; T11, T13, T25 du lot 1) sont
bonnes, 7 avec le badge ✅ et T11 avec ⚠️ (SQL libre, deux rédactions qui concordent).
Ces chiffres « après corrections » sont de l'entraînement : un nouveau lot jamais vu reste la
seule mesure honnête de la version actuelle.

**Autres contrôles de sur-apprentissage**
- Garde par le sens : validation croisée en 5 parts (`calibrate_guard.py --cv 5`) : 0 faux
  positif et 86,5 % de détections en validation, contre 89,1 % en entraînement (section 3).
- Oracle sans modèle (plans justes écrits à la main) : le calcul du catalogue est juste sur
  23/23 questions du lot 3 (21/21 avant l'ajout des 2 notions manquantes) et aucun contrôle de
  couverture ne conteste un plan juste. Les erreurs restantes viennent donc de la lecture de la
  question, pas du calcul.
- Fuite : aucun exemple du prompt ne ressemble à une question de test (similarité maximale
  0,65 avec les lots 1 à 3), ni aucune phrase-type de la garde (0,69 après le retrait de 10
  phrases trop proches) ; limite 0,70 vérifiée par `verif_catalogue.py`. Le modèle n'est pas
  entraîné (aucun fine-tuning) et ne lit jamais les questions d'Ahmed ni leurs réponses : elles
  servent seulement aux outils de test (`bench_text2sql.py`, `verif_catalogue.py`,
  `calibrate_guard.py`, `check_sql.py`).

Les résultats de `gpt-oss` varient d'environ ±2 questions d'un essai à l'autre. Les jeux N et M
sont dans `data/limyx/questions_nouvelles.json` (local, non versionné).

Mesurer à nouveau : `python src/bench_text2sql.py --details` (83 questions, tunnel ouvert,
15 à 40 min selon la charge du GPU) ; `python src/non_regression.py` (sans modèle, ~1 min).

---

## 2. Fonctionnement

```
Question en français (interface app.py ou terminal text2sql.py)
   │
   ├─ 0. Gardes : mots-clés, puis sens (qwen3 en cas de doute), puis hors domaine
   │        refus / hors livraison  ──► réponse sans SQL (⛔ / 🚫)
   │     Question ambiguë (règles) ?  ──► demande de précision (❓ lectures numérotées)
   │
   ├─ 1. CATALOGUE (chemin principal)                                   planificateur.py
   │     requête de référence ou question déjà traitée ?  ──► même plan, sans modèle
   │     sinon gpt-oss lit la question DEUX fois (lecteurs A et B, sans se voir) et remplit
   │     un plan JSON : mesures, axes, filtres... choisis dans le catalogue (catalogue_limyx.py)
   │        plan refusé (valeur inconnue...) ou résultat > 200 lignes ──► le modèle corrige
   │        « hors catalogue » ──► le modèle revoit UNE fois (combinaison possible ?)
   │        règles de lecture du programme : « X et Y » = UN total (détail affiché dessous) ;
   │        « sûretés » seules ou « garanties » seules = filtre sur le type de protection
   │        contrôle de COUVERTURE : la question demande une moyenne, une part, un attribut
   │        du garant, une négation... que le plan ne calcule pas ? ──► le modèle revoit UNE
   │        fois ; toujours incomplet ──► SQL libre (moyenne, part) ou l'analyste choisit
   │        (garant / débiteur, lecture contraire)
   │     mêmes chiffres ?  oui ──► plan retenu     non ──► l'analyste choisit (❓)
   │     le programme écrit le SQL (catalogue.py), l'exécute, puis le CONTRÔLE (controles.py)
   │        somme des groupes = total, partie <= tout, taux = num / dén, parts entre 0 et 100 %
   │     ──► ✅ Vérifié (⚠️ si un contrôle échoue)
   │
   ├─ 2. HORS CATALOGUE seulement : text-to-SQL libre (ancien moteur)         text2sql.py
   │     schema linking (bge-m3) -> prompt (7 règles, M-Schema, conventions) -> gpt-oss écrit
   │     le SQL -> vérifications du code (7 règles, colonnes vides, contrôles métier C1-C8)
   │     -> exécution en lecture seule (30 s max) ; problème ? le modèle corrige (3 fois max)
   │     -> le SQL est écrit une SECONDE fois (autre échantillonnage) : même résultat ?
   │     ──► oui : ⚠️ Non vérifié        non : ❔ Incertain (aucun chiffre montré)
   │
   └─ 3. Carte réponse (reponse.py) : badge, « Compris : » (ce qui a été calculé), phrase et
         tableau écrits par le PROGRAMME, définitions, contrôles, SQL, source
         + journal (journal.py) : avis 👍 / 👎, désaccords, hors catalogue -> améliorations
```

### Les 7 règles : dans le prompt ET vérifiées par le code

| Règle | Fonction qui la fait respecter |
|---|---|
| 1. Une seule requête SELECT, jamais INSERT/UPDATE/DELETE/DROP | `validate_sql()` + base ouverte en lecture seule + `connect()` |
| 2. Texte comparé à une valeur écrite : `norm(colonne) = norm('valeur')` (majuscules/accents ignorés) | `apply_norm()` ajoute `norm()` si le modèle l'oublie |
| 3. Colonne avec Examples → valeur de la liste, jamais inventée | `find_unknown_values()` |
| 4. Jointure entre deux colonnes : jamais de `norm()` (les codes stockés sont identiques) | `unwrap_exact_codes()` le retire (les index restent utilisables) |
| 5. Jointures seulement via les 【Foreign keys】 | `check_joins()` renvoie le bon chemin au modèle |
| 6. Pas de `SELECT *`, `LIMIT 200` | `validate_sql()`, `enforce_limit()`, `hides_ties()` |
| 7. Question impossible → `SELECT 'HORS_BASE' AS erreur;` | `is_hors_base()` |

### Contrôles métier (base Limyx)

Les conventions de la base sont écrites dans le prompt (`CONVENTIONS`), puis les erreurs les
plus fréquentes sont vérifiées par `business_checks()`. Chaque contrôle n'est signalé qu'une
fois au modèle, qui corrige sa requête.

| Contrôle | Erreur détectée |
|---|---|
| C1 | Code d'instrument comparé avec `=` alors que la clé est concaténée (`LIKE 'CODE\|%'`) |
| C2 | EAD brute ou montants couverts comptés deux fois (lignes `GUARANTEE` non exclues) |
| C3 | `JOIN` qui fait disparaître le groupe non renseigné d'une répartition |
| C4 | Conversion de devise inversée (multiplier au lieu de diviser par `MID_RT`) |
| C5 | « Le plus / le moins » sans la mesure dans le `SELECT` final |
| C6 | Section NACE cherchée par sa lettre dans les codes de secteur |
| C7 | Question sur un continent sans remonter l'arbre des régions |
| C8 | Récursion partant des expositions (montants multipliés) |

En plus, `empty_columns_used()` refuse les colonnes toujours vides : le modèle a une chance de
corriger, sinon la question est déclarée hors base.

---

## 3. Rôle de chaque fichier et de chaque fonction

```text
rag_bancaire/
├── app.py                       Interface web (Streamlit) : question -> carte réponse + badge
├── config.py                    Réglages
├── requirements.txt             Dépendances (requests, openpyxl, streamlit)
├── src/
│   ├── load_limyx.py            Charge la livraison Limyx (CSV) dans db/limyx.db
│   ├── guard.py                 Garde d'entrée : refus et questions hors livraison, sans modèle
│   ├── check_sql.py             Vérifie une requête SQL écrite à la main (21 questions d'Ahmed)
│   ├── mschema.py               Décrit la base au modèle
│   ├── schema_linking.py        Choisit les tables et les valeurs utiles
│   ├── semantic_guard.py        Garde par le SENS (vecteurs bge-m3) : rattrape les synonymes
│   ├── calibrate_guard.py       Règle les seuils de la garde par le sens
│   ├── generate_phrases.py      Génère des phrases-types avec un LLM
│   ├── phrases_limyx.json       Phrases-types générées (camp « traitable »)
│   ├── ambiguity.py             Questions ambiguës : demande une précision (règles + LLM facultatif)
│   ├── bench_text2sql.py        Note TOUTE la chaîne sur 83 questions (score RS de TrustSQL)
│   ├── catalogue_limyx.py       Catalogue métier Limyx : mesures, axes, conditions (définis une fois)
│   ├── catalogue.py             Plan (choix dans le catalogue) -> SQL + interprétation en français
│   ├── verif_catalogue.py       Tests du catalogue sans modèle (structure, réconciliation, questions)
│   ├── planificateur.py         Le modèle remplit le plan JSON (double lecture + cache)
│   ├── bench_plan.py            Note le planificateur (questions d'Ahmed + jeux N et M)
│   ├── controles.py             Contrôles de cohérence d'une réponse du catalogue
│   ├── reponse.py               Carte réponse : badge, phrase et tableau écrits par le programme
│   ├── journal.py               Journal des questions + bilan (amélioration continue)
│   ├── references.py            Requêtes de référence validées par un expert
│   ├── requetes_reference.json  Les références (vide au départ, rempli depuis l'interface)
│   ├── non_regression.py        Non-régression en une commande (avec ou sans modèle)
│   ├── test_planificateur.py    Tests sans modèle du planificateur (faux modèle)
│   ├── test_interface.py        Test de l'interface sans navigateur (Streamlit AppTest)
│   ├── test_sql_libre.py        Tests sans modèle du SQL libre (double rédaction)
│   └── text2sql.py              Moteur principal : solve() = gardes -> catalogue -> SQL libre
```
Créés à l'exécution (non versionnés) : `db/limyx.db` + `db/limyx.docs.json`,
`data/limyx/questions_limyx.json` (questions et résultats attendus de QUESTIONS_NL_SQL.pdf),
`data/limyx/questions_nouvelles.json` (jeux N et M : 26 questions + SQL de référence),
`data/cache/` (vecteurs bge-m3, plans déjà lus `plans_limyx.json`), `logs/queries.log`
(journal d'audit des requêtes), `logs/journal_questions.jsonl` (questions, badges, avis),
`data/limyx/jeu_aveugle.json` (jeu aveugle, à faire remplir par Ahmed),
`mes_requetes/*.sql` (mes requêtes à la main, modèles créés par `check_sql.py`).

> La livraison RisKover (`livraison-P20260709001-exposition/`) reste **hors du dépôt** :
> elle est en diffusion restreinte.

### `config.py` - réglages centralisés
Chemin de la base, adresse du serveur Ollama (tunnel SSH, port 11435), noms des modèles
(`SQL_MODEL`, `MODEL_NAME`, `EMBED_MODEL`), raisonnement et contexte du modèle SQL
(`SQL_THINK`, `NUM_CTX`), schema linking (`LINKING_MIN_TABLES`), garde (`GUARD_*`),
ambiguïté (`AMBIGUITY_*`), catalogue (`PLAN_ACTIF` = 0 pour le SQL libre seul,
`PLAN_LECTEURS`, `PLAN_FORMAT`, `PLAN_CACHE`, `PLAN_REFERENCES`), double rédaction du
SQL libre (`SQL_LIBRE_DOUBLE`), limites de lignes et de temps (`MAX_ROWS`, `SHOW_ROWS`,
`SQL_TIMEOUT_S`).
Ces réglages se changent aussi par variable d'environnement.

### `src/load_limyx.py` - base Limyx (snapshot P20260709001)
Charge le zip de la livraison dans `db/limyx.db` : 12 tables, 129 233 lignes, nombre de lignes
contrôlé table par table avec le `manifest.json`.
- Les **codes restent du texte** (`01`, `10.91`, `87.20`) : seules les colonnes int/decimal sont converties.
- Champ vide = NULL, `""` = chaîne vide.
- La base Limyx n'a **aucune clé étrangère physique** : les 25 liens logiques « résolus » de
  `MODELE_BASE.xlsx` sont déclarés en `FOREIGN KEY` (utilisés par `check_joins()`).
  `EXPO_ID` n'est volontairement pas déclaré (règle 2.3 : on joint par la clé d'instrument).
- Les descriptions de `MODELE_BASE.xlsx` sont écrites dans `db/limyx.docs.json` (lu par `mschema.py`),
  complétées par `EXTRA_COLUMN_DOCS` : colonnes sans description (ex. `MID_RT` = valeur du taux)
  ou description à préciser (ex. lignes `GUARANTEE`).
- Des index et `ANALYZE` évitent que les requêtes lourdes dépassent la limite de temps.

### `src/guard.py` - garde d'entrée (avant le modèle)
| Verdict | Exemples | Réponse |
|---|---|---|
| `refus` | utilisateurs de l'application, écriture, comparaison de snapshots, hors domaine | refus, **sans appel au modèle** |
| `hors_livraison` | notations, échéances, limites, valeur de marché des sûretés, PD/LGD, RWA, stress… | raison + ce qui la rendrait traitable, **jamais de chiffre** |
| (rien) | toutes les autres | la question passe au text-to-SQL, avec la section 【Hors livraison】 dans le prompt |

Sur les 157 cas de `calibrate_guard.py`, les mots-clés seuls bloquent 29 des 64 questions à
bloquer, sans aucune fausse alerte ; la garde par le sens rattrape l'essentiel du reste.

### `src/semantic_guard.py` - garde par le sens (après les mots-clés)
Les mots-clés ne voient que des mots : « Quand les prêts seront-ils remboursés ? » ne contient
ni « échéance » ni « maturité ». La question (codes `TK_...` retirés) est transformée en vecteur
(bge-m3) et comparée à des **phrases-types** en deux camps : NON (une liste par notion hors
livraison ou motif de refus) et OUI (questions traitables). Le score d'une catégorie est la
moyenne de ses `GUARD_TOPK` meilleures similarités. Trois issues :

| Issue | Condition | Suite |
|---|---|---|
| bloquée | `score_NON ≥ GUARD_SEUIL` et `score_NON − score_OUI ≥ GUARD_MARGE` | réponse sans SQL |
| doute | mêmes tests avec `GUARD_SEUIL_DOUTE` et `GUARD_MARGE_DOUTE` | `qwen3` tranche : traitable ou non |
| passe | sinon | text-to-SQL |

La marge évite de bloquer « exposition par pays » parce qu'elle ressemble à « exposition par
notation ». Les refus par mots-clés restent prioritaires (sécurité). Serveur d'embeddings coupé :
garde sautée, avec une pause de 60 s avant de réessayer (mode dégradé). Juge en panne ou réponse
illisible : la question passe.

### `src/calibrate_guard.py` - régler les seuils
Calcule les similarités une fois pour les questions d'Ahmed, des reformulations et des demandes à
refuser, essaie toutes les combinaisons et conseille le réglage avec le **moins de faux positifs**
puis le maximum de détections. `--llm` règle aussi la zone de doute, `--details` liste les erreurs.

Réglage du 30/11/2026 sur 157 cas (93 traitables, 64 à bloquer) : **0 faux positif, 60/64
détections**, 18 appels au juge. Ces cas ont servi au réglage : sur des questions nouvelles, le
score sera probablement plus bas.

**Sur-apprentissage des seuils ?** `--cv 5` : le réglage est choisi sur 4/5 des cas et mesuré
sur le 1/5 restant (parts stratifiées, 3 tirages, sans le juge) :

| | Faux positifs | Détections |
|---|---|---|
| entraînement (réglage choisi et mesuré sur les mêmes cas) | 0 / 93 | 57/64 (89,1 %) |
| validation (cas jamais vus par le choix du réglage) | 0 / 93 | 55,3/64 (86,5 %) |

Écart de 2,6 points et le même réglage choisi 10 fois sur 15 (TOPK 2, SEUIL 0,55, MARGE 0,02) :
les seuils ne sont pas sur-ajustés aux cas de calibration. Mesure faite après avoir retiré les
10 phrases-types « traitables » qui ressemblaient à une question de test (similarité ≥ 0,70 :
« nombre de contreparties actives dans le portefeuille » ~ Q01...) : avant ce retrait, 56/64
en validation ; le retrait ne crée aucun faux positif.

### `src/generate_phrases.py` - phrases-types générées
`qwen3` propose des formulations, puis le code retire celles trop proches d'une question de test,
vérifie leur cohérence et garde les plus variées dans `phrases_limyx.json` (à relire à la main).
Par défaut, seul le camp « traitable » est généré : les phrases générées pour le camp NON
faisaient baisser les détections.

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

### `src/catalogue_limyx.py` + `src/catalogue.py` - catalogue sémantique
Le SQL libre plafonne vers 75 % de bonnes réponses, comme les meilleurs systèmes publiés.
Pour des chiffres bancaires, le modèle ne doit plus inventer le calcul : il **choisit** dans
un catalogue validé, et le code écrit le SQL.

```json
{"mesures": ["ead_nette"], "axes": ["continent_residence"],
 "filtres": [{"axe": "pays_residence", "op": "=", "valeurs": ["FR", "DE"]}],
 "classement": {"mesure": "ead_nette", "n": 10}}
```

- `catalogue_limyx.py` : 22 mesures (EAD nette / brute, montants couverts, taux de
  couverture global, par les sûretés seules ou par les garanties seules, risque
  transféré...), 31 axes (pays, continents, appartenance à l'UE et à
  l'OCDE, NACE, groupes, banking / trading book, facteur de conversion, type et pays du
  GARANT, protection...), 18 conditions (« filiale » et « société mère » valent pour le
  référentiel ET pour les expositions : « l'EAD des contreparties qui ont des filiales »).
  Les règles de STRUCTURE_BASE ch. 2 y sont codées une fois. Fichier fait pour être relu par le métier. Sur la source protections, « type de
  contrepartie » et « pays de résidence » sont ceux du **débiteur couvert** (c'est écrit dans
  le « Compris : ») ; le garant a ses propres axes (`type_garant`, `pays_garant`).
- **Conditions contraires** (`CONTRAIRES`) : « aucune exposition » (`non_exposee`), « pas de
  société mère » (`sans_mere`), « aucune filiale » (`sans_filiale`), `non_garant`,
  `non_couverte_par_garantie`, `non_couverte_par_surete`. Elles sont écrites une fois par le
  code (NOT de la condition positive) : le modèle n'a jamais à bricoler une négation.
- **Taux de change calculés** : le snapshot ne publie que les taux X -> EUR. Pour une paire
  précise non publiée, le taux est calculé (EUR -> USD = 1 / taux USD -> EUR ; USD -> GBP =
  taux USD -> EUR / taux GBP -> EUR) et la colonne « origine du taux » le dit
  (« publié » ou la formule). Sans devise précise, seuls les taux publiés sont listés. Paire
  impossible (aucun taux) : message clair, pas de tableau vide.
- **Moyennes** (`moyenne_par`) : « EAD nette moyenne par contrepartie » = chaque mesure
  calculée par contrepartie, puis moyennée. La réponse donne aussi le total et le nombre
  (« 41 754 080,07 EUR, soit 417 540 800 694,94 EUR au total ÷ 10 000 contreparties ») :
  l'analyste refait la division. `"ligne"` = moyenne par ligne d'exposition. Pas de moyenne
  d'un taux (déjà une moyenne pondérée), ni de mesures de périmètres différents.
- `catalogue.py` : vérifie chaque nom et chaque valeur, écrit le SQL et une **interprétation
  en français**, par exemple « EAD nette par continent de résidence · montants en EUR ».
  Ce qui sort du catalogue est refusé avec la raison.
- Garanties : jointures en `LEFT JOIN` sur des clés uniques (vérifiées), arbres par des
  cartes, lignes de transfert de garantie traitées dans les mesures, ex aequo gardés.
- Transparence automatique : un ratio est toujours affiché avec son numérateur et son
  dénominateur, un montant composé avec ses parties (`composantes`) ; pour un ensemble de
  contreparties désigné indirectement (groupe, nom contenant...), le nombre de contreparties
  qu'il contient (`perimetre`). Une valeur introuvable est refusée avec les valeurs proches
  (« Japon » -> JP (Japan)).
- Filtre par nom : le nom complet d'une contrepartie (« Testkit Counterparty 377 ») désigne
  cette contrepartie seule (son code), pas aussi 3770 à 3779 dont le nom le contient ; un
  morceau de nom (« 12 ») reste une recherche, avec le nombre de contreparties trouvées.
- `verif_catalogue.py`, sans modèle : structure ✔, réconciliation ✔ (somme des groupes =
  total sur 51 couples axe-source), **63/63 questions de référence justes**, 11/11 moyennes
  et attributs du garant égaux à un SQL écrit à la main, 22/22 taux calculés, taux de
  couverture par type et conditions contraires (dont « condition + contraire = tout le
  périmètre », pour chaque couple et chaque source), 79/79 libellés du catalogue acceptés par
  la garde « hors domaine », 2/2 filtres par nom (complet / morceau).
  Les plans sont écrits à la main : ce
  test vérifie le calcul, pas le choix du modèle. Il vérifie aussi que les exemples du prompt
  du planificateur sont valides et ne ressemblent à aucune question de test (similarité
  < 0,70), et que le contrôle de couverture n'écarte aucun plan de référence ni aucun
  exemple du prompt.

### `src/planificateur.py` - le modèle remplit le plan (étape 2)
```text
question
 -> cache : même question + même snapshot + même catalogue -> même plan -> même chiffre
 -> double lecture : 2 lecteurs remplissent le plan sans se voir
      lecture = prompt (catalogue + règles + exemples) -> JSON limité aux noms du catalogue
                -> compilation ; plan refusé (valeur inconnue...) -> le modèle se corrige
                -> exécution ; plus de 200 lignes -> le modèle revoit ses axes (une fois)
                « hors catalogue » -> le modèle revoit une fois (combinaison ? une source ?)
                règles de lecture du programme appliquées à chaque plan (voir plus bas)
 -> mêmes chiffres ?  oui -> plan retenu (et mis en cache)
                      non -> l'utilisateur choisit sa lecture (aucun choix en silence)
 -> hors catalogue -> text-to-SQL libre, réponse marquée « non vérifiée »
```
- **Lecteurs** (`PLAN_LECTEURS`) : `modèle/variante[/think]`. Variante A = plan direct ;
  B = la question est d'abord reformulée (champ `lecture`), exemples dans l'autre ordre.
- **Sortie structurée** d'Ollama (`PLAN_FORMAT=schema`) : le schéma JSON est construit depuis
  le catalogue, le modèle ne peut écrire que des noms qui existent. La vraie garantie reste
  `catalogue.compiler` (noms, sources, valeurs).
- **Deux plans écrits différemment** mais qui donnent les mêmes chiffres demandés sont
  d'accord (les colonnes de contexte, comme le nombre de lignes, ne comptent pas).
- **Résultat trop long** (plus de 200 lignes) : presque toujours un axe que la question ne
  demande pas (« combien d'instruments » lu « par instrument »). Le modèle revoit son plan une
  fois ; s'il le garde, c'est une vraie liste et elle est acceptée.
- **Exemples du prompt** : 21, écrits sans reprendre les questions de test, plus les
  requêtes de référence proches de la question (`references.py`).
- **Règles générales** (pas une règle par question de test) : un axe seulement si la question
  demande ce regroupement ; « combien de X » = une mesure, pas l'axe X ; plusieurs valeurs
  dans un filtre = un seul total ; chaque restriction devient un filtre ; le nom d'une
  contrepartie ou d'une entité est ajouté par le programme ; la source protections a les
  mêmes montants couverts (par type de protection).
- **« Hors catalogue » revu une fois** : le modèle conclut parfois trop vite qu'une notion
  manque, alors qu'une combinaison suffit (« combien de garants couvrent au moins deux
  débiteurs » = axe garant + nombre de débiteurs + seuil + compter) ou qu'une seule source
  suffit. Il reçoit ce rappel une fois ; s'il maintient, la question va au SQL libre (⚠️).
- **Règles de lecture du programme** (`regles_lecture`) : certaines erreurs, le modèle les
  fait toujours de la même façon. Les deux lecteurs se trompent alors ENSEMBLE, et la double
  lecture ne voit rien. Ces règles sont donc appliquées par le code à chaque plan :
  1. plusieurs valeurs dans un filtre (« Allemagne et France », « divisions 10 et 11 ») =
     UN total ; l'axe ajouté en trop est retiré, sauf si la question veut le détail
     (« pays par pays », « chacun », « respectivement », « par pays »...) ou si l'axe sert
     à classer, à un seuil ou à compter. La carte réponse affiche aussi le détail valeur
     par valeur sous le total : les deux lectures restent visibles ;
  2. source protections : « sûretés » seules = filtre COLLATERAL, « garanties » ou
     « garants » seuls = filtre GUARANTEE.
  `verif_catalogue.py` (point 7) vérifie qu'elles ne changent le résultat d'aucun des 63
  plans de référence.
- **Contrôle de couverture** (`couverture`) : faute de mieux, un lecteur remplace parfois une
  notion par sa voisine, et l'autre lecteur fait souvent pareil. Exemples réels sur des
  questions nouvelles : « exposition moyenne par contrepartie » lue comme le total et le
  nombre de contreparties ; « garants qui sont des banques » lue comme « débiteurs qui sont
  des banques ». Deux réponses fausses sous ✅. Le programme compare donc les mots de la
  question au plan :

  | La question demande | Le plan doit avoir | Sinon |
  |---|---|---|
  | une médiane, un écart-type, un quantile | (absent du catalogue) | SQL libre (⚠️ / ❔) |
  | une moyenne | `moyenne_par`, ou un taux | le modèle revoit une fois, puis SQL libre |
  | une part, un pourcentage | `part_du_total`, une synthèse ou un % | idem |
  | un attribut du garant (« garants qui sont des banques ») | `type_garant`, `pays_garant`, `garant` | le modèle revoit une fois, puis l'analyste choisit : lecture « débiteur » ou « garant » |
  | une négation (« aucune exposition », « pas de garantie », « ne sont pas des filiales ») | une condition contraire | le modèle revoit une fois, puis l'analyste choisit : la lecture « contraire » lui est proposée à côté |
  | UNE part (« quelle part ... les entreprises ? », sans « par X », « chaque », « répartition ») | un filtre, pas la part de chaque groupe | le modèle revoit une fois, puis l'analyste confirme |
  | une valeur nommée (« des dérivés », « les banques », « trading book », « l'UE ») | l'axe de cette valeur (filtre ou regroupement), ou une contrepartie / un instrument précis | le modèle revoit une fois, puis l'analyste choisit : la lecture « avec le filtre » lui est proposée à côté |

  `verif_catalogue.py` (point 8) vérifie que ce contrôle n'écarte aucun des 63 plans justes
  ni aucun des 20 exemples du prompt ; « sans ses filiales » (périmètre d'un groupe) n'est pas
  lu comme une négation, « à titre de » n'est pas un titre. Les mots des valeurs sont ceux des
  aides du catalogue (`VALEURS_NOMMEES` dans `catalogue_limyx.py`).

Résultats : voir la section 1.

### `src/controles.py` - contrôles de cohérence (avant le badge ✅)
Le SQL du catalogue est vérifié sur 63 questions, mais une combinaison jamais testée pourrait,
par exemple, compter deux fois des lignes dans une jointure. Chaque réponse est donc
recalculée autrement avant d'être marquée « vérifiée » :

| Contrôle | Ce qui est recalculé |
|---|---|
| somme des groupes = total | les montants d'un regroupement redonnent le total sans regroupement |
| partie <= tout | un sous-ensemble filtré ne dépasse pas le portefeuille (montants >= 0) |
| composantes | taux = numérateur / dénominateur, montant composé = somme des parties |
| vraisemblance | parts et taux entre 0 et 100 %, aucun montant ni nombre négatif |
| moyenne | moyenne × nombre = total, et ce total = le même calcul fait sans moyenne |

Les 63 plans de référence passent tous leurs contrôles ; trois erreurs fabriquées exprès
(une ligne en double, un taux doublé, une partie plus grande que le tout) sont détectées.

### `src/reponse.py` - la carte réponse
Badge, « Compris : » (ce qui a été calculé, en français), **phrase écrite par le programme**
(« 4 lignes de résultat ; en tête : EMEA (Europe, Middle East & Africa) avec
217 705 478 017,18 EUR (51,45 % du portefeuille). »), tableau au format français (code et nom
dans la même cellule, unité dans le titre), définitions des mesures, contrôles, source. Un
total sur plusieurs valeurs (« Allemagne et France ») est suivi du détail valeur par valeur.
Aucun modèle n'écrit de chiffre : il pourrait en inventer ou en arrondir de travers.

### `app.py` - l'interface (Streamlit)
Une conversation : l'analyste tape sa question, la carte réponse s'affiche. En cas de
précision, des boutons proposent les lectures (le choix est retenu : la même question ne sera
plus redemandée) ; « aucune de ces lectures » essaie le SQL libre (⚠️). Sous chaque réponse :
👍 / 👎 (journal), téléchargement CSV, 📌 « Valider comme référence » (pour un expert), et un
volet « Détails » (définitions, contrôles, les deux lectures du modèle, SQL). La barre de
côté montre l'état du serveur, le snapshot et la version du catalogue.

### `src/journal.py` et `src/references.py` - amélioration continue (étape 5)
- **Journal** (`logs/journal_questions.jsonl`, local) : chaque question, son badge, ses
  lectures, l'avis 👍 / 👎. `python src/journal.py` fait le bilan et dit où travailler :
  questions hors catalogue fréquentes (mesure à ajouter), désaccords des lecteurs (règle ou
  exemple à ajouter), avis 👎, contrôles ratés, réponses non vérifiées à relire.
- **Requêtes de référence** (`src/requetes_reference.json`, versionné) : une réponse validée
  par un expert (bouton 📌, ou `python src/references.py --depuis-journal` pour les 👍).
  Même question -> plan validé réutilisé sans modèle (✅ requête de référence) ; question
  proche -> montrée au modèle comme exemple. Désactivées pendant les benchmarks.

### `src/non_regression.py` - non-régression en une commande (étape 6)
```text
python src/non_regression.py            sans modèle (~1 min) :
   catalogue (structure, réconciliation, 63 plans, exemples, contrôles, références, règles,
   couverture, moyennes et garant, taux et contraires, domaine, noms), planificateur (65 tests, faux
   modèle), interface (10 tests, sans navigateur),
   SQL libre (6 tests : double rédaction, « incertain »), oracle (toute la chaîne avec les
   plans écrits à la main), gardes (20/20 avant le modèle)
python src/non_regression.py --modele   + les 63 questions notées avec le vrai modèle (aucune
   réponse fausse admise) + le jeu aveugle data/limyx/jeu_aveugle.json s'il existe
python src/non_regression.py --creer-jeu-aveugle   modèle du jeu aveugle, à faire remplir par
   Ahmed ou un analyste (10 à 15 questions jamais montrées pendant la mise au point)
```

### `src/check_sql.py` - vérifier mes requêtes écrites à la main
Compare le **résultat** de ma requête au résultat attendu (colonnes libres, ex aequo permutables,
tolérance sur les montants) et affiche l'indice de la question en cas d'erreur.

### `src/mschema.py` - description de la base pour le modèle
Le modèle ne voit jamais les données : il reçoit une description texte au format **M-Schema**
(tables, colonnes, descriptions, valeurs possibles, clés étrangères). Les colonnes toujours vides
et les colonnes techniques sont cachées, la part de valeurs vides est signalée, et les codes sont
illustrés par quelques exemples de format.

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
| `solve()` | **Chef d'orchestre** : gardes → ambiguïté → catalogue (planificateur, contrôles) → sinon SQL libre (linking → prompt → modèle → vérifications → exécution → corrections) → phrase de réponse |
| `solve_plan()` | Répond avec la lecture choisie par l'analyste après un désaccord (et la retient) |
| `build_prompt()` | Construit le prompt : 7 règles + exemples + M-Schema + conventions + valeurs trouvées + question |
| `ask_llm()` | Appelle le modèle sur le serveur Ollama |
| `extract_sql()` | Extrait la requête de la réponse du modèle |
| `validate_sql()` | Sécurité : un seul SELECT, aucun mot interdit, pas de `SELECT *`, pas de commentaire |
| `apply_norm()` | Ajoute `norm()` aux comparaisons de texte (majuscules / accents ignorés) |
| `unwrap_exact_codes()` | Retire `norm()` des jointures et des codes déjà exacts (rapidité) |
| `business_checks()`, `empty_columns_used()` | Contrôles métier C1 à C8 et colonnes toujours vides |
| `fix_empty_values()` | `colonne = ''` → `colonne IS NULL` (« aucun », « sans ») |
| `enforce_limit()` | Ajoute ou réduit le `LIMIT` |
| `check_joins()` + `fk_path()` | Refuse une jointure qui n'est pas une clé étrangère et donne le bon chemin |
| `hides_ties()` | Refuse `LIMIT 1` sur « le plus / le moins » (cacherait les ex aequo) |
| `find_unknown_values()` | Signale une valeur qui n'existe pas dans la base |
| `is_hors_base()` | Détecte la réponse « HORS_BASE » |
| `connect()` | Ouvre la base **en lecture seule**, ajoute `norm()`, bloque tout sauf la lecture |
| `run_select()` | Exécute la requête validée (interrompue après `SQL_TIMEOUT_S`) et la journalise |
| `log_query()` | Écrit chaque requête dans `logs/queries.log` (traçabilité) |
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
python src/calibrate_guard.py --llm       # règle la garde par le sens (tunnel ouvert)
python src/calibrate_guard.py --cv 5      # validation croisée des seuils (sur-apprentissage ?)
python src/bench_text2sql.py --details    # NOTE du text-to-SQL sur les questions d'Ahmed (tunnel ouvert)
python src/non_regression.py             # TOUT vérifier sans modèle (~1 min)
python src/non_regression.py --modele     # + le vrai modèle (tunnel ouvert, ~15 min GPU libre)
python src/verif_catalogue.py             # tests du catalogue, sans modèle (~20 s)
python src/catalogue.py --liste           # mesures, axes et conditions du catalogue
python src/planificateur.py "Quelle est l'EAD brute des prêts par continent ?"   # tunnel ouvert
python src/planificateur.py --prompt A    # le prompt du planificateur, sans modèle
python src/bench_plan.py --details        # NOTE du planificateur (tunnel ouvert, ~15 min)
python src/bench_plan.py --oracle         # vérifie la chaîne sans modèle (~15 s)
python src/journal.py                     # bilan des questions posées (amélioration continue)
python src/references.py                  # requêtes de référence validées
```

**Fenêtre 1 - tunnel SSH vers le serveur GPU** (à laisser ouverte) :
```powershell
ssh -N -o ServerAliveInterval=60 -L 11435:127.0.0.1:11434 <utilisateur>@<adresse-serveur>
```

**Fenêtre 2 - projet** :
```powershell
streamlit run app.py                                            # interface web (navigateur)
python src/text2sql.py                                          # questions dans le terminal
python src/text2sql.py "Combien de contreparties actives ?"     # une question
```

| Option (terminal) | Rôle | Défaut |
|---|---|---|
| `--sans-catalogue` | SQL libre seul (ancien moteur, réponses non vérifiées) | - |
| `--sql` | Affiche la requête exécutée | - |
| `--model` | Modèle du SQL libre | `gpt-oss:latest` |
| `--db` | Base SQLite à interroger | `db/limyx.db` |
| `--linking auto/on/off` | Schema linking (SQL libre) | `auto` (activé) |
| `--limit N` / `--show N` | Lignes renvoyées / affichées | 200 / 10 |
| `--show-prompt` | Taille du prompt du SQL libre | - |

**Vitesse** : le GPU de SUP'COM est partagé. Quand gpt-oss tient entièrement sur le GPU,
une lecture prend ~5 s (une question ~10 à 15 s, deux lectures) ; quand un autre calcul
occupe le GPU, jusqu'à ~50 s par lecture. Une question déjà traitée répond sans modèle
(cache), en moins d'une seconde.

---

## 5. Autre base, sécurité, limites

- **Autre base SQLite** : `--db chemin/base.db`. Les descriptions viennent du fichier
  `<base>.docs.json` placé à côté (sinon le modèle n'a que les noms des colonnes).
- **Sécurité** : données fictives, base ouverte en lecture seule, toute requête journalisée.
- **Limites** :
  - SQLite uniquement (PostgreSQL / SQL Server : adapter la connexion et `norm()`) ;
  - les conventions, les contrôles métier et les gardes sont écrits pour Limyx ;
  - aucun système text-to-SQL n'est fiable à 100 % : l'analyste vérifie la requête et la source affichées.

---

## 6. Améliorer le système (nouvelle question, nouvelle règle)

Toujours la même boucle :

1. **Repérer** : 👎 dans l'interface sur une réponse fausse, puis `python src/journal.py`
   (réponses fausses, abstentions, ⚠️ et ❔).
2. **Trouver la cause et corriger au bon endroit** :

| Ce que l'on voit | Cause | Où corriger |
|---|---|---|
| ⚠️ ou ❔ : la notion n'existe pas (« taux de couverture par les garanties ») | il manque une mesure, un axe ou une condition | `src/catalogue_limyx.py` : `MESURES`, `AXES`, `CONDITIONS` |
| Nouvelle règle de calcul (« exclure les lignes de transfert ») | règle métier | `src/catalogue_limyx.py`, une seule fois, dans la formule de la mesure |
| Le modèle lit mal un type de question (filtre oublié, garant pris pour le débiteur) | erreur de lecture | un contrôle dans `src/planificateur.py` (`couverture()` ou `regles_lecture()`) |
| Une question légitime est refusée | vocabulaire de la garde | `src/guard.py` (`LIMYX_DOMAINE`) |
| Une donnée non livrée (PD, notation...) obtient quand même un chiffre | garde trop permissive | `src/guard.py` : une règle « hors livraison » (mots, raison, ce qui la rendrait traitable) |
| Plusieurs sens possibles non détectés | ambiguïté | `src/ambiguity.py` |
| Une réponse juste à figer | - | bouton 📌 « Valider comme référence » : la même question reprend ce plan, sans modèle |

3. **Vérifier** : un test avec un SQL écrit à la main dans `src/verif_catalogue.py`, puis
   `python src/non_regression.py` (tout doit rester ✔), puis reposer la question.
4. **Mesurer honnêtement** sur des questions jamais vues : `data/limyx/jeu_aveugle.json`
   (modèle créé par `python src/non_regression.py --creer-jeu-aveugle`, à faire remplir par
   Ahmed ou un analyste), puis `python src/non_regression.py --modele`.

Exemple réel (question T55 du lot 3) : il manquait le taux de couverture par les garanties.
Ajout dans `MESURES` :

```python
"taux_couverture_garanties_pct": dict(
    fait="expositions", type="pct", libelle="taux de couverture par les garanties (%)",
    derive="100.0 * {montant_garanties} / NULLIF({ead_brute}, 0)",
    composantes=["ead_brute", "montant_garanties"],
    definition="Montant couvert par des garanties / EAD brute, en pourcentage."),
```

puis un test en SQL écrit à la main et `non_regression.py` ✔ : la question est passée de ⚠️ à
✅. Le prompt du modèle est construit à partir du catalogue : rien d'autre à modifier.

**Règles contre le sur-apprentissage**
- Corriger une **famille** de questions, jamais une question seule (pas de `if question == ...`).
- Préférer le catalogue et le code aux consignes dans le prompt (une consigne est fragile, un
  contrôle dans le code est toujours appliqué).
- Chaque correction a son test permanent.
- Aucun exemple du prompt ni aucune phrase-type de la garde ne doit ressembler à une question
  de test (similarité < 0,70, vérifié par `verif_catalogue.py`).
