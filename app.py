"""
Interface RisKover : une question sur les expositions -> une reponse verifiee.

Lancer (tunnel SSH vers le GPU de SUP'COM ouvert) :
    streamlit run app.py

Chaque reponse porte un badge :
    ✅ Verifie        calcul du catalogue, deux lectures d'accord, controles passes
    ⚠️ Non verifie    question hors catalogue : SQL ecrit librement par le modele (deux
                     redactions qui donnent le meme resultat)
    ❔ Incertain      hors catalogue, les deux redactions different : aucun chiffre
    ❓ Precision      plusieurs lectures possibles : l'analyste choisit (choix retenu)
    ⛔ / 🚫 / ∅       refus, hors livraison, absent de la base (aucun chiffre)

Carte reponse, dans l'ordre de lecture : badge -> « Compris » (ce qui a ete calcule, a lire
AVANT le chiffre) -> reponse -> tableau -> actions -> details (definitions, controles, SQL).
"""
from __future__ import annotations

import csv
import html
import io
import sys
import time
import uuid
from pathlib import Path

import requests
import streamlit as st

BASE_DIR = Path(__file__).resolve().parent
if str(BASE_DIR) not in sys.path:
    sys.path.insert(0, str(BASE_DIR))

import config  # noqa: E402
from src import ambiguity, journal, planificateur, references, reponse, text2sql  # noqa: E402

st.set_page_config(page_title="RisKover · expositions Limyx", page_icon="🏦", layout="wide")

EXEMPLES = [
    "Quelle est l'exposition brute par type d'instrument ?",
    "Quels sont les cinq pays de risque avec la plus forte exposition nette ?",
    "Quel est le taux de couverture des prêts aux entreprises ?",
    "Combien de contreparties actives sont résidentes en Italie ?",
    "Quel est le taux de change de l'euro vers la livre sterling ?",
    "Quel est le chiffre d'affaires moyen des clients ?",
]
# couleur du badge (directive markdown :couleur-badge[...] de Streamlit)
COULEUR = {"✅": "green", "☑️": "blue", "⚠️": "orange", "❓": "blue", "❔": "orange",
           "⛔": "red", "🚫": "red", "∅": "gray", "✘": "red"}
LEGENDE = ("verifie", "lecture_simple", "non_verifie", "precision", "incertain",
           "hors_livraison", "refus")

st.markdown("""
<style>
  .block-container {padding-top: 1.5rem; max-width: 1100px;}
  #MainMenu, footer {visibility: hidden;}
  /* en-tete */
  .rk-hero {background: linear-gradient(120deg, #14213D 0%, #1E4FD8 100%); color: #fff;
            border-radius: 16px; padding: 1.4rem 1.8rem; margin-bottom: 1.2rem;}
  .rk-hero h1 {color: #fff; font-size: 1.7rem; margin: 0 0 .3rem 0; padding: 0;}
  .rk-hero p {color: #DCE6FF; margin: 0; font-size: .95rem;}
  .rk-pastilles {margin-top: .8rem;}
  .rk-pastilles span {display: inline-block; background: rgba(255,255,255,.14);
            border: 1px solid rgba(255,255,255,.25); border-radius: 999px;
            padding: .15rem .7rem; margin: 0 .35rem .35rem 0; font-size: .8rem;}
  /* cartes */
  [data-testid="stVerticalBlockBorderWrapper"] {background: #fff; border-radius: 14px;
            box-shadow: 0 1px 3px rgba(20,33,61,.08);}
  [data-testid="stChatMessage"] {background: transparent; padding: .3rem 0;}
  .rk-chiffre {font-size: 1.25rem; font-weight: 600; color: #14213D; line-height: 1.5;
            border-left: 4px solid #1E4FD8; padding: .2rem 0 .2rem .8rem; margin: .6rem 0;}
  .rk-compris {background: #EEF3FF; border-radius: 10px; padding: .55rem .8rem;
            font-size: .92rem; color: #24365F; margin: .5rem 0;}
  .rk-titre-section {font-size: .8rem; text-transform: uppercase; letter-spacing: .06em;
            color: #6B7A99; margin: .4rem 0 .3rem 0;}
  /* boutons */
  .stButton button {border-radius: 10px;}
  [data-testid="stExpander"] summary p {font-size: .9rem;}
  /* barre laterale */
  [data-testid="stSidebar"] {background: #FFFFFF; border-right: 1px solid #E3E8F0;}
  .rk-etat {border-radius: 10px; padding: .5rem .75rem; font-size: .88rem; font-weight: 500;}
  .rk-ok {background: #E7F7EE; color: #11663A;}
  .rk-ko {background: #FDECEC; color: #A11B1B;}
  .rk-warn {background: #FFF4E0; color: #8A5300;}
</style>""", unsafe_allow_html=True)


# =============================================================================
#  Etat de la session
# =============================================================================
if "historique" not in st.session_state:
    st.session_state.historique = []          # [{id, question, res, duree, origine, avis}]
if "a_traiter" not in st.session_state:
    st.session_state.a_traiter = None         # action en attente (question, choix...)


@st.cache_data(ttl=30, show_spinner=False)
def etat_serveur() -> tuple:
    """(joignable, modeles manquants)."""
    try:
        r = requests.get(f"{config.OLLAMA_URL}/api/tags", timeout=4)
        noms = {m["name"] for m in r.json().get("models", [])}
    except requests.exceptions.RequestException:
        return False, []
    voulus = {l.modele for l in planificateur.lecteurs_config()} | {config.SQL_MODEL}
    return True, sorted(m for m in voulus if m not in noms and f"{m}:latest" not in noms)


@st.cache_data(show_spinner=False)
def empreinte() -> str:
    return planificateur.empreinte(text2sql.DB_PATH)


def demander(action: dict) -> None:
    """Met une action en attente (question, choix d'une lecture...) et relance la page."""
    st.session_state.a_traiter = action
    st.rerun()


# =============================================================================
#  Calcul d'une reponse
# =============================================================================
def executer(action: dict) -> None:
    """action = {type: question | plan | sans_catalogue, question, origine[, plan]}"""
    debut = time.time()
    question = action["question"]
    try:
        if action["type"] == "plan":
            res = text2sql.solve_plan(question, action["plan"])
        elif action["type"] == "sans_catalogue":
            res = text2sql.solve(question, plan=False)
        else:
            res = text2sql.solve(question)
    except requests.exceptions.ConnectionError:
        st.session_state.erreur = (
            f"Serveur Ollama injoignable ({config.OLLAMA_URL}). Ouvrez le tunnel SSH vers le "
            "GPU de SUP'COM (laissez le terminal ouvert), puis reposez la question.")
        return
    except requests.exceptions.RequestException as e:
        st.session_state.erreur = f"Le serveur du modèle a répondu par une erreur : {e}"
        return
    entree = {"id": uuid.uuid4().hex[:10], "question": question, "res": res,
              "duree": round(time.time() - debut, 1), "origine": action.get("origine"),
              "avis": None}
    st.session_state.historique.append(entree)
    journal.ecrire(entree["id"], res, entree["duree"], origine=action.get("origine"))


# =============================================================================
#  Carte reponse
# =============================================================================
def csv_resultat(res: dict) -> bytes:
    tampon = io.StringIO()
    w = csv.writer(tampon, delimiter=";")
    w.writerow(res["cols"])
    w.writerows(res["rows"])
    return tampon.getvalue().encode("utf-8-sig")


def bandeau(res: dict) -> None:
    """Badge de confiance (couleur) et ce qu'il garantit."""
    symbole, titre, explication = reponse.badge(res)
    st.markdown(f":{COULEUR.get(symbole, 'gray')}-badge[{symbole} {titre}] "
                f":gray[{explication}]")


def choix_lectures(entree: dict, derniere: bool) -> None:
    """Plusieurs lectures : l'analyste choisit (boutons grises une fois la suite affichee)."""
    res = entree["res"]
    st.markdown(f"**{res.get('question_a_poser', '')}**")
    for i, l in enumerate(res.get("lectures", [])):
        if st.button(f"{i + 1}. {l.get('label') or l.get('question')}",
                     key=f"{entree['id']}_choix_{i}", width="stretch", disabled=not derniere):
            if l.get("plan"):        # lecture du catalogue : son plan est execute tel quel
                demander({"type": "plan", "plan": l["plan"], "question": res["question"],
                          "origine": f"choix {i + 1}"})
            else:                    # lecture reformulee (question ambigue) : reposee
                demander({"type": "question", "question": l["question"],
                          "origine": f"lecture {i + 1}"})
    if res.get("regle") == "DOUBLE_LECTURE":
        if st.button("Aucune de ces lectures : essayer sans catalogue (non vérifié)",
                     key=f"{entree['id']}_libre", disabled=not derniere):
            demander({"type": "sans_catalogue", "question": res["question"],
                      "origine": "aucune lecture"})
    if res.get("raison_precision"):
        st.caption(f"Pourquoi cette question vous est renvoyée : {res['raison_precision']}")
    libre = st.text_input("… ou précisez avec vos mots :", key=f"{entree['id']}_texte",
                          disabled=not derniere)
    if libre and derniere:
        q2 = ambiguity.rewrite(res["question"], res.get("question_a_poser", ""), libre,
                               text2sql.ask_llm)
        demander({"type": "question", "question": q2, "origine": "précision libre"})


def actions(entree: dict) -> None:
    """Avis 👍 / 👎 (journal), CSV, validation comme reference (expert)."""
    res = entree["res"]
    c1, c2, c3, c4, _ = st.columns([.55, .55, 1.1, 2.6, 4], gap="small")
    for col, cle, symbole, aide in ((c1, "bon", "👍", "La réponse est juste"),
                                    (c2, "faux", "👎", "La réponse est fausse ou ne répond "
                                                       "pas à la question")):
        with col:
            if st.button(symbole, key=f"{entree['id']}_{cle}", help=aide,
                         disabled=entree["avis"] is not None):
                entree["avis"] = cle
                journal.avis(entree["id"], cle)
                st.rerun()
    with c3:
        st.download_button("⬇️ CSV", csv_resultat(res),
                           file_name="resultat_riskover.csv", mime="text/csv",
                           key=f"{entree['id']}_csv")
    with c4:
        # Un expert qui a verifie le chiffre fige le plan : la meme question le reutilisera,
        # et les questions proches le verront comme exemple.
        if res.get("source") == "catalogue" and res.get("plan"):
            if st.button("📌 Valider comme référence", key=f"{entree['id']}_ref",
                         disabled=bool(entree.get("reference")) or res.get("decision") == "reference",
                         help="Réservé à un expert qui a vérifié le chiffre"):
                references.ajouter(entree["question"], res["plan"], auteur="interface")
                entree["reference"] = True
                st.rerun()
    if entree["avis"]:
        st.caption("Merci : avis enregistré dans le journal "
                   + ("(👍)" if entree["avis"] == "bon" else "(👎)"))
    if entree.get("reference"):
        st.caption("📌 Enregistrée comme requête de référence.")


def details(entree: dict) -> None:
    """Pour verifier : definitions, controles, lectures du modele, source et SQL."""
    res = entree["res"]
    with st.expander("Détails : définitions, contrôles, lectures, SQL"):
        if res.get("definitions"):
            st.markdown("**Définitions**")
            for d in res["definitions"]:
                nom, _, texte = d.partition(" : ")
                st.markdown(f"- **{nom}** : {texte}")
        if res.get("controles"):
            st.markdown("**Contrôles de cohérence**")
            for c in res["controles"]:
                st.markdown(f"- {'✔' if c['ok'] else '✘'} {c['controle']}"
                            + (f" : {c['detail']}" if c["detail"] else ""))
        if res.get("raison_hors_catalogue"):
            st.markdown(f"**Pourquoi hors catalogue :** {res['raison_hors_catalogue']}")
        if res.get("regles_lecture") or res.get("lectures_plan"):
            st.markdown("**Lectures de la question**")
        for r in res.get("regles_lecture") or []:
            st.markdown(f"- Règle de lecture appliquée : {r}")
        for l in res.get("lectures_plan") or []:
            st.markdown(f"- Lecteur **{l['lecteur']}** ({l.get('duree')} s) : {l['statut']}"
                        + (f" — « {l['lecture']} »" if l.get("lecture") else "")
                        + (f" — {l['raison']}" if l.get("raison") else ""))
        st.markdown(f"**Source :** {', '.join(reponse.tables_du_sql(res.get('sql'))) or '-'} "
                    f"· réponse en {entree['duree']} s")
        if res.get("sql"):
            st.code(res["sql"], language="sql")


def carte(entree: dict, derniere: bool) -> None:
    res = entree["res"]
    with st.container(border=True):
        bandeau(res)
        if res.get("interpretation"):
            st.markdown(f'<div class="rk-compris">🔎 <b>Compris :</b> '
                        f'{html.escape(res["interpretation"])}</div>', unsafe_allow_html=True)

        if res["status"] == "precision":
            choix_lectures(entree, derniere)
            return
        if res["status"] != "ok":                # refus, hors livraison, incertain... : pas de chiffre
            st.markdown(res.get("answer") or "")
            if res["status"] == "incertain":
                with st.expander("Les deux requêtes (pour un expert)"):
                    st.code(res.get("sql") or "-", language="sql")
                    st.code(res.get("sql_seconde") or "-", language="sql")
            return

        principal, _, detail = (res.get("answer") or reponse.phrase(res)).partition(" Détail (")
        st.markdown(f'<div class="rk-chiffre">{html.escape(principal)}</div>', unsafe_allow_html=True)
        if detail:
            st.markdown(f"Détail ({detail}")
        titres, lignes = reponse.tableau(res)
        if lignes and (len(lignes) > 1 or len(titres) > 3):
            st.dataframe([dict(zip(titres, l)) for l in lignes], width="stretch",
                         hide_index=True)
        if res.get("tronque"):
            st.caption(f"Résultat limité aux {len(res['rows'])} premières lignes sur "
                       f"{res.get('nb_total')}.")
        actions(entree)
    details(entree)


# =============================================================================
#  Page
# =============================================================================
def poser_exemple(q: str) -> None:
    st.session_state.a_traiter = {"type": "question", "question": q, "origine": "exemple"}


with st.sidebar:
    st.markdown("## 🏦 RisKover")
    st.caption("Expositions de crédit · base Limyx · lecture seule")
    joignable, manquants = etat_serveur()
    if not joignable:
        etat = ("rk-ko", "● Modèle injoignable : ouvrez le tunnel SSH vers le GPU")
    elif manquants:
        etat = ("rk-warn", "● Modèle(s) absent(s) : " + ", ".join(manquants))
    else:
        etat = ("rk-ok", "● Modèle connecté")
    st.markdown(f'<div class="rk-etat {etat[0]}">{etat[1]}</div>', unsafe_allow_html=True)

    st.markdown('<div class="rk-titre-section">Badges de confiance</div>',
                unsafe_allow_html=True)
    for cle in LEGENDE:
        s, t, e = reponse.BADGES[cle]
        st.markdown(f":{COULEUR.get(s, 'gray')}-badge[{s} {t}]", help=e)

    st.divider()
    if st.button("🗑️ Nouvelle conversation", width="stretch"):
        st.session_state.historique = []
        st.rerun()
    with st.expander("Informations techniques"):
        try:
            st.caption(f"Snapshot et catalogue : `{empreinte()}`")
        except Exception:
            pass
        st.caption("Lecteurs : " + ", ".join(str(l) for l in planificateur.lecteurs_config()))

st.markdown("""
<div class="rk-hero">
  <h1>Questions sur les expositions</h1>
  <p>Chaque chiffre vient d'une requête exécutée sur la base, jamais d'un modèle de langue.
     Le badge dit à quel point la réponse est vérifiée.</p>
  <div class="rk-pastilles"><span>Exposition brute / nette</span><span>Pays &amp; continents</span>
     <span>Secteurs NACE</span><span>Groupes</span><span>Garanties &amp; sûretés</span>
     <span>Taux de change</span></div>
</div>""", unsafe_allow_html=True)

if not st.session_state.historique and not st.session_state.a_traiter:
    st.markdown('<div class="rk-titre-section">Essayez une question</div>',
                unsafe_allow_html=True)
    colonnes = st.columns(2)
    for i, q in enumerate(EXEMPLES):
        with colonnes[i % 2]:
            st.button(f"💬 {q}", key=f"ex_{i}", width="stretch",
                      on_click=poser_exemple, args=(q,))
    st.caption("Le modèle choisit seulement quoi calculer dans un catalogue validé ; le "
               "programme écrit le SQL, l'exécute et contrôle le résultat. Une question "
               "comprise de deux façons vous est renvoyée : vous choisissez.")

question = st.chat_input("Votre question (ex. : exposition nette par continent de résidence)")
if question:
    st.session_state.a_traiter = {"type": "question", "question": question.strip(),
                                  "origine": "saisie"}

for i, entree in enumerate(st.session_state.historique):
    with st.chat_message("user", avatar="🧑‍💼"):
        st.markdown(entree["question"] + (f"  \n:gray[*({entree['origine']})*]"
                                          if entree.get("origine") not in (None, "saisie")
                                          else ""))
    with st.chat_message("assistant", avatar="🏦"):
        carte(entree, derniere=(i == len(st.session_state.historique) - 1))

if st.session_state.a_traiter:
    action, st.session_state.a_traiter = st.session_state.a_traiter, None
    with st.chat_message("user", avatar="🧑‍💼"):
        st.markdown(action["question"])
    with st.chat_message("assistant", avatar="🏦"):
        with st.spinner("Lecture de la question (deux lectures indépendantes), calcul et "
                        "contrôles…"):
            executer(action)
    st.rerun()

if st.session_state.get("erreur"):
    st.error(st.session_state.pop("erreur"))
