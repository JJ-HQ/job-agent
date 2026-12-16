"""La Bonne Boîte v2 (France Travail) : entreprises qui recrutent sans publier d'annonce (candidature spontanée).

- Même client OAuth2 que les offres (FRANCE_TRAVAIL_CLIENT_ID / SECRET), scope « api_labonneboitev2 search office »
  (repli sur « api_labonneboitev2 » si le premier est refusé).
- Route : GET https://api.francetravail.io/partenaire/labonneboite/v2/recherche ; critère métier (code ROME) obligatoire.
- Licence : chaque appel doit correspondre à une demande d'un utilisateur. Cette source n'est donc PAS dans le registre
  des sources du cron : elle n'est appelée que par un clic dans la page web, jamais en tâche planifiée.
- Le « hiring_potential » va de 0 à 100 (probabilité d'embauche estimée à 6 mois).
"""
import re
import time

import requests

from ..errors import SourceError
from ..models import Offer

NAME = "labonneboite"
ENV = ("FRANCE_TRAVAIL_CLIENT_ID", "FRANCE_TRAVAIL_CLIENT_SECRET")
TOKEN_URL = "https://entreprise.francetravail.fr/connexion/oauth2/access_token?realm=%2Fpartenaire"
SEARCH_URL = "https://api.francetravail.io/partenaire/labonneboite/v2/recherche"
SCOPES = ("api_labonneboitev2 search office", "api_labonneboitev2")
ROME_RE = re.compile(r"^[A-N]\d{4}$")
COMMUNE_RE = re.compile(r"^(\d{5}|2[AB]\d{3})$")
ANNUAIRE = "https://annuaire-entreprises.data.gouv.fr/etablissement/"

_token_cache = {}  # (client_id, scope) -> (jeton, expiration monotonic)


def _get_token(env, post, scope, force=False):
    client_id = env["FRANCE_TRAVAIL_CLIENT_ID"]
    cached = _token_cache.get((client_id, scope))
    if cached and not force and cached[1] > time.monotonic():
        return cached[0]
    try:
        resp = post(TOKEN_URL, data={"grant_type": "client_credentials", "client_id": client_id,
                                     "client_secret": env["FRANCE_TRAVAIL_CLIENT_SECRET"], "scope": scope}, timeout=30)
    except requests.RequestException as exc:
        raise SourceError(f"La Bonne Boîte (jeton) injoignable : {type(exc).__name__}") from None
    if resp.status_code != 200:
        raise SourceError(f"La Bonne Boîte (jeton) : HTTP {resp.status_code}")
    try:
        data = resp.json()
        token, ttl = data["access_token"], int(data.get("expires_in", 1200))
    except (ValueError, KeyError, TypeError):
        raise SourceError("La Bonne Boîte (jeton) : réponse inattendue") from None
    _token_cache[(client_id, scope)] = (token, time.monotonic() + max(60, ttl - 60))
    return token


def _nombre(valeur):
    try:
        return round(float(valeur), 1)
    except (TypeError, ValueError):
        return None


def _effectif(item):
    mini, maxi = str(item.get("headcount_min") or "").strip(), str(item.get("headcount_max") or "").strip()
    if mini and maxi:
        return mini if mini == maxi else f"{mini} à {maxi} salariés"
    return (mini or maxi) + " salariés" if (mini or maxi) else "effectif non précisé"


def parse(data):
    """Transforme la réponse en liste de dicts simples, triée par potentiel décroissant."""
    if not isinstance(data, dict) or not isinstance(data.get("items"), list):
        raise SourceError("réponse La Bonne Boîte inattendue (pas de liste « items »)")
    entreprises = []
    for item in data["items"]:
        if not isinstance(item, dict):
            continue
        siret = str(item.get("siret") or "").strip()
        nom = str(item.get("company_name") or item.get("office_name") or "").strip()
        if not re.fullmatch(r"\d{14}", siret) or not nom:
            continue
        entreprises.append({
            "siret": siret, "nom": nom[:120],
            "ville": str(item.get("city") or "").strip()[:80], "code_postal": str(item.get("postcode") or "")[:10],
            "effectif": _effectif(item), "naf": str(item.get("naf") or "")[:10],
            "secteur": str(item.get("naf_label") or "").strip()[:120],
            "potentiel": _nombre(item.get("hiring_potential")), "fort": bool(item.get("is_high_potential")),
            "url": ANNUAIRE + siret,
        })
    entreprises.sort(key=lambda x: x["potentiel"] if x["potentiel"] is not None else -1, reverse=True)
    return entreprises


def valider(rome, commune, distance):
    if not ROME_RE.match(rome or ""):
        raise SourceError("code ROME invalide (attendu : une lettre puis 4 chiffres, ex. I1401)")
    if not COMMUNE_RE.match(commune or ""):
        raise SourceError("code INSEE de commune invalide (5 chiffres)")
    if not isinstance(distance, int) or not 1 <= distance <= 100:
        raise SourceError("distance invalide (1 à 100 km)")


def chercher(rome, commune, distance, env, taille=25, post=requests.post, get=requests.get):
    """Une recherche (un seul appel à l'API). Lève SourceError avec un message exploitable, sans jamais citer de secret."""
    valider(rome, commune, distance)
    params = {"rome": rome, "citycode": commune, "distance": distance, "page": 1,
              "page_size": max(1, min(int(taille), 50)), "sort_by": "hiring_potential"}
    refus_scope = None
    for scope in SCOPES:
        for essai in (1, 2):
            try:
                token = _get_token(env, post, scope, force=essai == 2)
            except SourceError as exc:
                refus_scope = str(exc)
                break  # jeton refusé pour ce scope : on tente le scope suivant
            try:
                resp = get(SEARCH_URL, params=params, headers={"Authorization": f"Bearer {token}"}, timeout=30)
            except requests.RequestException as exc:
                raise SourceError(f"La Bonne Boîte injoignable : {type(exc).__name__}") from None
            if resp.status_code == 401 and essai == 1:
                continue
            if resp.status_code == 403:
                refus_scope = "La Bonne Boîte : HTTP 403 (accès à l'API non accordé à cette application)"
                break
            return _resultat(resp)
    raise SourceError(refus_scope or "La Bonne Boîte : accès refusé")


def _resultat(resp):
    if resp.status_code == 429:
        raise SourceError("La Bonne Boîte : trop d'appels (limite 2 par seconde), réessayer dans un instant")
    if resp.status_code == 422:
        raise SourceError("La Bonne Boîte : paramètres refusés (HTTP 422) : vérifier le code ROME et la commune")
    if resp.status_code not in (200, 206):
        raise SourceError(f"La Bonne Boîte : HTTP {resp.status_code}")
    try:
        data = resp.json()
    except ValueError:
        raise SourceError("La Bonne Boîte : réponse non JSON") from None
    return parse(data)


def offre_spontanee(entreprise, rome, metier):
    """Une entreprise devient une « offre » interne (source labonneboite) pour réutiliser fiche, statuts et brouillons."""
    metier = (metier or rome).strip()[:80]
    description = (f"Candidature spontanée : aucune annonce n'est publiée.\nEntreprise : {entreprise['nom']}\n"
                   f"Secteur : {entreprise['secteur'] or 'non précisé'}\nTaille : {entreprise['effectif']}\n"
                   f"Lieu : {entreprise['ville']}\nMétier visé : {metier} (code ROME {rome})")
    return Offer(source=NAME, source_id=f"{entreprise['siret']}:{rome}", url=entreprise["url"],
                 title=f"Candidature spontanée — {metier}", company=entreprise["nom"],
                 location=entreprise["ville"] or None, description=description)
