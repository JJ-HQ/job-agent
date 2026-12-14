"""France Travail : API officielle « Offres d'emploi » (https://francetravail.io), gratuite.

- Authentification OAuth2 (client_credentials, scopes api_offresdemploiv2 + o2dsoffre : la recherche exige les deux), jeton gardé en mémoire.
- La recherche géographique se fait par code INSEE de commune + distance : le lieu des réglages
  est donc converti avec `recherche.communes_insee` (ex. {"Lens": "62498"}).
- Les annonces contiennent le texte complet (contrairement à Adzuna).
"""
import time
from datetime import datetime, timedelta, timezone

import requests

from ..errors import SourceError
from ..models import Offer, detect_contract, detect_remote
from ..util import strip_html

NAME = "france_travail"
ENV = ("FRANCE_TRAVAIL_CLIENT_ID", "FRANCE_TRAVAIL_CLIENT_SECRET")
USES_COMMUNES = True
TOKEN_URL = "https://entreprise.francetravail.fr/connexion/oauth2/access_token?realm=%2Fpartenaire"
SEARCH_URL = "https://api.francetravail.io/partenaire/offresdemploi/v2/offres/search"
DETAIL_URL = "https://candidat.francetravail.fr/offres/recherche/detail/"
SCOPE = "api_offresdemploiv2 o2dsoffre"
CONTRACT_MAP = {"CDI": "CDI", "CDD": "CDD", "MIS": "intérim"}

_token_cache = {}  # client_id -> (jeton, expiration monotonic)


def _get_token(env, post, force=False):
    client_id = env["FRANCE_TRAVAIL_CLIENT_ID"]
    cached = _token_cache.get(client_id)
    if cached and not force and cached[1] > time.monotonic():
        return cached[0]
    try:
        resp = post(
            TOKEN_URL,
            data={"grant_type": "client_credentials", "client_id": client_id,
                  "client_secret": env["FRANCE_TRAVAIL_CLIENT_SECRET"], "scope": SCOPE},
            timeout=30,
        )
    except requests.RequestException as exc:
        raise SourceError(f"France Travail (jeton) injoignable : {type(exc).__name__}") from None
    if resp.status_code != 200:
        raise SourceError(f"France Travail (jeton) : HTTP {resp.status_code}")
    try:
        data = resp.json()
        token, ttl = data["access_token"], int(data.get("expires_in", 1200))
    except (ValueError, KeyError, TypeError):
        raise SourceError("France Travail (jeton) : réponse inattendue") from None
    _token_cache[client_id] = (token, time.monotonic() + max(60, ttl - 60))
    return token


def parse(data):
    if not isinstance(data, dict) or not isinstance(data.get("resultats"), list):
        raise SourceError("réponse France Travail inattendue (pas de liste « resultats »)")
    offers = []
    for item in data["resultats"]:
        offer_id, title = item.get("id"), strip_html(item.get("intitule"))
        if not offer_id or not title:
            continue
        origin = item.get("origineOffre") or {}
        description = strip_html(item.get("description"))
        code = item.get("typeContrat")
        contract = "alternance" if item.get("alternance") else (
            CONTRACT_MAP.get(code) or detect_contract(item.get("typeContratLibelle"), title, description))
        offers.append(
            Offer(
                source=NAME,
                source_id=str(offer_id),
                url=origin.get("urlOrigine") or (DETAIL_URL + str(offer_id)),
                title=title,
                company=(item.get("entreprise") or {}).get("nom") or "Entreprise inconnue",
                location=(item.get("lieuTravail") or {}).get("libelle"),
                remote=detect_remote(title, description),
                contract=contract,
                salary_text=(item.get("salaire") or {}).get("libelle") or None,
                published_at=item.get("dateCreation"),
                description=description,
            )
        )
    return offers


def search(query, location, radius_km, max_days, env, communes=None,
           post=requests.post, get=requests.get, now=None):
    insee = (communes or {}).get(location) or (location if str(location).isdigit() and len(str(location)) == 5 else None)
    if not insee:
        raise SourceError(f"code INSEE inconnu pour « {location} » : l'ajouter à recherche.communes_insee")
    now = now or datetime.now(timezone.utc)
    fmt = "%Y-%m-%dT%H:%M:%SZ"
    params = {
        "motsCles": query,
        "commune": insee,
        "distance": radius_km,
        "minCreationDate": (now - timedelta(days=max_days)).strftime(fmt),
        "maxCreationDate": now.strftime(fmt),
        "sort": 1,            # plus récentes d'abord
        "range": "0-99",
    }
    for attempt in (1, 2):
        token = _get_token(env, post, force=attempt == 2)
        try:
            resp = get(SEARCH_URL, params=params, headers={"Authorization": f"Bearer {token}"}, timeout=30)
        except requests.RequestException as exc:
            raise SourceError(f"France Travail injoignable : {type(exc).__name__}") from None
        if resp.status_code == 401 and attempt == 1:
            continue  # jeton expiré ou révoqué : on en redemande un
        break
    if resp.status_code == 204:
        return []
    if resp.status_code not in (200, 206):
        raise SourceError(f"France Travail : HTTP {resp.status_code}")
    try:
        data = resp.json()
    except ValueError:
        raise SourceError("France Travail : réponse non JSON") from None
    return parse(data)
