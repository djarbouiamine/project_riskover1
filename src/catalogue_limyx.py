"""
catalogue_limyx.py - Catalogue semantique de la base Limyx (snapshot P20260709001).

Pour les questions courantes, le modele de langage n'ecrit plus le SQL : il CHOISIT dans ce
catalogue (mesures, axes, filtres, conditions) et catalogue.py ecrit le SQL. Chaque regle
metier (lignes de transfert de garantie, arbres NACE / regions / taxonomie, groupes de
contreparties) est donc codee UNE fois, ici, au lieu d'etre redemandee au modele a chaque
question.

Sources : STRUCTURE_BASE.pdf ch. 2 et les resultats de reference de QUESTIONS_NL_SQL.pdf
(controles par verif_catalogue.py). Ce fichier est fait pour etre relu par le metier.

Alias utilises dans le SQL :
  e  = LM_EXPO_RESULT          (expositions)
  a  = LM_EXPO_CRM_ALLOCATION  (allocations des suretes et garanties)
  c  = LM_REF_COUNTERPARTY     (referentiel des contreparties)
  f  = LM_MKT_FX_RATE          (taux de change)
  cp = contrepartie d'une ligne d'exposition ou d'allocation, gr = garant
  pr / pk = pays de residence / pays de risque, rr / rk = leur continent
  cs = carte des secteurs NACE, ct = carte de la taxonomie, cg = carte des groupes
"""

# Base pour laquelle ce catalogue est ecrit (nom du fichier sans extension)
BASE = "limyx"

# Lien de groupe actif (STRUCTURE_BASE 2.x) : actif, sans date de fin, CONTROL ou GROUP
_LIEN_ACTIF = ("l.IS_ACTIVE_FLAG = 1 AND l.LINK_END_DT IS NULL "
               "AND l.LINK_TYPE_CD IN ('CONTROL', 'GROUP')")

# Lignes de transfert de garantie (INSTRUMENT_TYPE_CD = 'GUARANTEE') : ce ne sont pas des
# instruments. Elles portent le risque reporte sur le garant ; le meme montant figure deja
# chez le debiteur dans GUARANTEE_OUT_AMT. On les garde pour l'EAD nette, on les exclut
# pour l'EAD brute et les montants couverts (sinon double comptage).
_HORS_TRANSFERT = "e.INSTRUMENT_TYPE_CD <> 'GUARANTEE'"


def _somme_hors_transfert(colonne: str) -> str:
    return f"SUM(CASE WHEN {_HORS_TRANSFERT} THEN {colonne} ELSE 0 END)"


# =============================================================================
#  Faits : tables dont on additionne ou compte les lignes
#    perimetre : mesure ajoutee quand le perimetre est un ENSEMBLE de contreparties designe
#                indirectement (groupe, nom contenant...) : l'analyste voit combien il en compte
# =============================================================================
FAITS = {
    "expositions": dict(
        table="LM_EXPO_RESULT", alias="e",
        libelle="lignes d'exposition",
        nb_lignes=True,                       # ajoute toujours le nombre de lignes
        perimetre="nb_contreparties_exposees"),
    "protections": dict(
        table="LM_EXPO_CRM_ALLOCATION", alias="a",
        libelle="allocations des sûretés et garanties aux expositions",
        perimetre="nb_debiteurs_couverts"),
    "contreparties": dict(
        table="LM_REF_COUNTERPARTY", alias="c",
        libelle="référentiel des contreparties",
        where=["c.IS_ACTIVE_FLAG = 1"]),      # IS_ACTIVE_FLAG = 0 : ligne supprimee
    "taux_change": dict(
        table="LM_MKT_FX_RATE", alias="f",
        libelle="taux de change du snapshot",
        # question sur une devise precise : taux publies + taux calcules (inverse, croise via
        # l'euro) pour les paires absentes, la colonne « origine du taux » dit lequel (voir
        # CTES["taux_complets"]) ; liste sans devise precise : les taux publies seuls
        vue="taux_complets", ctes=["taux_complets"], origine="origine_taux",
        vue_axes=["devise_source", "devise_cible"],
        vide="Aucun taux publié ni calculable (inverse, ou croisé via l'euro) pour cette "
             "paire de devises dans ce snapshot.",
        where=["f.IS_ACTIVE_FLAG = 1"]),
}


# =============================================================================
#  Mesures
#    type : montant (en euros, convertible), nombre, pct (0-100), taux
#    sql  : agregat SQL ; derive : formule a partir d'autres mesures {nom}
#    composantes : mesures toujours affichees avec celle-ci (un ratio avec son numerateur et
#                  son denominateur, un montant compose avec ses parties) : chiffre verifiable
# =============================================================================
MESURES = {
    # ---- expositions ------------------------------------------------------------------
    "ead_nette": dict(
        fait="expositions", type="montant", libelle="EAD nette",
        sql="SUM(e.EAD_AMT)",
        definition="Exposition après sûretés et garanties, risque transféré aux garants "
                   "compris : somme de EAD_AMT sur toutes les lignes."),
    "ead_nette_debiteurs": dict(
        fait="expositions", type="montant", libelle="EAD nette des débiteurs",
        sql=_somme_hors_transfert("e.EAD_AMT"),
        definition="EAD nette sans les lignes de transfert de garantie : le risque reporté "
                   "sur les garants n'est pas compté."),
    "ead_brute": dict(
        fait="expositions", type="montant", libelle="EAD brute",
        sql=_somme_hors_transfert("e.GROSS_EAD_AMT"),
        definition="Exposition avant sûretés et garanties (GROSS_EAD_AMT), lignes de "
                   "transfert de garantie exclues."),
    "montant_suretes": dict(
        fait="expositions", type="montant", libelle="montant couvert par des sûretés",
        sql=_somme_hors_transfert("e.COLLATERAL_AMT"),
        definition="COLLATERAL_AMT, lignes de transfert de garantie exclues."),
    "montant_garanties": dict(
        fait="expositions", type="montant", libelle="montant couvert par des garanties",
        sql=_somme_hors_transfert("e.GUARANTEE_OUT_AMT"),
        definition="GUARANTEE_OUT_AMT (part transférée aux garants), lignes de transfert "
                   "de garantie exclues."),
    "montant_couvert": dict(
        fait="expositions", type="montant", libelle="montant couvert (sûretés + garanties)",
        sql=_somme_hors_transfert("e.COLLATERAL_AMT + e.GUARANTEE_OUT_AMT"),
        composantes=["montant_suretes", "montant_garanties"],
        definition="COLLATERAL_AMT + GUARANTEE_OUT_AMT, lignes de transfert exclues."),
    "taux_couverture_pct": dict(
        fait="expositions", type="pct", libelle="taux de couverture (%)",
        derive="100.0 * {montant_couvert} / NULLIF({ead_brute}, 0)",
        composantes=["ead_brute", "montant_couvert"],
        definition="Montant couvert (sûretés + garanties) / EAD brute, en pourcentage."),
    "taux_couverture_suretes_pct": dict(
        fait="expositions", type="pct", libelle="taux de couverture par les sûretés (%)",
        derive="100.0 * {montant_suretes} / NULLIF({ead_brute}, 0)",
        composantes=["ead_brute", "montant_suretes"],
        definition="Montant couvert par des sûretés / EAD brute, en pourcentage."),
    "taux_couverture_garanties_pct": dict(
        fait="expositions", type="pct", libelle="taux de couverture par les garanties (%)",
        derive="100.0 * {montant_garanties} / NULLIF({ead_brute}, 0)",
        composantes=["ead_brute", "montant_garanties"],
        definition="Montant couvert par des garanties / EAD brute, en pourcentage."),
    "montant_bilan": dict(
        fait="expositions", type="montant", libelle="montant au bilan",
        sql=_somme_hors_transfert("e.ON_BALANCE_AMT"),
        definition="Composante de bilan ON_BALANCE_AMT, lignes de transfert exclues."),
    "montant_hors_bilan": dict(
        fait="expositions", type="montant", libelle="montant hors bilan",
        sql=_somme_hors_transfert("e.OFF_BALANCE_AMT"),
        definition="Composante hors bilan OFF_BALANCE_AMT (avant facteur de conversion), "
                   "lignes de transfert exclues."),
    "nb_lignes": dict(
        fait="expositions", type="nombre", libelle="nombre de lignes d'exposition",
        sql="COUNT(*)",
        definition="Toutes les lignes, lignes de transfert de garantie comprises."),
    "nb_instruments": dict(
        fait="expositions", type="nombre", libelle="nombre d'instruments",
        sql="COUNT(DISTINCT CASE WHEN e.INSTRUMENT_TYPE_CD <> 'GUARANTEE' "
            "THEN e.INSTRUMENT_TYPE_CD || '|' || e.INSTRUMENT_CODE END)",
        conditions=["hors_lignes_transfert"],   # le perimetre devient « les instruments »
        definition="Instruments distincts ; une ligne de transfert de garantie n'est pas "
                   "un instrument (les autres mesures portent alors sur les instruments)."),
    "nb_contreparties_exposees": dict(
        fait="expositions", type="nombre", libelle="nombre de contreparties exposées",
        sql="COUNT(DISTINCT e.COUNTERPARTY_CODE)",
        definition="Contreparties distinctes portant au moins une ligne (un garant compte "
                   "par ses lignes de transfert)."),

    # ---- protections (allocations) ----------------------------------------------------
    "montant_alloue": dict(
        fait="protections", type="montant", libelle="montant de protection alloué",
        sql="SUM(a.ALLOCATED_AMT)",
        definition="Montant des sûretés et des garanties allouées aux expositions couvertes "
                   "(un filtre sur le type de protection le limite aux sûretés ou aux "
                   "garanties).",
        # texte du prompt (le modele a besoin des noms ; l'analyste lit « definition »)
        definition_modele="Sûretés ET garanties allouées aux expositions, les deux confondues "
                          "(pour les seules sûretés ou garanties : filtre type_protection). "
                          "Mêmes montants que montant_suretes et montant_garanties."),
    "risque_transfere": dict(
        fait="protections", type="montant", libelle="risque transféré aux garants",
        sql="SUM(CASE WHEN a.CRM_TYPE_CD = 'GUARANTEE' THEN a.ALLOCATED_AMT ELSE 0 END)",
        definition="Garanties allouées : risque reporté du débiteur sur son garant."),
    "nb_protections": dict(
        fait="protections", type="nombre", libelle="nombre de protections distinctes",
        sql="COUNT(DISTINCT a.CRM_CODE)",
        definition="Une même protection (CRM_CODE) peut couvrir plusieurs expositions : "
                   "elle n'est comptée qu'une fois."),
    "nb_debiteurs_couverts": dict(
        fait="protections", type="nombre", libelle="nombre de débiteurs couverts",
        sql="COUNT(DISTINCT a.COUNTERPARTY_CODE)",
        definition="Débiteurs distincts dont au moins une exposition est couverte."),
    "nb_garants": dict(
        fait="protections", type="nombre", libelle="nombre de garants",
        sql="COUNT(DISTINCT a.GUARANTOR_CPTY_CODE)",
        definition="Garants distincts (une sûreté n'a pas de garant)."),
    "nb_expositions_couvertes": dict(
        fait="protections", type="nombre", libelle="nombre d'expositions couvertes",
        sql="COUNT(DISTINCT a.INSTRUMENT_TYPE_CD || '|' || a.INSTRUMENT_CODE)",
        definition="Expositions distinctes ayant au moins une allocation."),

    # ---- referentiel des contreparties --------------------------------------------------
    "nb_contreparties": dict(
        fait="contreparties", type="nombre", libelle="nombre de contreparties",
        sql="COUNT(*)",
        definition="Contreparties actives du référentiel (IS_ACTIVE_FLAG = 1), exposées "
                   "ou non."),

    # ---- taux de change ------------------------------------------------------------------
    "taux_change": dict(
        fait="taux_change", type="taux", libelle="taux de change (cours moyen)",
        sql="MAX(f.MID_RT)", axes_requis=["devise_source", "devise_cible"],
        definition="MID_RT : 1 unité de la devise source vaut MID_RT unités de la devise "
                   "cible (un seul taux par paire dans le snapshot). Paire non publiée : taux "
                   "calculé (inverse, ou croisé via l'euro), indiqué dans « origine du taux »."),
    "origine_taux": dict(
        fait="taux_change", type="texte", libelle="origine du taux", interne=True,
        sql="MAX(f.ORIGINE)",
        definition="« publié » (LM_MKT_FX_RATE) ou la formule du taux calculé."),
}


# =============================================================================
#  Cartes des arbres (CTE) : chaque code est rattache a ses ancetres UNE fois,
#  puis la ligne d'exposition est jointe a la carte par une cle unique (pas de doublon).
# =============================================================================
CTES = {
    "carte_secteurs": [
        "secteurs_up(start_code, code, niveau) AS ("
        "SELECT SECTOR_CODE, SECTOR_CODE, SECTOR_LEVEL_NB FROM LM_REF_SECTOR "
        "UNION ALL SELECT u.start_code, p.SECTOR_CODE, p.SECTOR_LEVEL_NB FROM secteurs_up u "
        "JOIN LM_REF_SECTOR s ON s.SECTOR_CODE = u.code "
        "JOIN LM_REF_SECTOR p ON p.SECTOR_CODE = s.PARENT_SECTOR_CODE)",
        "carte_secteurs(sector_code, section, division, groupe) AS ("
        "SELECT start_code, MAX(CASE WHEN niveau IS NULL THEN code END), "
        "MAX(CASE WHEN niveau = 1 THEN code END), MAX(CASE WHEN niveau = 2 THEN code END) "
        "FROM secteurs_up GROUP BY start_code)",
    ],
    "carte_regions": [
        "regions_up(start_code, code, parent) AS ("
        "SELECT REGION_CODE, REGION_CODE, PARENT_REGION_CODE FROM LM_REF_REGION "
        "UNION ALL SELECT u.start_code, r.REGION_CODE, r.PARENT_REGION_CODE FROM regions_up u "
        "JOIN LM_REF_REGION r ON r.REGION_CODE = u.parent)",
        # continent = la zone dont le parent est WORLD (un pays peut pointer directement dessus)
        "carte_regions(region_code, continent) AS ("
        "SELECT start_code, MAX(CASE WHEN parent = 'WORLD' THEN code END) "
        "FROM regions_up GROUP BY start_code)",
    ],
    "carte_types": [
        "types_up(start_code, code, parent) AS ("
        "SELECT INSTRUMENT_TYPE_CODE, INSTRUMENT_TYPE_CODE, PARENT_INSTRUMENT_TYPE_CODE "
        "FROM LM_REF_INSTRUMENT_TYPE "
        "UNION ALL SELECT u.start_code, t.INSTRUMENT_TYPE_CODE, t.PARENT_INSTRUMENT_TYPE_CODE "
        "FROM types_up u JOIN LM_REF_INSTRUMENT_TYPE t ON t.INSTRUMENT_TYPE_CODE = u.parent)",
        # classe = ON_BALANCE ou OFF_BALANCE (sous ALL_INSTRUMENT) ; GUARANTEE est sous OFF_BALANCE
        "carte_types(type_code, classe) AS ("
        "SELECT start_code, MAX(CASE WHEN parent = 'ALL_INSTRUMENT' THEN code END) "
        "FROM types_up GROUP BY start_code)",
    ],
    # Taux de change : le snapshot ne publie que X -> EUR. Une paire absente est calculee :
    # inverse (EUR -> USD = 1 / taux USD -> EUR) ou croisee via l'euro (USD -> GBP =
    # taux USD -> EUR / taux GBP -> EUR). ORIGINE dit comment chaque taux est obtenu.
    "taux_complets": [
        "taux_complets(FROM_CURRENCY_CODE, TO_CURRENCY_CODE, MID_RT, IS_ACTIVE_FLAG, ORIGINE) "
        "AS (SELECT FROM_CURRENCY_CODE, TO_CURRENCY_CODE, MID_RT, IS_ACTIVE_FLAG, 'publié' "
        "FROM LM_MKT_FX_RATE "
        "UNION ALL SELECT r.TO_CURRENCY_CODE, r.FROM_CURRENCY_CODE, 1.0 / r.MID_RT, 1, "
        "'calculé : 1 / taux ' || r.FROM_CURRENCY_CODE || ' -> ' || r.TO_CURRENCY_CODE "
        "FROM LM_MKT_FX_RATE r WHERE r.IS_ACTIVE_FLAG = 1 AND r.MID_RT <> 0 AND NOT EXISTS ("
        "SELECT 1 FROM LM_MKT_FX_RATE d WHERE d.IS_ACTIVE_FLAG = 1 "
        "AND d.FROM_CURRENCY_CODE = r.TO_CURRENCY_CODE AND d.TO_CURRENCY_CODE = r.FROM_CURRENCY_CODE) "
        "UNION ALL SELECT a.FROM_CURRENCY_CODE, b.FROM_CURRENCY_CODE, a.MID_RT / b.MID_RT, 1, "
        "'calculé via EUR : taux ' || a.FROM_CURRENCY_CODE || ' -> EUR / taux ' "
        "|| b.FROM_CURRENCY_CODE || ' -> EUR' "
        "FROM LM_MKT_FX_RATE a JOIN LM_MKT_FX_RATE b ON a.TO_CURRENCY_CODE = 'EUR' "
        "AND b.TO_CURRENCY_CODE = 'EUR' AND a.FROM_CURRENCY_CODE <> b.FROM_CURRENCY_CODE "
        "WHERE a.IS_ACTIVE_FLAG = 1 AND b.IS_ACTIVE_FLAG = 1 AND b.MID_RT <> 0 AND NOT EXISTS ("
        "SELECT 1 FROM LM_MKT_FX_RATE d WHERE d.IS_ACTIVE_FLAG = 1 AND ("
        "(d.FROM_CURRENCY_CODE = a.FROM_CURRENCY_CODE AND d.TO_CURRENCY_CODE = b.FROM_CURRENCY_CODE) "
        "OR (d.FROM_CURRENCY_CODE = b.FROM_CURRENCY_CODE "
        "AND d.TO_CURRENCY_CODE = a.FROM_CURRENCY_CODE))))",
    ],
    "carte_groupes": [
        # tete de groupe : on remonte les liens actifs jusqu'a la contrepartie sans mere
        # (verifie : une filiale a au plus une mere, profondeur 2)
        "groupes_up(cpty, tete, niveau) AS ("
        "SELECT COUNTERPARTY_CODE, COUNTERPARTY_CODE, 0 FROM LM_REF_COUNTERPARTY "
        "UNION ALL SELECT u.cpty, l.SOURCE_CPTY_CODE, u.niveau + 1 FROM groupes_up u "
        f"JOIN LM_REF_COUNTERPARTY_LINK l ON l.TARGET_CPTY_CODE = u.tete AND {_LIEN_ACTIF} "
        "WHERE u.niveau < 10)",
        "carte_groupes(cpty, tete) AS ("
        "SELECT cpty, tete FROM (SELECT cpty, tete, ROW_NUMBER() OVER "
        "(PARTITION BY cpty ORDER BY niveau DESC) AS rn FROM groupes_up) WHERE rn = 1)",
    ],
}


# =============================================================================
#  Jointures, par fait : toutes en LEFT JOIN sur une cle UNIQUE (verifie par
#  verif_catalogue.py) -> aucune ligne perdue ni dupliquee.
# =============================================================================
_CP = ("LEFT JOIN LM_REF_COUNTERPARTY cp ON cp.SNAPSHOT_KEY = {f}.SNAPSHOT_KEY "
       "AND cp.COUNTERPARTY_CODE = {f}.COUNTERPARTY_CODE")

JOINTURES = {
    "expositions": {
        "cp": dict(sql=_CP.format(f="e")),
        "pays_res": dict(sql="LEFT JOIN LM_REF_COUNTRY pr ON pr.COUNTRY_CODE = cp.COUNTRY_CODE",
                         deps=["cp"]),
        "pays_rsq": dict(sql="LEFT JOIN LM_REF_COUNTRY pk ON pk.COUNTRY_CODE = e.RISK_COUNTRY_CODE"),
        "cont_res": dict(sql="LEFT JOIN carte_regions rr ON rr.region_code = pr.REGION_CODE",
                         deps=["pays_res"], ctes=["carte_regions"]),
        "cont_rsq": dict(sql="LEFT JOIN carte_regions rk ON rk.region_code = pk.REGION_CODE",
                         deps=["pays_rsq"], ctes=["carte_regions"]),
        "secteurs": dict(sql="LEFT JOIN carte_secteurs cs ON cs.sector_code = e.SECTOR_CODE",
                         ctes=["carte_secteurs"]),
        "types": dict(sql="LEFT JOIN carte_types ct ON ct.type_code = e.INSTRUMENT_TYPE_CD",
                      ctes=["carte_types"]),
        "groupes": dict(sql="LEFT JOIN carte_groupes cg ON cg.cpty = e.COUNTERPARTY_CODE",
                        ctes=["carte_groupes"]),
    },
    "protections": {
        "cp": dict(sql=_CP.format(f="a")),
        "garant": dict(sql="LEFT JOIN LM_REF_COUNTERPARTY gr ON gr.SNAPSHOT_KEY = a.SNAPSHOT_KEY "
                           "AND gr.COUNTERPARTY_CODE = a.GUARANTOR_CPTY_CODE"),
        "pays_res": dict(sql="LEFT JOIN LM_REF_COUNTRY pr ON pr.COUNTRY_CODE = cp.COUNTRY_CODE",
                         deps=["cp"]),
        "cont_res": dict(sql="LEFT JOIN carte_regions rr ON rr.region_code = pr.REGION_CODE",
                         deps=["pays_res"], ctes=["carte_regions"]),
        "groupes": dict(sql="LEFT JOIN carte_groupes cg ON cg.cpty = a.COUNTERPARTY_CODE",
                        ctes=["carte_groupes"]),
    },
    "contreparties": {
        "pays_res": dict(sql="LEFT JOIN LM_REF_COUNTRY pr ON pr.COUNTRY_CODE = c.COUNTRY_CODE"),
        "cont_res": dict(sql="LEFT JOIN carte_regions rr ON rr.region_code = pr.REGION_CODE",
                         deps=["pays_res"], ctes=["carte_regions"]),
        "secteurs": dict(sql="LEFT JOIN carte_secteurs cs ON cs.sector_code = c.SECTOR_CODE",
                         ctes=["carte_secteurs"]),
        "groupes": dict(sql="LEFT JOIN carte_groupes cg ON cg.cpty = c.COUNTERPARTY_CODE",
                        ctes=["carte_groupes"]),
    },
    "taux_change": {},
}


def _drapeau(colonne: str, oui: str) -> str:
    """Drapeau 0 / 1 d'un referentiel -> 'UE' / 'HORS_UE' (NULL reste NULL : pays inconnu)."""
    return f"CASE WHEN {colonne} = 1 THEN '{oui}' WHEN {colonne} = 0 THEN 'HORS_{oui}' END"


# =============================================================================
#  Axes : pour regrouper (« par X ») ou filtrer (« X = ... »)
#    par_fait : cle (code regroupe), joins, filtre (expression comparee aux valeurs, si
#               differente de la cle), nom + joins_nom (pour « le nom contient ... »),
#               libelle (si l'axe change de sens dans cette source : debiteur couvert)
#    etiquette : (table, colonne code, colonne libelle) -> libelle affiche a cote du code
#    valeurs : liste fermee ; verif : requete a un parametre (?) qui renvoie (code, libelle)
#    sous_requete : la valeur filtree est d'abord transformee (ex. membre -> tete de groupe)
# =============================================================================
_PAYS = ("LM_REF_COUNTRY", "COUNTRY_CODE", "COUNTRY_NAME")
_REGION = ("LM_REF_REGION", "REGION_CODE", "REGION_NAME")
_SECTEUR = ("LM_REF_SECTOR", "SECTOR_CODE", "SECTOR_NAME")
_CPTY = ("LM_REF_COUNTERPARTY", "COUNTERPARTY_CODE", "COUNTERPARTY_NAME")
_TYPE_INSTR = ("LM_REF_INSTRUMENT_TYPE", "INSTRUMENT_TYPE_CODE", "INSTRUMENT_TYPE_NAME")
_DEVISE = ("LM_REF_CURRENCY", "CURRENCY_CODE", "CURRENCY_NAME")
_CODE_COURT = "substr({f}.INSTRUMENT_CODE, 1, instr({f}.INSTRUMENT_CODE, '|') - 1)"


def _verif_secteur(niveau: str) -> str:
    return ("SELECT SECTOR_CODE, SECTOR_NAME FROM LM_REF_SECTOR WHERE norm(SECTOR_CODE) = "
            f"norm(?) AND SECTOR_LEVEL_NB {niveau}")


_VERIF_CONTINENT = ("SELECT REGION_CODE, REGION_NAME FROM LM_REF_REGION WHERE "
                    "norm(REGION_CODE) = norm(?) AND PARENT_REGION_CODE = 'WORLD'")
_VERIF_REGION = ("SELECT r.REGION_CODE, r.REGION_NAME FROM LM_REF_REGION r WHERE "
                 "norm(r.REGION_CODE) = norm(?) AND EXISTS (SELECT 1 FROM LM_REF_COUNTRY k "
                 "WHERE k.REGION_CODE = r.REGION_CODE)")

AXES = {
    "type_instrument": dict(
        libelle="type d'instrument",
        aide="LOAN prêt, ACCOUNT compte, SECURITY titre, DERIVATIVE dérivé, FACILITY "
             "facilité, GUARANTEE ligne de transfert de garantie",
        par_fait={"expositions": dict(cle="e.INSTRUMENT_TYPE_CD"),
                  "protections": dict(cle="a.INSTRUMENT_TYPE_CD")},
        etiquette=_TYPE_INSTR,
        verif="SELECT INSTRUMENT_TYPE_CODE, INSTRUMENT_TYPE_NAME FROM LM_REF_INSTRUMENT_TYPE "
              "WHERE norm(INSTRUMENT_TYPE_CODE) = norm(?) "
              "AND PARENT_INSTRUMENT_TYPE_CODE IN ('ON_BALANCE', 'OFF_BALANCE')"),
    "classe_bilan": dict(
        libelle="classe de bilan (taxonomie des instruments)",
        aide="ON_BALANCE bilan, OFF_BALANCE hors bilan",
        par_fait={"expositions": dict(cle="ct.classe", joins=["types"])},
        etiquette=_TYPE_INSTR, valeurs=["ON_BALANCE", "OFF_BALANCE"]),
    "instrument": dict(
        libelle="instrument",
        aide="code d'instrument, ex. TK_LN00001 (clé stockée : CODE|PORTEFEUILLE|DATE)",
        par_fait={"expositions": dict(cle="e.INSTRUMENT_CODE",
                                      filtre=_CODE_COURT.format(f="e")),
                  "protections": dict(cle="a.INSTRUMENT_CODE",
                                      filtre=_CODE_COURT.format(f="a"))},
        verif="SELECT substr(INSTRUMENT_CODE, 1, instr(INSTRUMENT_CODE, '|') - 1), NULL "
              "FROM LM_EXPO_RESULT WHERE INSTRUMENT_CODE LIKE ? || '|%' LIMIT 1"),
    "contrepartie": dict(
        libelle="contrepartie",
        aide="code TK_CP..... ; pour chercher par nom, filtre « contient » ; source "
             "protections : le débiteur couvert",
        par_fait={"expositions": dict(cle="e.COUNTERPARTY_CODE",
                                      nom="cp.COUNTERPARTY_NAME", joins_nom=["cp"]),
                  "protections": dict(cle="a.COUNTERPARTY_CODE", libelle="débiteur couvert",
                                      nom="cp.COUNTERPARTY_NAME", joins_nom=["cp"]),
                  "contreparties": dict(cle="c.COUNTERPARTY_CODE", nom="c.COUNTERPARTY_NAME")},
        etiquette=_CPTY),
    "garant": dict(
        libelle="garant",
        aide="contrepartie qui garantit l'exposition d'un débiteur",
        par_fait={"protections": dict(cle="a.GUARANTOR_CPTY_CODE",
                                      nom="gr.COUNTERPARTY_NAME", joins_nom=["garant"])},
        etiquette=_CPTY),
    # Attributs du GARANT (source protections) : « garants qui sont des banques », « garanties
    # apportées par des garants allemands ». Sur cette source, type_contrepartie,
    # pays_residence... décrivent le DÉBITEUR couvert, pas le garant.
    "type_garant": dict(
        libelle="type de contrepartie du garant",
        aide="TK_BANK banque, TK_CORP entreprise, TK_RETAIL particulier ; le GARANT, pas le "
             "débiteur couvert (une sûreté n'a pas de garant)",
        par_fait={"protections": dict(cle="gr.COUNTERPARTY_TYPE_CD", joins=["garant"])},
        etiquette=("LM_REF_COUNTERPARTY_TYPE", "COUNTERPARTY_TYPE_CD", "COUNTERPARTY_TYPE_NAME")),
    "pays_garant": dict(
        libelle="pays de résidence du garant",
        aide="code ISO à 2 lettres ; le GARANT, pas le débiteur couvert",
        par_fait={"protections": dict(cle="gr.COUNTRY_CODE", joins=["garant"])},
        etiquette=_PAYS),
    "type_contrepartie": dict(
        libelle="type de contrepartie",
        aide="TK_BANK banque, TK_CORP entreprise, TK_RETAIL particulier (détail) ; source "
             "protections : le débiteur couvert (le garant : type_garant)",
        par_fait={"expositions": dict(cle="cp.COUNTERPARTY_TYPE_CD", joins=["cp"]),
                  "protections": dict(cle="cp.COUNTERPARTY_TYPE_CD", joins=["cp"],
                                      libelle="type de contrepartie du débiteur couvert"),
                  "contreparties": dict(cle="c.COUNTERPARTY_TYPE_CD")},
        etiquette=("LM_REF_COUNTERPARTY_TYPE", "COUNTERPARTY_TYPE_CD", "COUNTERPARTY_TYPE_NAME")),
    "groupe": dict(
        libelle="groupe de contreparties (tête de groupe)",
        aide="chaque filiale est rattachée à sa tête de groupe par les liens actifs ; une "
             "contrepartie sans mère est sa propre tête",
        par_fait={"expositions": dict(cle="cg.tete", joins=["groupes"]),
                  "protections": dict(cle="cg.tete", joins=["groupes"],
                                      libelle="groupe du débiteur couvert (tête de groupe)"),
                  "contreparties": dict(cle="cg.tete", joins=["groupes"])},
        sous_requete="SELECT g2.tete FROM carte_groupes g2 WHERE g2.cpty IN ({valeurs})",
        etiquette=_CPTY),
    "pays_residence": dict(
        libelle="pays de résidence de la contrepartie",
        aide="code ISO à 2 lettres (FR, DE, US...) ; « résidents », « pays de la contrepartie » ; "
             "source protections : le débiteur couvert (le garant : pays_garant)",
        par_fait={"expositions": dict(cle="cp.COUNTRY_CODE", joins=["cp"]),
                  "protections": dict(cle="cp.COUNTRY_CODE", joins=["cp"],
                                      libelle="pays de résidence du débiteur couvert"),
                  "contreparties": dict(cle="c.COUNTRY_CODE")},
        etiquette=_PAYS),
    "region_residence": dict(
        libelle="région de résidence (ex. Europe de l'Ouest)",
        par_fait={"expositions": dict(cle="pr.REGION_CODE", joins=["pays_res"]),
                  "protections": dict(cle="pr.REGION_CODE", joins=["pays_res"],
                                      libelle="région de résidence du débiteur couvert"),
                  "contreparties": dict(cle="pr.REGION_CODE", joins=["pays_res"])},
        etiquette=_REGION, verif=_VERIF_REGION),
    "continent_residence": dict(
        libelle="continent de résidence",
        aide="AMER, EMEA, APAC, ANTARCTICA ; continent du pays de résidence de la contrepartie",
        par_fait={"expositions": dict(cle="rr.continent", joins=["cont_res"]),
                  "protections": dict(cle="rr.continent", joins=["cont_res"],
                                      libelle="continent de résidence du débiteur couvert"),
                  "contreparties": dict(cle="rr.continent", joins=["cont_res"])},
        etiquette=_REGION, verif=_VERIF_CONTINENT),
    "pays_risque": dict(
        libelle="pays de risque",
        aide="non renseigné sur environ la moitié des lignes",
        par_fait={"expositions": dict(cle="e.RISK_COUNTRY_CODE")},
        etiquette=_PAYS),
    "region_risque": dict(
        libelle="région du pays de risque",
        par_fait={"expositions": dict(cle="e.REGION_CODE")},
        etiquette=_REGION, verif=_VERIF_REGION),
    "continent_risque": dict(
        libelle="continent du pays de risque",
        par_fait={"expositions": dict(cle="rk.continent", joins=["cont_rsq"])},
        etiquette=_REGION, verif=_VERIF_CONTINENT),
    # Appartenance du pays a l'Union europeenne / a l'OCDE (LM_REF_COUNTRY) : ce ne sont NI
    # une region NI un continent (l'UE n'est pas l'Europe de l'Ouest).
    "ue_residence": dict(
        libelle="pays de résidence membre de l'Union européenne",
        aide="UE (pays membre de l'Union européenne), HORS_UE",
        par_fait={f: dict(cle=_drapeau("pr.IS_EU_FLAG", "UE"), joins=["pays_res"],
                          **({"libelle": "pays de résidence du débiteur couvert membre de "
                                         "l'Union européenne"} if f == "protections" else {}))
                  for f in ("expositions", "protections", "contreparties")},
        valeurs=["UE", "HORS_UE"]),
    "ocde_residence": dict(
        libelle="pays de résidence membre de l'OCDE",
        aide="OCDE (pays membre de l'OCDE), HORS_OCDE",
        par_fait={f: dict(cle=_drapeau("pr.IS_OECD_FLAG", "OCDE"), joins=["pays_res"],
                          **({"libelle": "pays de résidence du débiteur couvert membre de "
                                         "l'OCDE"} if f == "protections" else {}))
                  for f in ("expositions", "protections", "contreparties")},
        valeurs=["OCDE", "HORS_OCDE"]),
    "ue_risque": dict(
        libelle="pays de risque membre de l'Union européenne",
        aide="UE, HORS_UE ; non renseigné si le pays de risque ne l'est pas",
        par_fait={"expositions": dict(cle=_drapeau("pk.IS_EU_FLAG", "UE"), joins=["pays_rsq"])},
        valeurs=["UE", "HORS_UE"]),
    "ocde_risque": dict(
        libelle="pays de risque membre de l'OCDE",
        aide="OCDE, HORS_OCDE ; non renseigné si le pays de risque ne l'est pas",
        par_fait={"expositions": dict(cle=_drapeau("pk.IS_OECD_FLAG", "OCDE"),
                                      joins=["pays_rsq"])},
        valeurs=["OCDE", "HORS_OCDE"]),
    "secteur_section": dict(
        libelle="section NACE",
        aide="lettre : C industrie manufacturière, F construction, K finance et assurance...",
        par_fait={"expositions": dict(cle="cs.section", joins=["secteurs"]),
                  "contreparties": dict(cle="cs.section", joins=["secteurs"])},
        etiquette=_SECTEUR, verif=_verif_secteur("IS NULL")),
    "secteur_division": dict(
        libelle="division NACE",
        aide="2 chiffres, ex. 10 fabrication de produits alimentaires",
        par_fait={"expositions": dict(cle="cs.division", joins=["secteurs"]),
                  "contreparties": dict(cle="cs.division", joins=["secteurs"])},
        etiquette=_SECTEUR, verif=_verif_secteur("= 1")),
    "secteur_groupe": dict(
        libelle="groupe NACE",
        aide="ex. 10.1",
        par_fait={"expositions": dict(cle="cs.groupe", joins=["secteurs"]),
                  "contreparties": dict(cle="cs.groupe", joins=["secteurs"])},
        etiquette=_SECTEUR, verif=_verif_secteur("= 2")),
    "secteur_classe": dict(
        libelle="classe NACE",
        aide="ex. 10.11 (niveau le plus fin, celui des lignes d'exposition)",
        par_fait={"expositions": dict(cle="e.SECTOR_CODE"),
                  "contreparties": dict(cle="c.SECTOR_CODE")},
        etiquette=_SECTEUR, verif=_verif_secteur("= 3")),
    "devise_origine": dict(
        libelle="devise d'origine de l'opération",
        aide="EUR, USD, GBP ; les montants restent en euros",
        par_fait={"expositions": dict(cle="e.CURRENCY_CODE")},
        etiquette=_DEVISE),
    "portefeuille_comptable": dict(
        libelle="portefeuille comptable (banking book / trading book)",
        aide="BANKBOOK portefeuille bancaire (banking book), TRADING portefeuille de "
             "négociation (trading book) ; non renseigné pour les dérivés et les lignes de "
             "transfert de garantie",
        par_fait={"expositions": dict(cle="e.BUSINESS_UNIT_CODE")},
        valeurs=["BANKBOOK", "TRADING"]),
    "facteur_conversion": dict(
        libelle="facteur de conversion (CCF)",
        aide="0.4, 1.0 ou 1.4 (taux, 1.0 = 100 %) ; non renseigné sur une partie des lignes",
        par_fait={"expositions": dict(cle="e.CCF_RT")},
        valeurs=["0.4", "1.0", "1.4"]),
    "entite_juridique": dict(
        libelle="entité juridique du groupe bancaire",
        par_fait={"expositions": dict(cle="e.LEGAL_ENTITY_CODE")},
        etiquette=("LM_REF_LEGAL_ENTITY", "LEGAL_ENTITY_CODE", "LEGAL_ENTITY_NAME")),
    "type_protection": dict(
        libelle="type de protection",
        aide="COLLATERAL sûreté, GUARANTEE garantie",
        par_fait={"protections": dict(cle="a.CRM_TYPE_CD")},
        valeurs=["COLLATERAL", "GUARANTEE"]),
    "protection": dict(
        libelle="protection (sûreté ou garantie)",
        aide="code de la sûreté ou de la garantie (CRM_CODE) ; une protection peut couvrir "
             "plusieurs expositions ; « par garantie », « d'une sûreté », « par protection » "
             "désignent cet axe (une allocation = une protection affectée à UNE exposition)",
        par_fait={"protections": dict(cle="a.CRM_CODE")},
        verif="SELECT CRM_CODE, NULL FROM LM_EXPO_CRM_ALLOCATION WHERE norm(CRM_CODE) = norm(?) "
              "LIMIT 1"),
    "devise_source": dict(
        libelle="devise source du taux",
        par_fait={"taux_change": dict(cle="f.FROM_CURRENCY_CODE")},
        etiquette=_DEVISE),
    "devise_cible": dict(
        libelle="devise cible du taux",
        par_fait={"taux_change": dict(cle="f.TO_CURRENCY_CODE")},
        etiquette=_DEVISE),
}


# =============================================================================
#  Conditions : filtres oui / non qui ne sont pas un axe
# =============================================================================
_ALLOC_DE_E = ("SELECT 1 FROM LM_EXPO_CRM_ALLOCATION x WHERE x.SNAPSHOT_KEY = e.SNAPSHOT_KEY "
               "AND x.INSTRUMENT_TYPE_CD = e.INSTRUMENT_TYPE_CD "
               "AND x.INSTRUMENT_CODE = e.INSTRUMENT_CODE")
_ALLOC_DE_C = ("SELECT 1 FROM LM_EXPO_CRM_ALLOCATION x WHERE x.SNAPSHOT_KEY = c.SNAPSHOT_KEY")
_LIEN_DE_C = ("SELECT 1 FROM LM_REF_COUNTERPARTY_LINK l WHERE l.SNAPSHOT_KEY = c.SNAPSHOT_KEY "
              f"AND {_LIEN_ACTIF}")
_LIEN_DE_E = ("SELECT 1 FROM LM_REF_COUNTERPARTY_LINK l WHERE l.SNAPSHOT_KEY = e.SNAPSHOT_KEY "
              f"AND {_LIEN_ACTIF}")

CONDITIONS = {
    "sans_surete": dict(
        libelle="sans aucune sûreté",
        par_fait={"expositions": f"NOT EXISTS ({_ALLOC_DE_E} AND x.CRM_TYPE_CD = 'COLLATERAL')"}),
    "avec_surete": dict(
        libelle="couvertes par au moins une sûreté",
        par_fait={"expositions": f"EXISTS ({_ALLOC_DE_E} AND x.CRM_TYPE_CD = 'COLLATERAL')"}),
    "sans_garantie": dict(
        libelle="sans aucune garantie",
        par_fait={"expositions": f"NOT EXISTS ({_ALLOC_DE_E} AND x.CRM_TYPE_CD = 'GUARANTEE')"}),
    "avec_garantie": dict(
        libelle="couvertes par au moins une garantie",
        par_fait={"expositions": f"EXISTS ({_ALLOC_DE_E} AND x.CRM_TYPE_CD = 'GUARANTEE')"}),
    "hors_lignes_transfert": dict(
        libelle="hors lignes de transfert de garantie",
        par_fait={"expositions": _HORS_TRANSFERT}),
    "lignes_transfert": dict(
        libelle="lignes de transfert de garantie seulement",
        par_fait={"expositions": "e.INSTRUMENT_TYPE_CD = 'GUARANTEE'"}),
    "est_garant": dict(
        libelle="qui se portent garantes d'au moins un débiteur",
        par_fait={"contreparties": f"EXISTS ({_ALLOC_DE_C} "
                                   "AND x.GUARANTOR_CPTY_CODE = c.COUNTERPARTY_CODE)"}),
    "couverte_par_garantie": dict(
        libelle="dont une exposition est couverte par une garantie",
        par_fait={"contreparties": f"EXISTS ({_ALLOC_DE_C} AND x.COUNTERPARTY_CODE = "
                                   "c.COUNTERPARTY_CODE AND x.CRM_TYPE_CD = 'GUARANTEE')"}),
    "couverte_par_surete": dict(
        libelle="dont une exposition est couverte par une sûreté",
        par_fait={"contreparties": f"EXISTS ({_ALLOC_DE_C} AND x.COUNTERPARTY_CODE = "
                                   "c.COUNTERPARTY_CODE AND x.CRM_TYPE_CD = 'COLLATERAL')"}),
    "a_une_mere": dict(
        libelle="qui SONT des filiales : elles ont une société mère (lien actif)",
        par_fait={"contreparties": f"EXISTS ({_LIEN_DE_C} "
                                   "AND l.TARGET_CPTY_CODE = c.COUNTERPARTY_CODE)",
                  "expositions": f"EXISTS ({_LIEN_DE_E} "
                                 "AND l.TARGET_CPTY_CODE = e.COUNTERPARTY_CODE)"}),
    "est_mere": dict(
        libelle="qui SONT des sociétés mères : elles ont au moins une filiale (lien actif)",
        par_fait={"contreparties": f"EXISTS ({_LIEN_DE_C} "
                                   "AND l.SOURCE_CPTY_CODE = c.COUNTERPARTY_CODE)",
                  "expositions": f"EXISTS ({_LIEN_DE_E} "
                                 "AND l.SOURCE_CPTY_CODE = e.COUNTERPARTY_CODE)"}),
    "exposee": dict(
        libelle="qui ont au moins une ligne d'exposition",
        par_fait={"contreparties": "EXISTS (SELECT 1 FROM LM_EXPO_RESULT x WHERE "
                                   "x.SNAPSHOT_KEY = c.SNAPSHOT_KEY "
                                   "AND x.COUNTERPARTY_CODE = c.COUNTERPARTY_CODE)"}),
}
# Conditions CONTRAIRES (« aucune exposition », « sans société mère »...) : NOT de la
# condition positive, ecrites une fois ici (le modele ne doit pas bricoler une negation).
CONTRAIRES = {
    "exposee": ("non_exposee", "qui n'ont AUCUNE ligne d'exposition"),
    "est_garant": ("non_garant", "qui ne se portent garantes d'AUCUN débiteur"),
    "couverte_par_garantie": ("non_couverte_par_garantie",
                              "dont AUCUNE exposition n'est couverte par une garantie"),
    "couverte_par_surete": ("non_couverte_par_surete",
                            "dont AUCUNE exposition n'est couverte par une sûreté"),
    "a_une_mere": ("sans_mere", "qui n'ont PAS de société mère (lien actif)"),
    "est_mere": ("sans_filiale", "qui n'ont AUCUNE filiale (lien actif)"),
}
for _pos, (_neg, _lib) in CONTRAIRES.items():
    CONDITIONS[_neg] = dict(libelle=_lib, par_fait={
        f: f"NOT {expr}" for f, expr in CONDITIONS[_pos]["par_fait"].items()})
# les conditions des expositions ont deja leur contraire (avec / sans)
CONTRAIRES_NOMS = {**{p: n for p, (n, _) in CONTRAIRES.items()},
                   "avec_surete": "sans_surete", "avec_garantie": "sans_garantie"}

# Valeurs qu'une question NOMME en francais (« des dérivés », « les banques ») : le plan doit
# alors porter l'axe (filtre ou regroupement), ou un axe qui tranche deja (une contrepartie
# precise a un type ; une liste de pays decide de l'UE). Sinon un lecteur a probablement
# oublie le filtre : controle de couverture du planificateur. Memes mots que les « aide » des
# axes. (motif sur la question normalisee, axe, valeur proposee ou None si l'axe est ambigu,
# axes equivalents (le filtre peut aussi y aller), axes qui tranchent deja)
_ENTITES = ("contrepartie", "garant", "instrument")
_PAYS = ("pays_residence", "pays_risque")
VALEURS_NOMMEES = (
    (r"\bprets?\b", "type_instrument", "LOAN", (), _ENTITES),
    (r"\bcomptes\b|\bcomptes? (?:courants?|bancaires?)\b", "type_instrument", "ACCOUNT", (),
     _ENTITES),
    (r"(?<!\ba )(?<!\bau )\btitres?\b", "type_instrument", "SECURITY", (), _ENTITES),
    (r"\bderives?\b|\bderivatives?\b", "type_instrument", "DERIVATIVE", (), _ENTITES),
    (r"\bfacilites?\b", "type_instrument", "FACILITY", (), _ENTITES),
    # « garants qui sont des banques » : type_garant (controle garant / debiteur a part)
    # « la banque » (au singulier) peut etre l'etablissement lui-meme : pluriel seulement ;
    # « une contrepartie bancaire » est sans ambiguite
    (r"\bbanques\b|\bcontreparties? bancaires?\b", "type_contrepartie", "TK_BANK",
     ("type_garant",), _ENTITES),
    (r"\bentreprises\b|\bcorporates?\b", "type_contrepartie", "TK_CORP", ("type_garant",),
     _ENTITES),
    (r"\bparticuliers\b|\bclientele de detail\b|\bretail\b", "type_contrepartie", "TK_RETAIL",
     ("type_garant",), _ENTITES),
    (r"\btrading\b|\bportefeuille de negociation\b", "portefeuille_comptable", "TRADING", (),
     _ENTITES),
    (r"\bbanking book\b|\bportefeuille bancaire\b", "portefeuille_comptable", "BANKBOOK", (),
     _ENTITES),
    # residence ou risque : pas de valeur proposee d'office
    (r"\bue\b|\bunion europeenne\b", "ue_residence", None, ("ue_risque",), _PAYS),
    (r"\bocde\b|\boecd\b", "ocde_residence", None, ("ocde_risque",), _PAYS),
)


# Conversion de devise : les montants sont en euros ; LM_MKT_FX_RATE donne
# 1 FROM_CURRENCY_CODE = MID_RT EUR, donc montant en devise = montant en euros / MID_RT.
DEVISE_BASE = "EUR"
TAUX_CONVERSION = ("SELECT f.MID_RT FROM LM_MKT_FX_RATE f WHERE f.IS_ACTIVE_FLAG = 1 "
                   "AND f.TO_CURRENCY_CODE = 'EUR' AND f.FROM_CURRENCY_CODE = {devise}")
# Devises vers lesquelles on peut convertir (celles qui ont un taux vers l'euro)
DEVISES_CONVERSION = ("SELECT f.FROM_CURRENCY_CODE FROM LM_MKT_FX_RATE f "
                      "WHERE f.IS_ACTIVE_FLAG = 1 AND f.TO_CURRENCY_CODE = 'EUR'")
