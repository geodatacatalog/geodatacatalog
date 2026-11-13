"""Failover across Overpass instances (no network: ``_query`` is monkeypatched)."""
import requests
import pytest

from geodatacatalog.layers.plugins import overpass


def _http_error(status):
    resp = requests.models.Response()
    resp.status_code = status
    return requests.exceptions.HTTPError(f"HTTP {status}", response=resp)


@pytest.fixture(autouse=True)
def _clear_cache():
    overpass._LAST_GOOD.clear()
    yield
    overpass._LAST_GOOD.clear()


def test_endpoint_order_configured_then_mirrors():
    eps = overpass._endpoints({"api_endpoint": "https://a/api/interpreter"})
    assert eps[0] == "https://a/api/interpreter"
    assert eps[1:] == list(overpass.DEFAULT_MIRRORS)


def test_endpoint_order_explicit_fallbacks_no_defaults():
    eps = overpass._endpoints({
        "api_endpoint": "https://a/api/interpreter",
        "api_endpoints": ["https://b/api/interpreter", "https://a/api/interpreter"],
    })
    assert eps == ["https://a/api/interpreter", "https://b/api/interpreter"]


def test_last_good_endpoint_goes_first_then_expires():
    search = {"api_endpoint": "https://a/api/interpreter",
              "api_endpoints": ["https://b/api/interpreter"], "endpoint_ttl": 600}
    overpass._remember("https://b/api/interpreter")
    assert overpass._endpoints(search)[0] == "https://b/api/interpreter"

    search["endpoint_ttl"] = 0
    assert overpass._endpoints(search)[0] == "https://a/api/interpreter"


def test_fetch_elements_switches_on_502(monkeypatch):
    tried = []

    def fake_query(url, ql, timeout, wall):
        tried.append(url)
        if "bad" in url:
            raise _http_error(502)
        return [{"type": "node", "id": 1, "lat": 1, "lon": 2}]

    monkeypatch.setattr(overpass, "_query", fake_query)
    els = overpass._fetch_elements(
        {"api_endpoint": "https://bad/api/interpreter",
         "api_endpoints": ["https://good/api/interpreter"]}, "ql", 10)
    assert len(els) == 1
    assert tried == ["https://bad/api/interpreter", "https://good/api/interpreter"]
    assert "https://good/api/interpreter" in overpass._LAST_GOOD


def test_fetch_elements_does_not_mask_client_errors(monkeypatch):
    def fake_query(url, ql, timeout, wall):
        raise _http_error(400)

    monkeypatch.setattr(overpass, "_query", fake_query)
    with pytest.raises(requests.exceptions.HTTPError):
        overpass._fetch_elements({"api_endpoint": "https://a/api/interpreter",
                                  "api_endpoints": ["https://b/api/interpreter"]}, "ql", 10)


def test_fetch_elements_reports_every_failure(monkeypatch):
    def fake_query(url, ql, timeout, wall):
        raise requests.exceptions.ReadTimeout("slow")

    monkeypatch.setattr(overpass, "_query", fake_query)
    with pytest.raises(requests.exceptions.RetryError) as exc:
        overpass._fetch_elements({"api_endpoint": "https://a/api/interpreter",
                                  "api_endpoints": ["https://b/api/interpreter"]}, "ql", 10)
    assert "https://a/api/interpreter" in str(exc.value)
    assert "https://b/api/interpreter" in str(exc.value)
