"""Brouillons de candidature (phase 2b) : lettre, mail d'accompagnement, points du CV, questions d'entretien.

Le modèle local (Ollama) rédige ; le CODE décide et contrôle : il choisit les offres, vérifie la forme et rejette ou signale
ce qui ressemble à une invention (chiffre, adresse ou numéro absents du CV et de l'offre, formule à compléter). Rien n'est
envoyé : le brouillon est enregistré, versionné, relu et validé par le propriétaire.
"""
import re

from .errors import ScoreError
from .scoring import CV_MAX, DESC_MAX, ollama_chat
from .util import iso, norm, utcnow

REDACTION_VERSION = "1"
PLACEHOLDER = re.compile(r"\[[^\]\n]{1,40}\]|\{\{|XXX|<[^>\n]+>")
EMAIL = re.compile(r"[\w.+-]+@[\w-]+\.[\w.-]+")
TELEPHONE = re.compile(r"(?:\+33|\b0)[1-9](?:[ .-]?\d{2}){4}")
CHIFFRES = re.compile(r"\d+")
MOTS = re.compile(r"\w+", re.U)


def _json(texte):
    import json
    candidat = (texte or "").strip()
    try:
        data = json.loads(candidat)
    except ValueError:
        m = re.search(r"\{.*\}", candidat, re.S)
        if not m:
            raise ScoreError("réponse du modèle sans JSON") from None
        try:
            data = json.loads(m.group(0))
        except ValueError:
            raise ScoreError("JSON du modèle invalide") from None
    if not isinstance(data, dict):
        raise ScoreError("JSON du modèle inattendu")
    return data


def _texte(valeur):
    return valeur.strip() if isinstance(valeur, str) else ""


def _liste(valeur, maxi=8):
    """Liste de textes courts (le modèle renvoie parfois des objets : on garde leurs valeurs textuelles)."""
    sortie = []
    for v in valeur if isinstance(valeur, list) else []:
        if isinstance(v, dict):
            v = " — ".join(str(x).strip() for x in v.values() if isinstance(x, (str, int, float)) and str(x).strip())
        v = str(v).strip(" -•\t\n")
        if v:
            sortie.append(v)
    return sortie[:maxi]


def spontanee(offre):
    return offre.get("source") == "labonneboite"


def _contexte(cv, offre):
    entete = "ENTREPRISE (candidature spontanée, aucune annonce publiée)" if spontanee(offre) else "OFFRE"
    return f"""=== CV (seule source de faits sur le candidat) ===
{cv[:CV_MAX]}

=== {entete} ===
Intitulé : {offre['title']}
Entreprise : {offre['company']}
Lieu : {offre['location'] or 'non précisé'}
Contrat : {offre['contract']}
Description : {(offre['description'] or 'aucune')[:DESC_MAX]}
"""


REGLES = """Règles impératives :
- Écris en français, avec vouvoiement, ton professionnel et sobre, sans formule creuse ni exagération.
- N'utilise QUE des faits présents dans le CV. N'invente ni diplôme, ni employeur, ni durée, ni chiffre, ni logiciel.
- N'écris aucune date, aucune adresse e-mail, aucun numéro de téléphone, aucune adresse postale.
- Aucune formule à compléter entre crochets ou accolades. Si le nom du candidat figure en tête du CV, signe avec ; sinon n'ajoute pas de signature.
- Réponds UNIQUEMENT par un objet JSON, sans texte autour."""


SPONTANEE = """Il s'agit d'une candidature SPONTANÉE : aucune annonce n'existe. Ne prétends pas répondre à une offre ou à une
annonce, ne cite aucun poste ouvert, aucun besoin précis ni aucune information sur l'entreprise autre que celles fournies.
Propose de se rendre disponible pour un échange. Ne mentionne ni « potentiel d'embauche » ni score."""


def prompt_lettre(cv, offre):
    if spontanee(offre):
        return f"""Tu rédiges une lettre de candidature spontanée courte.
{REGLES}
{SPONTANEE}
Format : {{"lettre": "<texte de 150 à 250 mots, en paragraphes séparés par des retours à la ligne>"}}
La lettre mentionne le nom de l'entreprise et le métier visé, relie 2 ou 3 éléments précis du CV à ce métier,
et se termine par une formule de politesse.

{_contexte(cv, offre)}"""
    return f"""Tu rédiges une lettre de motivation courte pour répondre à une offre d'emploi.
{REGLES}
Format : {{"lettre": "<texte de 150 à 250 mots, en paragraphes séparés par des retours à la ligne>"}}
La lettre mentionne le nom de l'entreprise et le poste, relie 2 ou 3 éléments précis du CV aux besoins de l'offre,
et se termine par une formule de politesse.

{_contexte(cv, offre)}"""


def prompt_mail(cv, offre):
    return f"""Tu rédiges le courriel d'accompagnement d'une candidature (la lettre et le CV sont en pièces jointes).
{REGLES}
{SPONTANEE if spontanee(offre) else ""}
Format : {{"mail": "<4 à 6 lignes : salutation, une phrase sur l'offre, mention des pièces jointes, formule de politesse>"}}

{_contexte(cv, offre)}"""


def prompt_points(cv, offre):
    return f"""Tu aides un candidat à préparer sa candidature.
{REGLES}
Format : {{"points_cv": ["<3 à 6 éléments du CV à mettre en avant pour CETTE offre, chacun avec la raison en une phrase>"]}}

{_contexte(cv, offre)}"""


def prompt_questions(cv, offre):
    return f"""Tu prépares un candidat à un entretien pour cette offre.
{REGLES}
Format : {{"questions": ["<5 questions probables d'entretien, chacune suivie d'une piste de réponse tirée du CV>"]}}

{_contexte(cv, offre)}"""


def controler(partie, valeur, offre, cv):
    """Retourne la liste des problèmes détectés (vide = acceptable). Pure fonction, testée sans modèle."""
    problemes = []
    reference = cv + " " + " ".join(str(offre.get(k) or "") for k in ("title", "company", "location", "description", "salary_text"))
    textes = valeur if isinstance(valeur, list) else [valeur]
    brut = "\n".join(textes)
    if PLACEHOLDER.search(brut):
        problemes.append("formule à compléter ou balise détectée")
    for adresse in EMAIL.findall(brut):
        if adresse not in reference:
            problemes.append("adresse e-mail absente du CV et de l'offre")
    for tel in TELEPHONE.findall(brut):
        if re.sub(r"\D", "", tel) not in re.sub(r"\D", "", reference):
            problemes.append("numéro de téléphone absent du CV et de l'offre")
    connus = set(CHIFFRES.findall(reference))
    inconnus = sorted({c for c in CHIFFRES.findall(brut) if c not in connus})
    if inconnus:
        problemes.append("chiffre(s) absent(s) du CV et de l'offre : " + ", ".join(inconnus[:5]))
    n = len(MOTS.findall(brut))
    if partie == "lettre":
        if not 110 <= n <= 330:
            problemes.append(f"longueur de {n} mots (attendu 150 à 250)")
        societe = norm(offre.get("company"))
        if societe and "inconnue" not in societe and societe not in norm(brut):
            problemes.append("le nom de l'entreprise n'apparaît pas")
    elif partie == "mail":
        if not 20 <= n <= 150:
            problemes.append(f"longueur de {n} mots (attendu 4 à 6 lignes)")
    elif partie == "points_cv":
        if not 3 <= len(textes) <= 8:
            problemes.append(f"{len(textes)} élément(s) (attendu 3 à 6)")
    elif partie == "questions":
        if not 3 <= len(textes) <= 8:
            problemes.append(f"{len(textes)} question(s) (attendu 5)")
    return problemes


def _generer(partie, prompt, extraire, offre, cv, chat, cfg):
    """Un essai, puis un second où l'on indique au modèle ce qui n'allait pas. Retourne (valeur, avertissements)."""
    consigne, derniere = prompt, ([], [])
    for _ in range(2):
        brut = chat(cfg["ollama_url"], cfg["modele"], consigne)
        try:
            valeur = extraire(_json(brut))
        except ScoreError as exc:
            consigne = prompt + f"\n\nTa réponse précédente était inutilisable ({exc}). Respecte exactement le format JSON demandé."
            derniere = (None, [str(exc)])
            continue
        problemes = controler(partie, valeur, offre, cv)
        if not problemes:
            return valeur, []
        derniere = (valeur, problemes)
        consigne = prompt + "\n\nTa réponse précédente avait ces défauts, corrige-les : " + " ; ".join(problemes)
    valeur, problemes = derniere
    return valeur, [f"{partie} : {p}" for p in problemes]


def rediger(offre, cv, scoring_cfg, chat=ollama_chat):
    """Produit un brouillon complet (4 appels au modèle, un par partie). Retourne un dict pour Store.add_brouillon."""
    if not scoring_cfg.get("modele"):
        raise ScoreError("scoring.modele non renseigné dans config.yml")
    parties, avertissements = {}, []
    for nom, prompt, extraire in (
            ("lettre", prompt_lettre(cv, offre), lambda d: _texte(d.get("lettre"))),
            ("mail", prompt_mail(cv, offre), lambda d: _texte(d.get("mail"))),
            ("points_cv", prompt_points(cv, offre), lambda d: _liste(d.get("points_cv"))),
            ("questions", prompt_questions(cv, offre), lambda d: _liste(d.get("questions")))):
        valeur, av = _generer(nom, prompt, extraire, offre, cv, chat, scoring_cfg)
        parties[nom] = valeur
        avertissements += av
    objet = offre["title"] if spontanee(offre) else f"Candidature : {offre['title']}"
    return {"objet": objet,
            "lettre": parties["lettre"] or "", "mail": parties["mail"] or "",
            "points_cv": "\n".join(parties["points_cv"] or []), "questions": "\n".join(parties["questions"] or []),
            "avertissements": "\n".join(avertissements),
            "modele": scoring_cfg["modele"], "prompt_version": REDACTION_VERSION}


def preparer(store, offre_id, cv, scoring_cfg, chat=ollama_chat):
    """Rédige et enregistre un brouillon pour une offre. Retourne l'identifiant de version, ou lève ScoreError."""
    offre = store.get(offre_id)
    if not offre:
        raise ScoreError("offre introuvable")
    if not cv.strip():
        raise ScoreError("CV vide : data/cv.txt est absent ou vide")
    brouillon = rediger(offre, cv, scoring_cfg, chat)
    if not (brouillon["lettre"] or brouillon["mail"]):
        raise ScoreError("le modèle n'a produit ni lettre ni mail")
    return store.add_brouillon(offre_id, brouillon, edite=False)


def preparer_auto(store, cv, cfg, chat=ollama_chat, now=None, log=print):
    """Prépare les meilleures offres sans brouillon, dans la limite du jour. Retourne le nombre de brouillons créés."""
    prep = cfg["preparation"]
    if not prep["automatique"] or not cfg["scoring"].get("modele"):
        return 0
    maintenant = now or utcnow()
    debut_jour = iso(maintenant.replace(hour=0, minute=0, second=0, microsecond=0))
    reste = prep["max_par_jour"] - store.brouillons_auto_depuis(debut_jour)
    crees, echecs = 0, 0
    for offre in store.a_preparer(prep["seuil"], max(reste, 0)):
        try:
            preparer(store, offre["id"], cv, cfg["scoring"], chat)
            crees += 1
        except ScoreError as exc:
            log(f"brouillon impossible pour #{offre['id']} : {exc}")
            echecs += 1
            if echecs >= 2:  # modèle probablement injoignable : on s'arrête
                break
    return crees
