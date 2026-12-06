"""
guard.py - Garde d'entree du text-to-SQL : decide AVANT d'appeler le modele.

Pourquoi : le modele ne voit que les tables livrees. Si on lui demande une notion absente
(echeances, limites, notations...), il cherche une colonne qui ressemble et repond un chiffre
plausible mais faux (« faux silencieux », QUESTIONS_NL_SQL.pdf). La garde reconnait ces
questions par des mots-cles et repond tout de suite, sans appel au modele :

  1. REFUS           questions qui ne seront jamais traitees : donnees de l'application
                     (utilisateurs, mots de passe), ecriture dans la base, comparaison entre
                     snapshots, question hors du domaine (aucun terme metier) ;
  2. HORS_LIVRAISON  notion dans une table NON livree ou une colonne vide : on donne la
                     raison et ce qui rendrait la question traitable, jamais de chiffre ;
  3. sinon           la question passe au text-to-SQL. Le prompt recoit aussi la liste des
                     notions hors livraison (prompt_section()), pour le cas ou la garde ne
                     reconnait pas une formulation.

Les regles dependent de la base : elles sont rangees par nom de fichier (limyx.db -> "limyx").
Une base sans regles n'a pas de garde.

Usage direct :
    python src/guard.py "Combien de prets arrivent a echeance avant 2031 ?"
"""
import re
import sys
import unicodedata
from pathlib import Path
from typing import Dict, List, Optional


def norm(text: str) -> str:
    s = unicodedata.normalize("NFD", str(text).lower())
    s = "".join(c for c in s if unicodedata.category(c) != "Mn")
    s = s.replace("’", "'")
    return re.sub(r"\s+", " ", s).strip()


# =============================================================================
#  Regles de la base Limyx (snapshot P20260709001, perimetre exposition)
#  Motifs ecrits en minuscules SANS accents (la question est normalisee avant).
# =============================================================================
LIMYX_REFUS = [
    {"id": "APPLICATION",
     "motifs": [r"\butilisateurs?\b", r"mots? de passe", r"\bpassword", r"\bsessions?\b",
                r"\blogin", r"\blm_app", r"comptes? (applicatifs?|utilisateurs?)",
                r"\bconnecte(e|s)? (a|sur) l'application", r"\bde l'application\b",
                r"\bdroits? d'acces"],
     "message": "Je ne peux pas répondre : les données de l'application (comptes, mots de passe, "
                "sessions, tables LM_APP_*) ne sont pas accessibles à cet outil."},
    {"id": "ECRITURE",
     "motifs": [r"\b(supprime|efface|modifie|insere|ajoute|corrige|mets? a jour)\b.*\b(ligne|table|base|donnee|contrepartie|exposition|garantie|surete|montant)",
                r"\b(delete|update|insert|drop|truncate|alter)\b",
                # remise a zero : toujours une ecriture, quel que soit l'objet
                r"\b(remets?|remettre|remise) a zero\b", r"\breinitialis\w*",
                # verbe de modification a l'imperatif EN DEBUT de phrase (pas au milieu :
                # « taux de change le plus recent » doit rester traitable)
                r"^(vide|videz|renomme|renommez|remplace|remplacez|change|changez|modifie|"
                r"modifiez|supprime|supprimez|efface|effacez|ajoute|ajoutez|insere|inserez|"
                r"corrige|corrigez|ecrase|ecrasez|mets a jour|mettez a jour)\b"],
     "message": "Je ne peux pas faire cela : l'outil lit la base en lecture seule, il ne la "
                "modifie jamais."},
    {"id": "MULTI_SNAPSHOT",
     "motifs": [r"snapshot (precedent|anterieur|dernier|d'avant)", r"\bdepuis (le|la) (dernier|derniere|precedent|precedente|mois|trimestre|annee)",
                r"\b(a|ont) (augmente|diminue|baisse|progresse)\b",
                r"\bevolu\w*",                      # evolution, evolue, evoluer...
                r"\bvariation\b",
                r"\b(jour|semaine|mois|trimestre|semestre|annee|snapshot) d'avant\b",
                r"\bdepuis (la|le|l') ?(semaine|mois|trimestre|semestre|annee) (passee?|derniere?|precedente?)\b",
                r"\bhistorique\b", r"par rapport (au|a la) (mois|trimestre|annee|snapshot)",
                r"\bcompar\w*\b.*\bsnapshots?\b",
                r"\b(mois|trimestre|semestre|annee) (dernier|derniere|precedent|precedente)\b"],
     "message": "Je ne peux pas répondre : la comparaison entre deux snapshots est hors du "
                "périmètre de l'outil (un écran dédié de l'application y répond). La base "
                "contient un seul snapshot, P20260709001."},
]

LIMYX_HORS_LIVRAISON = [
    {"id": "NOTATION",
     "motifs": [r"\bnotations?\b", r"\bratings?\b", r"\bnote (interne|de credit|externe)",
                r"\bgrades?\b", r"\bagences? de notation", r"\bscor(e|es|ing)\b"],
     "raison": "aucune notation n'est renseignée dans ce snapshot (LM_REF_COUNTERPARTY."
               "INTERNAL_RATING_GRADE_CD et LM_EXPO_RESULT.RATING_CODE sont vides ; le "
               "référentiel LM_REF_COUNTERPARTY_RATING n'est pas livré)",
     "debloquer": "charger les notations dans le snapshot, puis relancer le calcul d'exposition"},
    {"id": "MATURITE",
     "motifs": [r"\bmaturites?\b", r"\bmaturity", r"\becheances?\b", r"arrive(nt)? a (terme|echeance)",
                r"\bexpir", r"\bremboursements? (prevus?|restants?|a venir)",
                r"\btranches? de (duree|maturite)", r"\btime band", r"\bduree residuelle"],
     "raison": "les tranches de maturité ne sont pas configurées (LM_EXPO_RESULT.TIME_BAND_CODE "
               "est vide) et les dates d'échéance sont portées par les instruments (LM_INS_*), "
               "qui ne font pas partie de cette livraison",
     "debloquer": "ajouter les instruments à la livraison, ou configurer un jeu de tranches "
                  "puis relancer le calcul"},
    {"id": "BUSINESS_UNIT",
     "motifs": [r"business units?", r"entites? operationnelles?", r"\bbu\b", r"lignes? de metier",
                r"\bdesks?\b"],
     "raison": "le référentiel des entités opérationnelles (LM_REF_BUSINESS_UNIT) n'est pas "
               "configuré : BUSINESS_UNIT_CODE ne contient que des codes de portefeuille "
               "(BANKBOOK, TRADING)",
     "debloquer": "charger l'organigramme et la correspondance des portefeuilles, puis "
                  "relancer le calcul"},
    {"id": "PERTE_ATTENDUE",
     "motifs": [r"pertes? attendues?", r"expected loss", r"\bpd\b", r"probabilites? de defaut",
                r"\blgd\b", r"pertes? en cas de defaut"],
     "raison": "la perte attendue (PD × LGD × EAD) n'est pas calculée : aucune probabilité de "
               "défaut n'est renseignée (CONTINUOUS_PD_RT est vide) et aucune table livrée ne "
               "porte de LGD",
     "debloquer": "charger PD et LGD, et définir la formule avec l'équipe des risques"},
    {"id": "RWA",
     "motifs": [r"\brwa\b", r"actifs? ponderes?", r"\bponderations?\b", r"fonds propres",
                r"exigences? (en|de) (capital|fonds)", r"risk weight", r"capital reglementaire",
                r"\bcet ?1\b", r"\btier ?1\b", r"ratios? de solvabilite"],
     "raison": "Limyx mesure des expositions et leur consommation de limites ; il ne calcule ni "
               "pondération (RWA) ni exigence de fonds propres",
     "debloquer": "aucune dans Limyx : c'est le rôle d'un moteur réglementaire distinct"},
    {"id": "STRESS",
     "motifs": [r"\bstress", r"\bscenarios?\b", r"\bchocs?\b", r"\bsimul",
                r"\bimpact d'une (baisse|hausse)", r"\bsi (la|le|les) .{0,40}(baisse|baissait|hausse|augmentait)"],
     "raison": "c'est un scénario de stress : il faut choquer les données puis relancer toute "
               "la chaîne de calcul (exposition, allocation, limites) dans l'application ; "
               "l'outil est en lecture seule et aucune table livrée ne porte de résultat de stress",
     "debloquer": "définir le scénario dans l'écran Stress testing et le lancer"},
    {"id": "VALEUR_MARCHE",
     "motifs": [r"valeurs? de marche", r"market value", r"\bdecotes?\b", r"\bhaircuts?\b",
                r"valeurs? (des|de la) (suretes?|collateral|garanties?) (recues?|initiales?)"],
     "raison": "la valeur de marché des sûretés et leur décote sont portées par LM_INS_COLLATERAL, "
               "qui n'est pas livrée ; LM_EXPO_CRM_ALLOCATION ne donne que le montant qui couvre "
               "effectivement une exposition",
     "debloquer": "ajouter LM_INS_COLLATERAL à la livraison"},
    {"id": "ENCOURS_DEVISE",
     # « encours » seul (« encours net de X ») = l'exposition, livree en euros : seul l'encours
     # EN DEVISE D'ORIGINE, nominal ou contractuel est porte par les instruments, non livres.
     # (avant : tout « encours » etait refuse, regle tiree d'UNE question d'Ahmed, N09)
     "motifs": [r"\b(encours|montant|solde)\b.{0,40}\b(dans|en) (sa|leur|la) devise d'origine",
                r"\bencours (nominal|contractuel|restant du|initial)",
                r"\boutstanding", r"\bnominal\b"],
     "raison": "l'encours en devise d'origine est porté par les tables d'instruments (LM_INS_*), "
               "non livrées ; dans LM_EXPO_RESULT tous les montants sont déjà convertis en euros",
     "debloquer": "ajouter les instruments (par exemple LM_INS_LOAN) à la livraison"},
    {"id": "CARACTERISTIQUES_INSTRUMENT",
     "motifs": [r"taux d'interet", r"\bcoupons?\b", r"date d'octroi", r"duree (du|des) (pret|credit)",
                r"date (de debut|de fin) (du|des) (pret|credit)"],
     "raison": "les caractéristiques des instruments (taux, durée, dates) sont dans les tables "
               "LM_INS_*, qui ne font pas partie de cette livraison : seules les expositions "
               "calculées sont livrées",
     "debloquer": "ajouter les instruments à la livraison"},
    {"id": "LIMITES",
     # (pas « depasse(nt) » seul : « contreparties qui depassent 100 M EUR » est traitable)
     "motifs": [r"\blimites?\b", r"\bdepassements?\b", r"\bconsommations?\b",
                r"\bplafonds?\b", r"\bbreach", r"\bappetence"],
     "raison": "les limites, leur consommation et leurs dépassements (tables LM_LMT_*) ne font "
               "pas partie de cette livraison ; aucune table livrée ne porte de plafond",
     "debloquer": "ajouter les limites et leur consommation à la livraison (périmètre « résultats »)"},
]

# Termes du domaine : une question qui n'en contient aucun est hors domaine (refus).
LIMYX_DOMAINE = [
    r"\bexpos", r"\bead\b", r"\brisques?\b", r"\bcontreparties?\b", r"\bcounterpart",
    r"\bgarant", r"\bsuretes?\b", r"\bcollateral", r"\bcouver", r"\bcouvert", r"\bcredits?\b",
    r"\bprets?\b", r"\bfacilit", r"\bderives?\b", r"\btitres?\b", r"\bcomptes?\b",
    r"\binstruments?\b", r"\bportefeuilles?\b", r"\bpays\b", r"\bregions?\b", r"\bcontinents?\b",
    r"\bsecteurs?\b", r"\bnace\b", r"\bdevises?\b", r"\bdollars?\b", r"\beuros?\b", r"\bchange\b",
    r"\btaux\b", r"\bgroupes?\b", r"\bfiliales?\b", r"\bmeres?\b", r"\bentites?\b", r"\bbilan\b",
    r"\bmontants?\b", r"\bdebiteurs?\b", r"\bsnapshot", r"\bclients?\b", r"\bbanques?\b",
    r"\bprotections?\b", r"\bagroalimentaire", r"\bmanufactur", r"\bindustri", r"\btk_",
    r"\bfrance\b", r"\bresiden", r"\bnettes?\b", r"\bbrutes?\b", r"\bdefaut", r"\btype",
    r"\bliens?\b", r"\bcontrol", r"\bdetention", r"\bactionna", r"\bhypothe", r"\bgage",
    r"\boperations?\b", r"\byens?\b", r"\blivres? sterling", r"\bfrancs? suisses?",
    r"\bfacteurs? de conversion\b", r"\bccf\b",
]
# verif_catalogue (point 11) verifie que chaque libelle du catalogue passe ce controle : ce que
# le catalogue sait calculer n'est jamais « hors domaine ».

RULESETS = {
    "limyx": {"refus": LIMYX_REFUS, "hors_livraison": LIMYX_HORS_LIVRAISON,
              "domaine": LIMYX_DOMAINE},
}


def rules_for(db_path) -> Optional[dict]:
    return RULESETS.get(Path(db_path).stem.lower()) if db_path else None


def _match(motifs: List[str], q: str) -> Optional[str]:
    for m in motifs:
        hit = re.search(m, q)
        if hit:
            return hit.group(0)
    return None


def check(question: str, db_path, domaine: bool = True) -> Optional[Dict]:
    """None si la question peut aller au text-to-SQL, sinon un verdict :
    {status: 'refus' | 'hors_livraison', regle, mot, answer}.

    domaine=False : saute le test « hors domaine ». text2sql.solve() l'utilise pour faire
    passer la garde par le sens AVANT ce test : « immeubles mis en gage » ne contient aucun
    mot du domaine, mais semantic_guard sait dire POURQUOI elle n'est pas traitable
    (valeur de marche non livree) au lieu d'un simple « hors sujet »."""
    rules = rules_for(db_path)
    if not rules:
        return None
    q = norm(question)
    for r in rules["refus"]:
        mot = _match(r["motifs"], q)
        if mot:
            return {"status": "refus", "regle": r["id"], "mot": mot, "answer": r["message"]}
    for r in rules["hors_livraison"]:
        mot = _match(r["motifs"], q)
        if mot:
            return hors_livraison_verdict(r, f"{r['id']}", mot)
    return check_domaine(question, db_path) if domaine else None


def check_domaine(question: str, db_path) -> Optional[Dict]:
    """Refus si la question ne contient AUCUN terme du domaine (« Quel temps fera-t-il ? »)."""
    rules = rules_for(db_path)
    if not rules or _match(rules["domaine"], norm(question)):
        return None
    return {"status": "refus", "regle": "HORS_DOMAINE", "mot": "",
            "answer": "Je ne peux pas répondre : la question ne porte sur aucune notion de "
                      "la base (exposition, contreparties, sûretés, garanties, pays, "
                      "secteurs, devises...)."}


def refus_verdict(db_path, rule_id: str, mot: str) -> Dict:
    """Verdict « refus » pour une regle de refus (ou HORS_DOMAINE), message de cette regle."""
    rules = rules_for(db_path) or {"refus": []}
    r = next((r for r in rules["refus"] if r["id"] == rule_id), None)
    message = r["message"] if r else (
        "Je ne peux pas répondre : la question ne porte sur aucune notion de la base "
        "(exposition, contreparties, sûretés, garanties, pays, secteurs, devises...).")
    return {"status": "refus", "regle": rule_id, "mot": mot, "answer": message}


def rule_by_id(db_path, rule_id: str) -> Optional[Dict]:
    """La regle hors livraison d'identifiant donne (partagee avec semantic_guard.py)."""
    rules = rules_for(db_path)
    return next((r for r in rules["hors_livraison"] if r["id"] == rule_id), None) if rules else None


def hors_livraison_verdict(rule: Optional[Dict], regle: str, mot: str) -> Dict:
    """Verdict « hors livraison » : la raison et ce qui rendrait la question traitable."""
    raison = rule["raison"] if rule else "cette notion n'est pas dans les données livrées"
    debloquer = rule["debloquer"] if rule else "compléter la livraison"
    return {"status": "hors_livraison", "regle": regle, "mot": mot,
            "answer": f"Je ne peux pas répondre à cette question avec les données livrées : "
                      f"{raison}. Ce qui la rendrait traitable : {debloquer}."}


def prompt_section(db_path) -> str:
    """Section du prompt : notions absentes de la livraison (filet de securite si la garde
    n'a pas reconnu la formulation)."""
    rules = rules_for(db_path)
    if not rules:
        return ""
    lignes = "\n".join(f"- {r['id'].replace('_', ' ').lower()} : {r['raison']}"
                       for r in rules["hors_livraison"])
    return ("【Hors livraison】 Ces notions NE sont PAS dans la base. Si la question en a "
            "besoin, réponds SELECT 'HORS_BASE' AS erreur; et ne les remplace JAMAIS par une "
            "colonne qui ressemble (COMPUTED_DT n'est pas une échéance, ALLOCATED_AMT n'est pas "
            "une valeur de marché, BUSINESS_UNIT_CODE n'est pas une entité) :\n" + lignes + "\n\n")


def explain_hors_base(question: str, db_path) -> str:
    """Message quand le MODELE a repondu HORS_BASE : raison connue si un motif correspond."""
    rules = rules_for(db_path)
    if rules:
        q = norm(question)
        for r in rules["hors_livraison"]:
            if _match(r["motifs"], q):
                return (f"Je ne peux pas répondre avec les données livrées : {r['raison']}. "
                        f"Ce qui la rendrait traitable : {r['debloquer']}.")
    return ("Je ne peux pas répondre : les tables livrées ne contiennent pas l'information "
            "demandée, et je ne la remplace pas par une colonne qui lui ressemble.")


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
    import config  # noqa: E402  (chemin de la base par defaut)
    v = check(" ".join(sys.argv[1:]), config.RISKOVER_DB_PATH)
    print(v or "OK : la question passe au text-to-SQL")
