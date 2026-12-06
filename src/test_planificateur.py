"""
Tests sans modele du planificateur (faux modele) : double lecture, corrections, resultat trop
long, cache, requetes de reference. Ne touche ni au cache ni aux references du projet
(fichiers temporaires).

  python src/test_planificateur.py
"""
import json
import re
import sys
import tempfile
from pathlib import Path

sys.stdout.reconfigure(encoding="utf-8")
RACINE = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(RACINE))
from src import planificateur as pl  # noqa: E402

ok_total = []


def check(nom, cond, info=""):
    cond = bool(cond)
    ok_total.append(cond)
    print(("✔ " if cond else "✘ ") + nom + (f"  [{info}]" if info and not cond else ""))


def faux_modele(reponses_par_modele):
    """reponses_par_modele[modele] = liste de reponses successives (texte ou dict)."""
    compteurs = {}
    appels = []

    def llm(modele, messages, schema=None, think=None):
        i = compteurs.get(modele, 0)
        compteurs[modele] = i + 1
        appels.append((modele, schema is not None, messages[-1]["content"][:200]))
        r = reponses_par_modele[modele][min(i, len(reponses_par_modele[modele]) - 1)]
        return r if isinstance(r, str) else json.dumps(r, ensure_ascii=False)
    llm.appels = appels
    return llm


L1, L2 = pl.Lecteur("m1", "A"), pl.Lecteur("m2", "B")
Q = "Quelle est l'exposition nette des contreparties résidentes au Japon ?"
bon = {"hors_catalogue": False, "mesures": ["ead_nette"],
       "filtres": [{"axe": "pays_residence", "op": "=", "valeurs": ["JP"]}]}

# 1. accord exact
llm = faux_modele({"m1": [bon], "m2": [{"lecture": "x", **bon}]})
r = pl.planifier(Q, llm=llm, lecteurs=[L1, L2], cache=False)
check("1. deux plans identiques -> plan", r["statut"] == "plan" and r["source"] == "double_lecture",
      r["statut"])

# 2. desaccord reel : residence vs risque
risque = {**bon, "filtres": [{"axe": "pays_risque", "op": "=", "valeurs": ["JP"]}]}
llm = faux_modele({"m1": [bon], "m2": [risque]})
r = pl.planifier(Q, llm=llm, lecteurs=[L1, L2], cache=False)
check("2. résidence vs risque -> désaccord, 2 choix",
      r["statut"] == "desaccord" and len(r["choix"]) == 2, r["statut"])
for c in r.get("choix", []):
    print("      choix :", c["label"])

# 3. memes chiffres, plan ecrit autrement (condition sans effet + mesure en plus)
autre = {"hors_catalogue": False, "mesures": ["ead_nette", "ead_brute"],
         "filtres": [{"axe": "pays_residence", "op": "=", "valeurs": ["Japan"]}]}
llm = faux_modele({"m1": [bon], "m2": [autre]})
r = pl.planifier(Q, llm=llm, lecteurs=[L1, L2], cache=False)
check("3. libellé « Japan » + mesure en plus -> accord, plan le plus complet",
      r["statut"] == "plan" and "ead_brute" in r["plan"]["mesures"], r["statut"])

# 3b. plans differents, memes chiffres (ead_brute avec ou sans hors_lignes_transfert)
p1 = {"hors_catalogue": False, "mesures": ["ead_brute"]}
p2 = {"hors_catalogue": False, "mesures": ["ead_brute"], "conditions": ["hors_lignes_transfert"]}
llm = faux_modele({"m1": [p1], "m2": [p2]})
r = pl.planifier("Quelle est l'EAD brute ?", llm=llm, lecteurs=[L1, L2], cache=False)
check("3b. conditions différentes mais mêmes chiffres -> accord", r["statut"] == "plan",
      r["statut"])

# 4. correction : valeur inconnue puis corrigee
llm = faux_modele({"m1": [{**bon, "filtres": [{"axe": "pays_residence", "op": "=",
                                               "valeurs": ["Japon"]}]}, bon]})
l = pl.lire(Q, L1, llm=llm)
check("4. « Japon » refusé puis corrigé -> plan, 1 correction",
      l["statut"] == "plan" and l["corrections"] == 1, f"{l['statut']} {l['raison']}")
check("4b. le message de correction propose JP (Japan)",
      "JP (Japan)" in llm.appels[1][2], llm.appels[1][2])

# 5. JSON illisible puis bon ; le 2e essai se fait SANS format impose
llm = faux_modele({"m1": ["Je pense que le plan est ...", "```json\n" + json.dumps(bon) + "\n```"]})
l = pl.lire(Q, L1, llm=llm)
check("5. texte sans JSON puis JSON entre ``` -> plan", l["statut"] == "plan", l["raison"])
check("5b. 2e essai sans schéma imposé", llm.appels[0][1] and not llm.appels[1][1],
      str(llm.appels))

# 6. hors catalogue des deux cotes
hc = {"hors_catalogue": True, "raison": "notation absente", "mesures": []}
llm = faux_modele({"m1": [hc], "m2": [hc]})
r = pl.planifier("Exposition par notation ?", llm=llm, lecteurs=[L1, L2], cache=False)
check("6. hors catalogue x2 -> hors_catalogue", r["statut"] == "hors_catalogue", r["statut"])

# 7. un plan + un hors catalogue -> on demande (1 choix)
llm = faux_modele({"m1": [bon], "m2": [hc]})
r = pl.planifier(Q, llm=llm, lecteurs=[L1, L2], cache=False)
check("7. plan + hors catalogue -> désaccord (« est-ce bien ceci ? »)",
      r["statut"] == "desaccord" and len(r["choix"]) == 1
      and r["question_a_poser"] == pl.QUESTION_DOUTE, r["statut"])

# 8. plan toujours refuse -> erreur apres MAX_CORRECTIONS
llm = faux_modele({"m1": [{"hors_catalogue": False, "mesures": ["ead_nette", "nb_contreparties"]}]})
l = pl.lire("EAD et nombre de contreparties actives", L1, llm=llm)
check("8. sources mélangées toujours -> erreur après 2 corrections",
      l["statut"] == "erreur" and l["corrections"] == 2 and "sources" in l["raison"], l["raison"])

# 8b. resultat trop long (axe en trop) -> signale une fois -> le modele retire l'axe
seul = {"hors_catalogue": False, "mesures": ["nb_instruments", "ead_nette"],
        "filtres": [{"axe": "secteur_section", "op": "=", "valeurs": ["C"]}]}
trop = {**seul, "axes": ["instrument"]}
llm = faux_modele({"m1": [trop, seul]})
l = pl.lire("Nombre d'instruments de la section C et leur EAD nette", L1, llm=llm)
check("8b. résultat > 200 lignes -> signalé -> axe retiré",
      l["statut"] == "plan" and l["corrections"] == 1 and not l["plan"]["axes"]
      and "lignes" in llm.appels[-1][2], str(l["plan"]))
# 8c. vraie liste demandee : le modele garde son plan -> accepte (un seul signalement)
liste = {"hors_catalogue": False, "mesures": ["ead_nette"], "axes": ["pays_residence"]}
llm = faux_modele({"m1": [liste]})
l = pl.lire("EAD nette par pays de résidence", L1, llm=llm)
check("8c. liste demandée, même plan renvoyé -> accepté, résultat gardé",
      l["statut"] == "plan" and l["corrections"] == 1 and l["resultat"]["tronque"]
      and len(llm.appels) == 2, f"{l['statut']} {l['corrections']} {len(llm.appels)}")

# 9. cache : 2e appel sans modele, cle insensible a la casse / accents / ponctuation
tmp = Path(tempfile.mkdtemp()) / "plans.json"
pl._caches[str(Path(pl.text2sql.DB_PATH))] = pl.CachePlans(tmp)
llm = faux_modele({"m1": [bon], "m2": [bon]})
r1 = pl.planifier(Q, llm=llm, lecteurs=[L1, L2], cache=True)
n_appels = len(llm.appels)
r2 = pl.planifier("  quelle est l'EXPOSITION nette des contreparties residentes au japon  ",
                  llm=llm, lecteurs=[L1, L2], cache=True)
check("9. même question (casse, accents, ?) -> cache, aucun appel au modèle",
      r2["source"].startswith("cache") and len(llm.appels) == n_appels, r2["source"])
check("9b. même SQL", r1["requete"].sql == r2["requete"].sql)
# empreinte differente (nouveau snapshot / catalogue modifie) -> le cache est ignore
d = json.loads(tmp.read_text(encoding="utf-8"))
for e in d["entrees"].values():
    e["empreinte"] = "AUTRE_SNAPSHOT|catalogue 000"
tmp.write_text(json.dumps(d), encoding="utf-8")
pl._caches[str(Path(pl.text2sql.DB_PATH))] = pl.CachePlans(tmp)
r3 = pl.planifier(Q, llm=llm, lecteurs=[L1, L2], cache=True)
check("9c. autre snapshot -> cache ignoré, relecture", r3["source"] == "double_lecture",
      r3["source"])
# un desaccord n'est pas mis en cache
llm = faux_modele({"m1": [bon], "m2": [risque]})
pl.planifier("Exposition sur le Japon ?", llm=llm, lecteurs=[L1, L2], cache=True)
cles = json.loads(tmp.read_text(encoding="utf-8"))["entrees"]
check("9d. un désaccord n'est pas mis en cache", not any("japon ?" in k or k.endswith("japon")
                                                          and "exposition sur" in k for k in cles),
      str(list(cles)))
# choix de l'utilisateur memorise
pl.memoriser("Exposition sur le Japon ?", risque, source="choix_utilisateur")
r4 = pl.planifier("Exposition sur le Japon ?", llm=llm, lecteurs=[L1, L2], cache=True)
check("9e. choix de l'utilisateur mémorisé -> réutilisé",
      r4["source"] == "cache (choix_utilisateur)"
      and r4["plan"]["filtres"][0]["axe"] == "pays_risque", r4["source"])

# 10. requetes de reference (validees par un expert)
from src import references  # noqa: E402
references.FICHIER = Path(tempfile.mkdtemp()) / "refs.json"
references.ACTIVES = True
references.ajouter("Quelle est l'EAD nette des titres libellés en livres ?",
                   {"mesures": ["ead_nette"], "filtres": [
                       {"axe": "type_instrument", "op": "=", "valeurs": ["SECURITY"]},
                       {"axe": "devise_origine", "op": "=", "valeurs": ["GBP"]}]},
                   auteur="test")
llm = faux_modele({"m1": [bon], "m2": [bon]})
r = pl.planifier("quelle est l'EAD nette des titres libellés en livres", llm=llm,
                 lecteurs=[L1, L2], cache=False)
check("10. référence exacte -> plan sans appel au modèle",
      r["statut"] == "plan" and r["source"] == "reference" and not llm.appels, r["source"])
m = pl.construire_messages("Quelle est l'EAD nette des titres libellés en dollars ?", "A")
check("10b. question proche -> la référence est montrée comme exemple",
      "validées par un expert" in m[-1]["content"] and "SECURITY" in m[-1]["content"])
m = pl.construire_messages("Combien de garants par pays ?", "A")
check("10c. question éloignée -> pas d'exemple ajouté",
      "validées par un expert" not in m[-1]["content"])
references.ACTIVES = False
check("10d. références désactivées (bench) -> ignorées",
      references.exacte("Quelle est l'EAD nette des titres libellés en livres ?") is None)


# 11. regles de lecture du programme (appliquees au plan de chaque lecteur)
def regle(question, plan):
    p = json.loads(json.dumps(plan))
    return pl.regles_lecture(question, p), p


ti = {"axe": "type_instrument", "op": "=", "valeurs": ["LOAN", "ACCOUNT"]}
n, p = regle("Quelle est l'EAD brute des prêts et des comptes ?",
             {"mesures": ["ead_brute"], "axes": ["type_instrument"], "filtres": [ti]})
check("11. « prêts et comptes » -> un seul total (axe retiré)", n and p["axes"] == [], str(p))
for q in ("Donne l'EAD brute des prêts et des comptes, type par type.",
          "Quelle est l'EAD brute des prêts et des comptes, respectivement ?",
          "Quelle est l'EAD brute de chacun : prêts et comptes ?",
          "EAD brute par type d'instrument pour les prêts et les comptes"):
    n, p = regle(q, {"mesures": ["ead_brute"], "axes": ["type_instrument"], "filtres": [ti]})
    check(f"11b. détail demandé, axe gardé : {q[:45]}", not n and p["axes"] == ["type_instrument"])
n, p = regle("Lequel des prêts ou des comptes a la plus forte EAD brute ?",
             {"mesures": ["ead_brute"], "axes": ["type_instrument"], "filtres": [ti],
              "classement": {"mesure": "ead_brute", "n": 1, "ordre": "desc"}})
check("11c. classement -> axe gardé", not n and p["axes"] == ["type_instrument"])
n, p = regle("Montant des garanties allouées aux prêts", {"mesures": ["montant_alloue"]})
check("11d. « garanties » seules -> filtre GUARANTEE",
      p.get("filtres") == [{"axe": "type_protection", "op": "=", "valeurs": ["GUARANTEE"]}],
      str(p))
n, p = regle("Nombre de sûretés distinctes", {"mesures": ["nb_protections"]})
check("11e. « sûretés » seules -> filtre COLLATERAL",
      p.get("filtres") == [{"axe": "type_protection", "op": "=", "valeurs": ["COLLATERAL"]}])
for q in ("Montant alloué des sûretés et des garanties", "Montant total des protections"):
    n, p = regle(q, {"mesures": ["montant_alloue"]})
    check(f"11f. pas de filtre : {q}", not n and not p.get("filtres"))
n, p = regle("Montant couvert par des garanties", {"mesures": ["montant_garanties"]})
check("11g. source expositions -> règle 2 non appliquée", not n and not p.get("filtres"))
n, p = regle("Comment se répartit l'EAD brute par région, d'après le pays de risque ?",
             {"mesures": ["ead_brute"], "axes": ["region_risque", "pays_risque"]})
check("11i. « d'après le pays de risque » -> axe pays retiré", p["axes"] == ["region_risque"],
      str(p))
for q in ("EAD brute par région et par pays de risque",
          "EAD brute par région, selon le pays de risque, pays par pays"):
    n, p = regle(q, {"mesures": ["ead_brute"], "axes": ["region_risque", "pays_risque"]})
    check(f"11j. deux axes demandés, gardés : {q[:45]}",
          p["axes"] == ["region_risque", "pays_risque"])
# toute la lecture : l'axe en trop est retire avant la compilation
trop = {"hors_catalogue": False, "mesures": ["ead_brute"], "axes": ["type_instrument"],
        "filtres": [ti]}
llm = faux_modele({"m1": [trop], "m2": [{"lecture": "x", **trop}]})
r = pl.planifier("Quelle est l'EAD brute des prêts et des comptes ?", llm=llm,
                 lecteurs=[L1, L2], cache=False)
check("11h. planifier : un seul total, règle notée",
      r["statut"] == "plan" and r["plan"]["axes"] == [] and r.get("regles"), str(r.get("plan")))

# 12. « hors catalogue » : le modele revoit UNE fois (combinaison, source protections)
hors = {"hors_catalogue": True, "raison": "pas de mesure", "mesures": []}
combinaison = {"hors_catalogue": False, "mesures": ["nb_debiteurs_couverts"], "axes": ["garant"],
               "seuil": {"mesure": "nb_debiteurs_couverts", "op": ">=", "valeur": 3},
               "compter": True}
llm = faux_modele({"m1": [hors, combinaison]})
l = pl.lire("Combien de garants couvrent au moins trois débiteurs ?", L1, llm=llm)
check("12. hors puis combinaison trouvée -> plan",
      l["statut"] == "plan" and len(llm.appels) == 2
      and "COMBINAISON" in llm.appels[1][2], l["statut"])
llm = faux_modele({"m1": [hors]})
l = pl.lire("Quelle est la notation moyenne des garants ?", L1, llm=llm)
check("12b. hors confirmé -> hors catalogue après une seule relecture",
      l["statut"] == "hors_catalogue" and len(llm.appels) == 2, f"{l['statut']} {len(llm.appels)}")

# 13. couverture : ce que la question demande, le plan doit le calculer
QM = "Quelle est l'exposition nette moyenne par contrepartie ?"
total = {"hors_catalogue": False, "mesures": ["ead_nette", "nb_contreparties_exposees"]}
moyenne = {"hors_catalogue": False, "mesures": ["ead_nette"], "moyenne_par": "contrepartie"}
llm = faux_modele({"m1": [total, moyenne]})
l = pl.lire(QM, L1, llm=llm)
check("13. moyenne oubliée -> signalée -> moyenne_par -> plan",
      l["statut"] == "plan" and l["plan"]["moyenne_par"] == "contrepartie"
      and len(llm.appels) == 2 and "MOYENNE" in llm.appels[1][2], l["statut"])
llm = faux_modele({"m1": [total]})
l = pl.lire(QM, L1, llm=llm)
check("13b. moyenne toujours absente -> hors catalogue (jamais le total à la place)",
      l["statut"] == "hors_catalogue" and "moyenne" in l["raison"] and len(llm.appels) == 2,
      f"{l['statut']} {len(llm.appels)}")
llm = faux_modele({"m1": [hors, total]})
l = pl.lire(QM, L1, llm=llm)
check("13c. hors, revu, puis plan incomplet -> signalé -> hors catalogue",
      l["statut"] == "hors_catalogue" and len(llm.appels) == 3, f"{l['statut']} {len(llm.appels)}")
llm = faux_modele({"m1": [moyenne]})
l = pl.lire("Quelle est l'EAD nette médiane par contrepartie ?", L1, llm=llm)
check("13d. médiane : notion absente -> hors catalogue sans relecture",
      l["statut"] == "hors_catalogue" and len(llm.appels) == 1, f"{l['statut']} {len(llm.appels)}")
QG = "Quel est le risque transféré vers des garants qui sont des banques ?"
debiteur = {"hors_catalogue": False, "mesures": ["risque_transfere"],
            "filtres": [{"axe": "type_contrepartie", "op": "=", "valeurs": ["TK_BANK"]}]}
garant = {**debiteur, "filtres": [{"axe": "type_garant", "op": "=", "valeurs": ["TK_BANK"]}]}
llm = faux_modele({"m1": [debiteur, garant], "m2": [debiteur, garant]})
r = pl.planifier(QG, llm=llm, lecteurs=[L1, L2], cache=False)
check("13e. garant lu comme débiteur -> signalé -> type_garant -> plan",
      r["statut"] == "plan" and r["plan"]["filtres"][0]["axe"] == "type_garant", r["statut"])
llm = faux_modele({"m1": [debiteur], "m2": [debiteur]})
r = pl.planifier(QG, llm=llm, lecteurs=[L1, L2], cache=False)
labels = [c["label"] for c in r.get("choix", [])]
check("13f. les deux lecteurs gardent le débiteur -> l'analyste choisit (débiteur ou garant)",
      r["statut"] == "desaccord" and len(labels) == 2
      and any("du garant" in x for x in labels) and any("débiteur couvert" in x for x in labels),
      f"{r['statut']} {labels}")
llm = faux_modele({"m1": [debiteur]})
l = pl.lire("Combien de garants couvrent des débiteurs bancaires ?", L1, llm=llm)
check("13g. « débiteurs » dans la question -> pas de doute", l["statut"] == "plan"
      and not l["doute"] and len(llm.appels) == 1, f"{l['statut']} {l['doute']}")

# 14. negation : « aucune exposition », « pas de garantie »... -> condition CONTRAIRE
QN = "Parmi les contreparties du référentiel, combien ne portent aucune exposition ?"
tout = {"hors_catalogue": False, "mesures": ["nb_contreparties"]}
contraire = {**tout, "conditions": ["non_exposee"]}
llm = faux_modele({"m1": [tout, contraire], "m2": [tout, contraire]})
r = pl.planifier(QN, llm=llm, lecteurs=[L1, L2], cache=False)
check("14. négation oubliée -> signalée -> non_exposee -> plan",
      r["statut"] == "plan" and r["plan"]["conditions"] == ["non_exposee"]
      and any("NÉGATION" in a[2] for a in llm.appels), r["statut"])
llm = faux_modele({"m1": [tout], "m2": [tout]})
r = pl.planifier(QN, llm=llm, lecteurs=[L1, L2], cache=False)
labels = [c["label"] for c in r.get("choix", [])]
check("14b. négation toujours absente -> l'analyste choisit (avec la lecture contraire)",
      r["statut"] == "desaccord" and len(labels) == 2
      and any("AUCUNE ligne d'exposition" in x for x in labels), f"{r['statut']} {labels}")
expo = {**tout, "conditions": ["exposee"]}
llm = faux_modele({"m1": [expo]})
l = pl.lire("Combien de contreparties exposées n'ont pas de garantie ?", L1, llm=llm)
alt = [a["plan"]["conditions"] for a in l["alternatives"]]
check("14c. « exposées n'ont pas de garantie » -> on ajoute non_couverte_par_garantie "
      "(exposee gardée)", l["doute"] and alt == [["exposee", "non_couverte_par_garantie"]],
      f"{l['doute']} {alt}")
llm = faux_modele({"m1": [{**tout, "conditions": ["a_une_mere"]}]})
l = pl.lire("Combien de contreparties ne sont pas des filiales ?", L1, llm=llm)
alt = [a["plan"]["conditions"] for a in l["alternatives"]]
check("14d. « ne sont pas des filiales » -> sans_mere", alt == [["sans_mere"]], str(alt))
llm = faux_modele({"m1": [{**tout, "conditions": ["non_exposee"]}]})
l = pl.lire(QN, L1, llm=llm)
check("14e. condition contraire déjà là -> pas de doute", l["statut"] == "plan"
      and not l["doute"] and len(llm.appels) == 1, f"{l['statut']} {l['doute']}")
llm = faux_modele({"m1": [{"hors_catalogue": False, "mesures": ["ead_nette"],
                            "filtres": [{"axe": "contrepartie", "op": "=",
                                         "valeurs": ["TK_CP00083"]}]}]})
l = pl.lire("Quelle est l'EAD nette de TK_CP00083 seule, sans ses filiales ?", L1, llm=llm)
check("14f. « sans ses filiales » (périmètre d'un groupe) -> pas de doute",
      l["statut"] == "plan" and not l["doute"] and len(llm.appels) == 1,
      f"{l['statut']} {l['doute']}")

# 15. « quelle part ... les entreprises ? » : UNE part (filtre), pas celle de chaque groupe
QP = "Quelle part de l'exposition nette est portée par les entreprises ?"
chaque = {"hors_catalogue": False, "mesures": ["ead_nette"], "axes": ["type_contrepartie"],
          "part_du_total": True}
une = {"hors_catalogue": False, "mesures": ["ead_nette"], "part_du_total": True,
       "filtres": [{"axe": "type_contrepartie", "op": "=", "valeurs": ["TK_CORP"]}]}
llm = faux_modele({"m1": [chaque, une]})
l = pl.lire(QP, L1, llm=llm)
check("15. part de chaque groupe au lieu d'UNE part -> signalé -> filtre -> plan",
      l["statut"] == "plan" and not l["plan"]["axes"] and len(llm.appels) == 2
      and "UNE part" in llm.appels[1][2], f"{l['statut']} {len(llm.appels)}")
llm = faux_modele({"m1": [chaque]})
l = pl.lire("Quelle est la part de l'exposition nette de chaque type de contrepartie ?", L1,
            llm=llm)
check("15b. « chaque type » -> pas de doute", l["statut"] == "plan" and not l["doute"]
      and len(llm.appels) == 1, f"{l['statut']} {l['doute']}")
llm = faux_modele({"m1": [chaque]})
l = pl.lire(QP, L1, llm=llm)
check("15c. plan gardé -> doute (l'analyste confirme)", l["statut"] == "plan" and l["doute"],
      f"{l['statut']} {l['doute']}")

# 16. valeur NOMMEE par la question (« des dérivés ») : le plan doit porter son axe
QV = "Quel est le montant de l'exposition nette des dérivés par devise d'origine ?"
sans_filtre = {"hors_catalogue": False, "mesures": ["ead_nette"], "axes": ["devise_origine"]}
avec_filtre = {**sans_filtre,
               "filtres": [{"axe": "type_instrument", "op": "=", "valeurs": ["DERIVATIVE"]}]}
llm = faux_modele({"m1": [avec_filtre], "m2": [sans_filtre, avec_filtre]})
r = pl.planifier(QV, llm=llm, lecteurs=[L1, L2], cache=False)
check("16. filtre oublié par un lecteur -> signalé -> ajouté -> les deux lectures concordent",
      r["statut"] == "plan" and r["plan"]["filtres"]
      and any("NOMME" in a[2] for a in llm.appels), r["statut"])
llm = faux_modele({"m1": [sans_filtre]})
l = pl.lire(QV, L1, llm=llm)
alt = [a["plan"]["filtres"] for a in l["alternatives"]]
check("16b. filtre toujours absent -> doute, lecture « avec le filtre » proposée",
      l["doute"] and alt == [[{"axe": "type_instrument", "op": "=", "valeurs": ["DERIVATIVE"]}]],
      f"{l['doute']} {alt}")
llm = faux_modele({"m1": [{"hors_catalogue": False, "mesures": ["ead_brute"],
                            "filtres": [{"axe": "instrument", "op": "=",
                                         "valeurs": ["TK_LN00001"]}]}]})
l = pl.lire("Quelle est l'exposition brute du prêt TK_LN00001 ?", L1, llm=llm)
check("16c. un instrument précis tranche déjà le type -> pas de doute",
      l["statut"] == "plan" and not l["doute"] and len(llm.appels) == 1,
      f"{l['statut']} {l['doute']}")
llm = faux_modele({"m1": [{"hors_catalogue": False, "mesures": ["ead_nette"],
                            "axes": ["type_instrument"]}]})
l = pl.lire("Quelle est la répartition de l'exposition nette entre prêts et dérivés ?", L1,
            llm=llm)
check("16d. l'axe en regroupement couvre la mention -> pas de doute",
      l["statut"] == "plan" and not l["doute"], f"{l['statut']} {l['doute']}")
n = pl.text2sql.norm("Quelle est l'EAD nette hors dérivés ?")
v = pl.valeurs_oubliees(n, pl.catalogue.compiler({"mesures": ["ead_nette"]}).plan)
check("16e. « hors dérivés » -> filtre != proposé", [x["op"] for x in v] == ["!="], str(v))
n = pl.text2sql.norm("Quelle est l'exposition nette sur les pays de l'UE ?")
v = pl.valeurs_oubliees(n, pl.catalogue.compiler({"mesures": ["ead_nette"]}).plan)
check("16f. « UE » : résidence ou risque -> aucune valeur imposée",
      len(v) == 1 and v[0]["valeur"] is None and v[0]["axes"] == ["ue_residence", "ue_risque"],
      str(v))
llm = faux_modele({"m1": [{"hors_catalogue": False, "mesures": ["montant_alloue"]}]})
l = pl.lire("Quel est le montant des protections allouées concernant des banques ?", L1, llm=llm)
check("16h. « banques » sur les protections : débiteur ou garant -> doute, rien d'imposé",
      "garant" in l["doute"] and l["alternatives"] == [], f"{l['doute']} {l['alternatives']}")
n = pl.text2sql.norm("En moyenne, combien de lignes compte une contrepartie bancaire ?")
v = pl.valeurs_oubliees(n, pl.catalogue.compiler({"mesures": ["nb_lignes"],
                                                  "moyenne_par": "contrepartie"}).plan)
check("16i. « une contrepartie bancaire » (singulier) -> TK_BANK attendu",
      [x["valeur"] for x in v] == ["TK_BANK"], str(v))
n = pl.text2sql.norm("Quelle est l'exposition totale de la banque ?")
v = pl.valeurs_oubliees(n, pl.catalogue.compiler({"mesures": ["ead_nette"]}).plan)
check("16j. « la banque » (l'établissement lui-même) -> aucun filtre exigé", v == [], str(v))
n = pl.text2sql.norm("Combien de lignes à titre d'exemple ?")
v = pl.valeurs_oubliees(n, pl.catalogue.compiler({"mesures": ["nb_lignes"]}).plan)
check("16g. « à titre de » n'est pas un titre (SECURITY)", v == [], str(v))

print(f"\n{sum(ok_total)}/{len(ok_total)} tests OK")
sys.exit(0 if all(ok_total) else 1)
