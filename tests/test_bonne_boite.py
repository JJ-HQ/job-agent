import pytest

from jobagent.errors import SourceError
from jobagent.sources import bonne_boite as bb
from tests.helpers import FakeResponse, fixture

ENV = {"FRANCE_TRAVAIL_CLIENT_ID": "ID-LBB-123", "FRANCE_TRAVAIL_CLIENT_SECRET": "SECRET-LBB-456"}


@pytest.fixture(autouse=True)
def clean_cache():
    bb._token_cache.clear()


def token_ok(url, data, timeout):
    return FakeResponse({"access_token": "TOKEN-LBB", "expires_in": 1499})


def test_parse_trie_par_potentiel_et_ignore_les_lignes_inutilisables():
    res = bb.parse(fixture("bonne_boite.json"))
    assert [x["nom"] for x in res] == ["GRANDE SOCIETE INFO", "PETITE ENTREPRISE"]  # sans siret valide / sans nom : écartées
    g, p = res
    assert g["potentiel"] == 84.8 and g["fort"] is True and g["effectif"] == "50 à 99 salariés"
    assert g["url"].endswith("/12345678901234") and p["potentiel"] == 2.4 and p["effectif"] == "3 à 5 salariés"


def test_parse_reponse_inattendue():
    with pytest.raises(SourceError):
        bb.parse({"x": 1})


def test_chercher_envoie_les_bons_parametres_et_le_scope():
    vus = {}

    def post(url, data, timeout):
        vus["scope"] = data["scope"]
        return token_ok(url, data, timeout)

    def get(url, params, headers, timeout):
        vus.update(params, url=url, auth=headers["Authorization"])
        return FakeResponse(fixture("bonne_boite.json"))

    res = bb.chercher("I1401", "62498", 30, ENV, 25, post=post, get=get)
    assert len(res) == 2 and vus["scope"] == "api_labonneboitev2 search office"
    assert vus["url"].endswith("/labonneboite/v2/recherche") and vus["auth"] == "Bearer TOKEN-LBB"
    assert vus["rome"] == "I1401" and vus["citycode"] == "62498" and vus["distance"] == 30 and vus["page_size"] == 25


def test_chercher_repli_sur_le_second_scope():
    scopes = []

    def post(url, data, timeout):
        scopes.append(data["scope"])
        return FakeResponse(status=400) if len(scopes) == 1 else token_ok(url, data, timeout)

    res = bb.chercher("I1401", "62498", 30, ENV, post=post, get=lambda *a, **k: FakeResponse(fixture("bonne_boite.json")))
    assert scopes == ["api_labonneboitev2 search office", "api_labonneboitev2"] and len(res) == 2


@pytest.mark.parametrize("statut,mot", [(403, "403"), (422, "paramètres"), (429, "trop d'appels"), (500, "HTTP 500")])
def test_chercher_erreurs_lisibles(statut, mot):
    with pytest.raises(SourceError) as exc:
        bb.chercher("I1401", "62498", 30, ENV, post=token_ok, get=lambda *a, **k: FakeResponse({}, statut))
    assert mot in str(exc.value) and "SECRET-LBB-456" not in str(exc.value) and "TOKEN-LBB" not in str(exc.value)


@pytest.mark.parametrize("rome,commune,dist", [("i14", "62498", 30), ("I1401", "6249", 30), ("I1401", "62498", 0), ("I1401", "62498", 500)])
def test_validation_avant_tout_appel(rome, commune, dist):
    def interdit(*a, **k):
        raise AssertionError("aucun appel réseau attendu")
    with pytest.raises(SourceError):
        bb.chercher(rome, commune, dist, ENV, post=interdit, get=interdit)


def test_offre_spontanee():
    e = bb.parse(fixture("bonne_boite.json"))[0]
    o = bb.offre_spontanee(e, "I1401", "Maintenance informatique")
    assert o.source == "labonneboite" and o.source_id == "12345678901234:I1401" and o.company == "GRANDE SOCIETE INFO"
    assert o.title == "Candidature spontanée — Maintenance informatique" and "aucune annonce" in o.description
