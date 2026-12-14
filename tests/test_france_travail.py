import pytest

from jobagent.errors import SourceError
from jobagent.sources import call_search, france_travail as ft
from tests.helpers import FakeResponse, base_cfg, fixture

ENV = {"FRANCE_TRAVAIL_CLIENT_ID": "ID-FT-123", "FRANCE_TRAVAIL_CLIENT_SECRET": "SECRET-FT-456"}


@pytest.fixture(autouse=True)
def clean_cache():
    ft._token_cache.clear()


def token_ok(url, data, timeout):
    return FakeResponse({"access_token": "TOKEN-FT-789", "expires_in": 1499})


def test_parse():
    offers = ft.parse(fixture("france_travail.json"))
    assert [o.source_id for o in offers] == ["190ABCD", "190EFGH", "190MIS1"]  # l'offre sans titre est ignorée
    a, b, c = offers
    assert a.contract == "CDI" and a.remote == "oui" and a.company == "Exemple Services"
    assert "Active Directory" in a.description and a.salary_text.startswith("Mensuel")
    assert b.contract == "alternance" and b.company == "Entreprise inconnue"
    assert b.url.endswith("/190EFGH")  # pas d'urlOrigine : page de détail France Travail
    assert c.contract == "intérim"


def test_parse_bad_payload():
    with pytest.raises(SourceError):
        ft.parse({"x": 1})


def test_search_sends_insee_distance_and_dates():
    seen = {}

    def get(url, params, headers, timeout):
        seen.update(params)
        seen["auth"] = headers["Authorization"]
        return FakeResponse(fixture("france_travail.json"))

    offers = ft.search("technicien", "Lens", 50, 30, ENV, communes={"Lens": "62498"}, post=token_ok, get=get)
    assert len(offers) == 3
    assert seen["commune"] == "62498" and seen["distance"] == 50 and seen["motsCles"] == "technicien"
    assert seen["minCreationDate"] < seen["maxCreationDate"] and seen["auth"] == "Bearer TOKEN-FT-789"


def test_search_accepts_raw_insee_code():
    seen = {}
    ft.search("q", "62249", 50, 30, ENV, post=token_ok,
              get=lambda url, params, headers, timeout: seen.update(params) or FakeResponse(status=204))
    assert seen["commune"] == "62249"


def test_unknown_commune_is_explicit():
    with pytest.raises(SourceError) as exc:
        ft.search("q", "Nulle-Part", 50, 30, ENV, communes={"Lens": "62498"}, post=token_ok)
    assert "recherche.communes_insee" in str(exc.value)


def test_no_content_is_empty_list_and_206_is_accepted():
    assert ft.search("q", "Lens", 50, 30, ENV, communes={"Lens": "1"}, post=token_ok,
                     get=lambda *a, **k: FakeResponse(status=204)) == []
    partial = FakeResponse(fixture("france_travail.json"), status=206)
    assert len(ft.search("q", "Lens", 50, 30, ENV, communes={"Lens": "1"}, post=token_ok,
                         get=lambda *a, **k: partial)) == 3


def test_token_is_cached_between_searches():
    calls = []

    def post(url, data, timeout):
        calls.append(1)
        return token_ok(url, data, timeout)

    for _ in range(3):
        ft.search("q", "Lens", 50, 30, ENV, communes={"Lens": "1"}, post=post,
                  get=lambda *a, **k: FakeResponse(status=204))
    assert len(calls) == 1


def test_expired_token_is_renewed_once_on_401():
    tokens = iter(["old", "new"])
    statuses = []

    def post(url, data, timeout):
        return FakeResponse({"access_token": next(tokens), "expires_in": 1499})

    def get(url, params, headers, timeout):
        statuses.append(headers["Authorization"])
        return FakeResponse(status=401) if headers["Authorization"].endswith("old") else FakeResponse(status=204)

    assert ft.search("q", "Lens", 50, 30, ENV, communes={"Lens": "1"}, post=post, get=get) == []
    assert statuses == ["Bearer old", "Bearer new"]


def test_token_failure_has_no_secret():
    with pytest.raises(SourceError) as exc:
        ft.search("q", "Lens", 50, 30, ENV, communes={"Lens": "1"}, post=lambda *a, **k: FakeResponse(status=400))
    assert "400" in str(exc.value)
    assert "SECRET-FT-456" not in str(exc.value) and "ID-FT-123" not in str(exc.value)


def test_http_error_on_search():
    with pytest.raises(SourceError) as exc:
        ft.search("q", "Lens", 50, 30, ENV, communes={"Lens": "1"}, post=token_ok,
                  get=lambda *a, **k: FakeResponse(status=500))
    assert "500" in str(exc.value)


def test_call_search_passes_communes_only_to_sources_that_use_them():
    r = base_cfg(communes_insee={"Lens": "62498"})["recherche"]
    got = {}

    class Plain:
        ENV = ()

        def search(self, q, p, rayon, jours, env):
            got["plain"] = (q, p, rayon, jours)
            return []

    class WithInsee:
        ENV = ()
        USES_COMMUNES = True

        def search(self, q, p, rayon, jours, env, communes=None):
            got["insee"] = communes
            return []

    call_search(Plain(), "q", "Lens", r, {})
    call_search(WithInsee(), "q", "Lens", r, {})
    assert got == {"plain": ("q", "Lens", 50, 14), "insee": {"Lens": "62498"}}


def test_scope_demande_les_deux_droits():
    """Régression du 14/12/2026 : la recherche répond 403 insufficient_scope sans o2dsoffre."""
    from jobagent.sources import france_travail
    assert set(france_travail.SCOPE.split()) == {"api_offresdemploiv2", "o2dsoffre"}
