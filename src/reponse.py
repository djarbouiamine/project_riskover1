"""
Carte reponse (etapes 3 et 4) : ce que l'analyste voit apres sa question.

  badge        ✅ verifie | ⚠️ non verifie | ❓ precision demandee | ⛔ refus | 🚫 hors livraison
  compris      ce que le programme a calcule, en francais (interpretation du plan)
  reponse      phrase ecrite par le PROGRAMME a partir du resultat : aucun chiffre n'est ecrit
               par un modele de langue (il pourrait en inventer ou en arrondir de travers)
  tableau      resultat formate a la francaise (1 234 567,89 EUR ; 12,34 %)
  definitions  definition de chaque mesure utilisee
  controles    controles de coherence (controles.py)
  sql          la requete executee (audit)

Utilise par text2sql.solve() (champ « answer ») et par l'interface (app.py).
"""
from __future__ import annotations

import re
import sys
from pathlib import Path
from typing import Dict, List, Optional, Tuple

BASE_DIR = Path(__file__).resolve().parent.parent
if str(BASE_DIR) not in sys.path:
    sys.path.insert(0, str(BASE_DIR))

try:
    from src import catalogue
    from src import catalogue_limyx as cat
except ImportError:  # lancement direct depuis src/
    import catalogue
    import catalogue_limyx as cat

ESPACE = " "            # espace insecable : separateur des milliers


# =============================================================================
#  Badges : le niveau de confiance de la reponse, en un coup d'oeil
# =============================================================================
BADGES = {
    "verifie": ("✅", "Vérifié",
                "Calcul du catalogue (le SQL est écrit par le programme). Deux lectures "
                "indépendantes de la question donnent le même calcul, et les contrôles de "
                "cohérence sont passés."),
    "deja_verifie": ("✅", "Vérifié (question déjà traitée)",
                     "Même question déjà vérifiée sur ce snapshot : même plan, même calcul, "
                     "contrôles de cohérence passés."),
    "votre_choix": ("✅", "Vérifié (votre lecture)",
                    "Calcul du catalogue selon l'interprétation que vous avez choisie, "
                    "contrôles de cohérence passés."),
    "reference": ("✅", "Vérifié (requête de référence)",
                  "Question validée par un expert (requêtes vérifiées) : même plan, même "
                  "calcul, contrôles de cohérence passés."),
    "lecture_simple": ("☑️", "Catalogue, une seule lecture",
                       "Calcul du catalogue, mais la question n'a été lue qu'une fois "
                       "(double lecture désactivée) : relisez l'interprétation."),
    "controle_rate": ("⚠️", "Contrôle de cohérence échoué",
                      "Le calcul du catalogue ne passe pas un contrôle de cohérence : ne "
                      "pas utiliser ce chiffre sans vérification."),
    "non_verifie": ("⚠️", "Non vérifié",
                    "Question hors catalogue : la requête SQL a été écrite librement par le "
                    "modèle. Le chiffre peut être faux : vérifiez la requête avant de "
                    "l'utiliser."),
    "precision": ("❓", "Précision demandée",
                  "La question peut se lire de plusieurs façons qui donnent des chiffres "
                  "différents : choisissez la bonne."),
    "refus": ("⛔", "Refusé", "Cette demande n'est pas permise (outil en lecture seule, "
                              "un seul snapshot, sujet bancaire uniquement)."),
    "hors_livraison": ("🚫", "Hors livraison",
                       "L'information demandée n'est pas dans les tables livrées."),
    "hors_base": ("∅", "Pas dans la base",
                  "La base ne contient pas ce qu'il faut pour répondre."),
    "valeur_absente": ("∅", "Valeur absente", "Une valeur citée n'existe pas dans la base."),
    "echec": ("✘", "Pas de réponse", "Aucune requête valide n'a pu être écrite."),
    "incertain": ("❔", "Incertain",
                  "Question hors catalogue : deux rédactions indépendantes de la requête ne "
                  "donnent pas le même résultat. Aucun chiffre n'est montré."),
}


def cle_badge(res: dict) -> str:
    st = res.get("status", "echec")
    if st != "ok":
        return st if st in BADGES else "echec"
    if res.get("source") != "catalogue":
        return "non_verifie"
    if not res.get("verifie"):
        return "controle_rate"
    decision = res.get("decision", "")
    if "reference" in decision:
        return "reference"
    if "choix_utilisateur" in decision:
        return "votre_choix"
    if decision.startswith("cache"):
        return "deja_verifie"
    if decision == "lecture_simple":
        return "lecture_simple"
    return "verifie"


def badge(res: dict) -> Tuple[str, str, str]:
    """(symbole, titre, explication)."""
    return BADGES[cle_badge(res)]


# =============================================================================
#  Nombres a la francaise
# =============================================================================
def _milliers(s: str) -> str:
    return s.replace(",", ESPACE).replace(".", ",")


def fmt(v, type_: str = "auto", unite: Optional[str] = None) -> str:
    if v is None:
        return "—"
    if isinstance(v, str) or type_ in ("texte", "libelle", "devise"):
        return str(v)
    if type_ == "montant":
        return _milliers(f"{v:,.2f}") + (f" {unite}" if unite else "")
    if type_ in ("nombre", "rang"):
        return _milliers(f"{int(round(v)):,}")
    if type_ == "pct":
        return f"{v:.2f}".replace(".", ",") + " %"
    if type_ == "taux":
        return f"{v:.6g}".replace(".", ",")
    # resultat du text-to-SQL libre : on ne connait pas le type de la colonne
    if isinstance(v, float):
        return _milliers(f"{v:,.2f}")
    if isinstance(v, int) and abs(v) >= 10000:
        return _milliers(f"{v:,}")
    return str(v)


# =============================================================================
#  Colonnes d'une reponse du catalogue : type, titre, unite
# =============================================================================
def colonnes_catalogue(plan: dict) -> Dict[str, Tuple[str, str, Optional[str]]]:
    devise = plan.get("devise")
    fait = plan.get("_fait")
    k = plan.get("moyenne_par")
    lib_k = catalogue.libelle_moyenne(k, fait) if k else ""
    d: Dict[str, Tuple[str, str, Optional[str]]] = {}
    for m in plan.get("_mesures_affichees") or plan["mesures"]:
        M = cat.MESURES[m]
        c = catalogue._colonne(m, devise)
        unite = (devise or cat.DEVISE_BASE) if M["type"] == "montant" else None
        if k:          # moyenne d'un nombre : 9,25 lignes par contrepartie (pas d'arrondi)
            t = "decimal" if M["type"] == "nombre" else M["type"]
            d[c] = (t, f"{M['libelle']} (moyenne par {lib_k})", unite)
            d[c + "_somme"] = (M["type"], f"{M['libelle']} (total)", unite)
        else:
            d[c] = (M["type"], M["libelle"], unite)
        d[c + "_classement"] = (M["type"], f"{M['libelle']} des retenus", unite)
        d[c + "_total"] = (M["type"], f"{M['libelle']} du portefeuille", unite)
    for a in plan["axes"]:
        lib = catalogue.libelle_axe(a, fait)
        d[a] = ("texte", lib, None)
        d[a + "_libelle"] = ("libelle", f"{lib} (nom)", None)
        d[f"nb_{a}"] = ("nombre", f"nombre de « {lib} » retenus", None)
        d[f"nb_{a}_retenus"] = ("nombre", f"nombre de « {lib} » retenus", None)
    if k:
        d["nb_moyenne"] = ("nombre", f"nombre de « {lib_k} » (base de la moyenne)", None)
    d["part_pct"] = ("pct", "part du total", None)
    d["rang"] = ("rang", "rang", None)
    d["devise"] = ("devise", "devise", None)
    return d


def tableau(res: dict) -> Tuple[List[str], List[List[str]]]:
    """(titres, lignes) prets a afficher. Catalogue : code et nom d'un axe dans la meme
    cellule, unite dans le titre, colonne « devise » retiree."""
    cols, rows = res.get("cols") or [], res.get("rows") or []
    if res.get("source") != "catalogue" or not res.get("plan_complet"):
        return list(cols), [[fmt(v) for v in r] for r in rows]
    meta = colonnes_catalogue(res["plan_complet"])
    garder = [i for i, c in enumerate(cols)
              if c != "devise" and not (c.endswith("_libelle") and c[:-8] in cols)]
    titres = []
    for i in garder:
        t, titre, unite = meta.get(cols[i], ("auto", cols[i], None))
        titres.append(f"{titre} ({unite})" if unite else titre)
    lignes = []
    for r in rows:
        v = dict(zip(cols, r))
        ligne = []
        for i in garder:
            c = cols[i]
            t, _, _ = meta.get(c, ("auto", c, None))
            if c + "_libelle" in v and v[c + "_libelle"] and v[c + "_libelle"] != v[c]:
                ligne.append(f"{fmt(v[c])} ({v[c + '_libelle']})" if v[c] is not None
                             else "non renseigné")
            elif t == "texte" and v[c] is None:
                ligne.append("non renseigné")
            else:
                ligne.append(fmt(v[c], t))
        lignes.append(ligne)
    return titres, lignes


# =============================================================================
#  La phrase de reponse, ecrite par le programme
# =============================================================================
def _valeur_axes(plan: dict, v: dict) -> str:
    morceaux = []
    for a in plan["axes"]:
        if v.get(a) is None:
            morceaux.append("non renseigné")
        elif v.get(a + "_libelle") and v[a + "_libelle"] != v[a]:
            morceaux.append(f"{v[a]} ({v[a + '_libelle']})")
        else:
            morceaux.append(str(v[a]))
    return " / ".join(morceaux)


def _phrase_detail(res: dict) -> str:
    """« Détail (pays) : DE (Germany) : … ; FR (France) : … » sous un total portant sur
    plusieurs valeurs d'un filtre (calcule par text2sql._detail_valeurs)."""
    d = res.get("detail_valeurs")
    if not d or not d.get("rows"):
        return ""
    p = d["plan"]
    devise = p.get("devise")
    c = next((catalogue._colonne(m, devise) for m in p["mesures"]
              if catalogue._colonne(m, devise) in d["cols"]), None)
    if c is None:
        return ""
    t, _, unite = colonnes_catalogue(p).get(c, ("auto", c, None))
    morceaux = []
    for r in d["rows"]:
        v = dict(zip(d["cols"], r))
        morceaux.append(f"{_valeur_axes(p, v)} : {fmt(v.get(c), t, unite)}")
    return (f" Détail ({catalogue.libelle_axe(d['axe'], p.get('_fait'))}) : "
            + " ; ".join(morceaux) + ".")


def _phrase_catalogue(res: dict) -> str:
    p = res["plan_complet"]
    cols, rows = res["cols"], res["rows"]
    meta = colonnes_catalogue(p)
    devise = p.get("devise")
    col = lambda m: catalogue._colonne(m, devise)
    val = lambda v, c: fmt(v.get(c), meta.get(c, ("auto",))[0], meta.get(c, (0, 0, None))[2])
    fait = p.get("_fait")
    F = cat.FAITS.get(fait) or {}
    if not rows:
        return F.get("vide") or "Aucune donnée ne correspond à ces critères : le résultat est vide."
    v = dict(zip(cols, rows[0]))
    a0 = p["axes"][0] if p["axes"] else None
    lib_a0 = catalogue.libelle_axe(a0, fait) if a0 else ""

    if p.get("moyenne_par") and not a0:
        # moyenne = total / nombre : les trois chiffres, l'analyste refait la division
        nb = v.get("nb_moyenne")
        lib_k = catalogue.libelle_moyenne(p["moyenne_par"], fait)
        morceaux = [f"{meta[col(m)][1]} : {val(v, col(m))}, soit {val(v, col(m) + '_somme')} "
                    f"au total ÷ {fmt(nb, 'nombre')} « {lib_k} »"
                    for m in p["mesures"] if col(m) in cols]
        texte = " ; ".join(morceaux) or "Aucune valeur"
        return texte[0].upper() + texte[1:] + "." + _phrase_detail(res)

    if p["compter"]:
        n = v.get(f"nb_{a0}")
        condition = ""
        if p["seuil"]:
            s = p["seuil"]
            condition = (f" ({cat.MESURES[s['mesure']]['libelle']} {s['op']} "
                         f"{catalogue._fmt(s['valeur'])})")
        return f"{fmt(n, 'nombre')} « {lib_a0} » remplissent la condition{condition}."

    if p["synthese_classement"]:
        cl = p["classement"]
        c = col(cl["mesure"])
        sens = "plus forts" if cl["ordre"] == "desc" else "plus faibles"
        return (f"Les {cl['n']} « {lib_a0} » aux {sens} montants "
                f"({cat.MESURES[cl['mesure']]['libelle']}) totalisent "
                f"{val(v, c + '_classement')}, soit {fmt(v.get('part_pct'), 'pct')} du "
                f"portefeuille ({val(v, c + '_total')}).")

    demandees = [m for m in p["mesures"] if col(m) in cols]
    contexte = [m for m in (p.get("_mesures_affichees") or []) if m not in p["mesures"]]

    if not a0:
        texte = " ; ".join(f"{cat.MESURES[m]['libelle']} : {val(v, col(m))}" for m in demandees)
        if p["part_du_total"] and "part_pct" in v:
            texte += f" ; part du portefeuille : {fmt(v['part_pct'], 'pct')}"
        ctx = [f"{fmt(v.get(m), 'nombre')} {cat.MESURES[m]['libelle'].replace('nombre de ', '')}"
               for m in contexte if m in v and cat.MESURES[m]["type"] == "nombre"]
        return (texte[0].upper() + texte[1:] + "." + (f" Calculé sur {', '.join(ctx)}."
                                                     if ctx else "") + _phrase_detail(res))

    m0 = demandees[0] if demandees else None
    n = res.get("nb_total", len(rows))
    if p["classement"]:
        cl = p["classement"]
        mc = col(cl["mesure"])
        lignes = [f"{dict(zip(cols, r)).get('rang')}. {_valeur_axes(p, dict(zip(cols, r)))} : "
                  f"{val(dict(zip(cols, r)), mc)}" for r in rows[:5]]
        debut = "Le premier" if cl["n"] == 1 else f"Les {cl['n']} premiers"
        if cl["ordre"] != "desc":
            debut += " (ordre croissant)"
        selon = meta.get(mc, (None, cat.MESURES[cl["mesure"]]["libelle"]))[1]
        texte = f"{debut} selon {selon} : " + " ; ".join(lignes)
        if len(rows) > 5:
            texte += f" ; … ({len(rows)} lignes, ex aequo compris)"
        return texte + "."
    tete = f"{_valeur_axes(p, v)} avec {val(v, col(m0))}" if m0 else _valeur_axes(p, v)
    if F.get("origine") and v.get(F["origine"]):          # taux publie ou calcule
        tete += f" (taux {v[F['origine']]})"
    if p["part_du_total"] and "part_pct" in v:
        tete += f" ({fmt(v['part_pct'], 'pct')} du portefeuille)"
    texte = (f"{fmt(n, 'nombre')} ligne{'s' if n > 1 else ''} de résultat"
             + (f" ; en tête : {tete}" if n > 1 else f" : {tete}") + ".")
    if res.get("tronque"):
        texte += f" Seules les {len(rows)} premières lignes sur {fmt(n, 'nombre')} sont affichées."
    return texte


def _phrase_libre(res: dict) -> str:
    cols, rows = res.get("cols") or [], res.get("rows") or []
    if not rows:
        texte = "Aucune ligne ne correspond : le résultat est vide."
    elif len(rows) == 1 and len(cols) <= 6:
        texte = " ; ".join(f"{c} : {fmt(x)}" for c, x in zip(cols, rows[0])) + "."
    else:
        texte = f"{len(rows)} lignes de résultat (tableau ci-dessous)."
    concordance = (" Deux rédactions indépendantes de la requête donnent ce même résultat, "
                   "mais" if res.get("redactions_concordantes") else "")
    return texte + (" Réponse NON VÉRIFIÉE : la requête a été écrite librement par le modèle "
                    "(question hors catalogue)." + concordance
                    + (" contrôlez-la" if concordance else " Contrôlez-la")
                    + " avant d'utiliser ce chiffre.")


def phrase(res: dict) -> str:
    if res.get("status") != "ok":
        return res.get("answer", "")
    return _phrase_catalogue(res) if res.get("source") == "catalogue" else _phrase_libre(res)


def tables_du_sql(sql: str) -> List[str]:
    """Tables citees dans le SQL (pour citer la source)."""
    return sorted(set(re.findall(r"\b(LM_[A-Z_]+)\b", sql or "")))


# =============================================================================
#  Carte en texte (terminal)
# =============================================================================
def carte_texte(res: dict, montrer_sql: bool = False, lignes_max: int = 10) -> str:
    symbole, titre, explication = badge(res)
    out = [f"{symbole} {titre} — {explication}"]
    if res.get("interpretation"):
        out.append(f"Compris   : {res['interpretation']}")
    if res.get("status") == "precision":
        out.append(f"Question  : {res.get('question_a_poser', '')}")
        for i, l in enumerate(res.get("lectures", []), 1):
            out.append(f"   {i}. {l.get('label') or l.get('question')}")
        return "\n".join(out)
    out.append(f"Réponse   : {res.get('answer') or phrase(res)}")
    if res.get("status") == "ok" and res.get("rows"):
        titres, lignes = tableau(res)
        if len(lignes) > 1 or len(titres) > 3:
            larg = [max(len(t), *(len(l[i]) for l in lignes[:lignes_max])) for i, t in
                    enumerate(titres)]
            out.append("   " + " | ".join(t.ljust(w) for t, w in zip(titres, larg)))
            for l in lignes[:lignes_max]:
                out.append("   " + " | ".join(x.ljust(w) for x, w in zip(l, larg)))
            if len(lignes) > lignes_max:
                out.append(f"   … {len(lignes) - lignes_max} autre(s) ligne(s)")
    for d in res.get("definitions") or []:
        out.append(f"Définition : {d}")
    rates = [c for c in res.get("controles") or [] if not c["ok"]]
    if res.get("controles"):
        out.append(f"Contrôles : {len(res['controles']) - len(rates)}/{len(res['controles'])} "
                   "passés" + "".join(f"\n   ✘ {c['controle']} : {c['detail']}" for c in rates))
    for r in res.get("regles_lecture") or []:
        out.append(f"Règle     : {r}")
    if res.get("raison_hors_catalogue"):
        out.append(f"Hors catalogue : {res['raison_hors_catalogue']}")
    if res.get("sql"):
        out.append(f"Source    : {', '.join(tables_du_sql(res['sql'])) or 'base Limyx'}")
        if montrer_sql:
            out.append(f"SQL       : {res['sql']}")
    return "\n".join(out)
