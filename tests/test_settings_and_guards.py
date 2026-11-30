"""Fast, offline tests for settings externalisation, cache-key guards and
network/ memory guards. No network access anywhere."""

import hashlib
import json
import logging
from pathlib import Path

import pytest
import requests
import yaml

from geodatacatalog import GeoRequest, load_catalog
from geodatacatalog.base import (BaseLayer, LayerError, LayerKind, LayerStatus,
                                 _redact_secrets, retry_on_network_error)
from geodatacatalog.catalog import GeoDataCatalog
from geodatacatalog.layers.stac import STACLayer
from geodatacatalog.layers.wfs import WFSLayer
from geodatacatalog.layers.wms import WMSLayer
from geodatacatalog.layers.wmts import WMTSLayer
from geodatacatalog.results import _clip_to_aoi
from geodatacatalog.settings import (
    _DEFAULTS,
    Settings,
    _packaged_defaults,
    load_settings,
    parse_size,
    resolve_config_path,
)

# --- settings YAML --------------------------------------------------------

def test_parse_size():
    assert parse_size(1024) == 1024
    assert parse_size("10GiB") == 10 * 1024**3
    assert parse_size("512MiB") == 512 * 1024**2
    assert parse_size("1GB") == 1000**3
    assert parse_size("1_000_000") == 1_000_000


def test_defaults_come_only_from_the_packaged_yaml():
    # Single source of truth: the packaged geodatacatalog.config.yml. No value
    # is hard-coded in settings.py — Settings() must equal the packaged YAML.
    raw = _packaged_defaults()
    assert _DEFAULTS["cache_ttl"] == raw["cache_ttl"]
    assert Settings() == Settings.from_dict({}) == Settings.from_dict(raw)


def test_load_settings_from_yaml_merges_over_packaged_defaults(tmp_path):
    p = tmp_path / "geodatacatalog.config.yml"
    p.write_text(
        "catalog: ./my_catalog.yml\ncache_dir: ./my_cache\n"
        "cache_ttl: 60\ncache_size_limit: 2GiB\nmax_tiles: 16\nsome_unknown_key: 1\n",
        encoding="utf-8",
    )
    st = load_settings(p)
    assert st.catalog == "./my_catalog.yml"      # relative paths kept as-is
    assert st.cache_dir == "./my_cache"
    assert st.cache_ttl == 60
    assert st.cache_size_limit == 2 * 1024**3
    assert st.max_tiles == 16
    # Untouched keys are inherited from the packaged YAML, not from Python literals.
    assert st.max_workers == Settings().max_workers
    assert st.user_agent == Settings().user_agent


def test_default_paths_live_in_home():
    import os
    # The catalog sits directly in the home so the user sees and edits it;
    # the (bulky) cache stays in a dot-directory. Values come from the YAML.
    raw = _packaged_defaults()
    assert raw["catalog"] == "~/.geodatacatalog/catalog.yml"
    assert raw["cache_dir"] == "~/.geodatacatalog/cache"
    st = Settings()
    assert st.catalog == os.path.expanduser("~/.geodatacatalog/catalog.yml")
    assert st.cache_dir == os.path.expanduser("~/.geodatacatalog/cache")


def test_load_settings_missing_explicit_path_raises(tmp_path):
    with pytest.raises(FileNotFoundError):
        load_settings(tmp_path / "nope.yml")


def test_home_config_is_found_from_any_cwd(tmp_path, monkeypatch):
    # A pip-installed user edits ~/geodatacatalog.config.yml once — no env var
    # needed; it is picked up from any working directory.
    monkeypatch.delenv("GEODATACATALOG_CONFIG", raising=False)
    home = tmp_path / "home"
    home.mkdir()
    (home / "geodatacatalog.config.yml").write_text("cache_ttl: 77\n", encoding="utf-8")
    monkeypatch.setenv("HOME", str(home))
    workdir = tmp_path / "some_project"
    workdir.mkdir()
    monkeypatch.chdir(workdir)
    st = load_settings()
    assert st.cache_ttl == 77
    assert resolve_config_path() == home / "geodatacatalog.config.yml"


def test_project_config_wins_over_home(tmp_path, monkeypatch):
    monkeypatch.delenv("GEODATACATALOG_CONFIG", raising=False)
    home = tmp_path / "home"
    home.mkdir()
    (home / "geodatacatalog.config.yml").write_text("cache_ttl: 77\n", encoding="utf-8")
    monkeypatch.setenv("HOME", str(home))
    proj = tmp_path / "proj"
    proj.mkdir()
    (proj / "geodatacatalog.config.yml").write_text("cache_ttl: 42\n", encoding="utf-8")
    monkeypatch.chdir(proj)
    assert load_settings().cache_ttl == 42
    assert resolve_config_path() == proj / "geodatacatalog.config.yml"


def test_env_var_is_an_optional_override(tmp_path, monkeypatch):
    monkeypatch.delenv("GEODATACATALOG_CONFIG", raising=False)
    elsewhere = tmp_path / "elsewhere.yml"
    elsewhere.write_text("cache_ttl: 5\n", encoding="utf-8")
    monkeypatch.setenv("GEODATACATALOG_CONFIG", str(elsewhere))
    monkeypatch.chdir(tmp_path)  # no local config file
    assert load_settings().cache_ttl == 5
    assert resolve_config_path() == elsewhere


def test_resolve_config_path_falls_back_to_packaged(tmp_path, monkeypatch):
    monkeypatch.delenv("GEODATACATALOG_CONFIG", raising=False)
    monkeypatch.setenv("HOME", str(tmp_path))  # no home config either
    monkeypatch.chdir(tmp_path)
    from geodatacatalog.settings import packaged_config_path
    assert resolve_config_path() == packaged_config_path()
    assert load_settings().cache_ttl == Settings().cache_ttl  # packaged defaults


def test_materialize_config_writes_editable_copy(tmp_path, monkeypatch):
    from geodatacatalog.settings import materialize_config, packaged_config_path
    monkeypatch.delenv("GEODATACATALOG_CONFIG", raising=False)
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.chdir(tmp_path)
    dest = materialize_config()  # defaults to ~/geodatacatalog.config.yml
    assert dest == tmp_path / "home" / "geodatacatalog.config.yml"
    assert dest.read_text(encoding="utf-8") == packaged_config_path().read_text(encoding="utf-8")
    with pytest.raises(FileExistsError):
        materialize_config()
    materialize_config(force=True)  # overwrite is explicit
    custom = materialize_config(tmp_path / "proj" / "geodatacatalog.config.yml")
    assert custom.is_file()


def test_cli_config_init_and_show(tmp_path, monkeypatch, capsys):
    from geodatacatalog.explorer.cli import main
    monkeypatch.delenv("GEODATACATALOG_CONFIG", raising=False)
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.chdir(tmp_path)
    assert main(["config", "--init"]) == 0
    out = capsys.readouterr().out
    assert "geodatacatalog.config.yml" in out
    assert (tmp_path / "home" / "geodatacatalog.config.yml").is_file()
    assert main(["config"]) == 0
    out = capsys.readouterr().out
    assert "config file" in out and "cache_ttl" in out


def test_catalog_reads_settings_from_project_root(tmp_path, monkeypatch):
    monkeypatch.delenv("GEODATACATALOG_CONFIG", raising=False)
    (tmp_path / "geodatacatalog.config.yml").write_text("cache_ttl: 123\nmax_workers: 9\n", encoding="utf-8")
    monkeypatch.chdir(tmp_path)  # the "project root" for this test
    cat = GeoDataCatalog(layers=[], cache_dir=str(tmp_path / "c"))
    assert cat.cache_ttl == 123
    assert cat.max_workers == 9
    # Explicit constructor args still win over the YAML file.
    cat2 = GeoDataCatalog(layers=[], cache_dir=str(tmp_path / "c2"), cache_ttl=5)
    assert cat2.cache_ttl == 5
    # cache_dir omitted → the settings default (home), not ./geo_cache.
    cat3 = GeoDataCatalog(layers=[], settings=Settings(cache_dir=str(tmp_path / "c3")))
    assert str(cat3._cache_dir) == str(tmp_path / "c3")


def test_load_catalog_defaults_from_settings(tmp_path, monkeypatch):
    monkeypatch.delenv("GEODATACATALOG_CONFIG", raising=False)
    (tmp_path / "geodatacatalog.config.yml").write_text(
        "catalog: ./my_catalog.yml\ncache_dir: ./my_cache\ncache_ttl: 999\n", encoding="utf-8")
    (tmp_path / "my_catalog.yml").write_text(yaml.safe_dump({
        "prov": {"search": {"type": "REST", "api_endpoint": "https://example.org"},
                 "products": {"l": {"productType": "x"}}},
    }), encoding="utf-8")
    monkeypatch.chdir(tmp_path)
    cat = load_catalog()  # no path, no cache_dir → both from the config file
    assert cat.cache_ttl == 999
    assert "prov__l" in cat.layers
    assert cat.catalog_path == Path("my_catalog.yml")  # as written in the config
    assert Path(cat.cache.directory).resolve() == (tmp_path / "my_cache").resolve()


def test_load_catalog_uses_config_yaml(tmp_path, monkeypatch):
    monkeypatch.delenv("GEODATACATALOG_CONFIG", raising=False)
    (tmp_path / "geodatacatalog.config.yml").write_text("cache_ttl: 999\n", encoding="utf-8")
    (tmp_path / "catalog.yml").write_text(yaml.safe_dump({
        "prov": {"search": {"type": "REST", "api_endpoint": "https://example.org"},
                 "products": {"l": {"productType": "x"}}},
    }), encoding="utf-8")
    monkeypatch.chdir(tmp_path)
    cat = load_catalog(tmp_path / "catalog.yml", cache_dir=str(tmp_path / "c"))
    assert cat.cache_ttl == 999
    assert "prov__l" in cat.layers


# --- cache key guards -----------------------------------------------------

def test_cache_key_depends_on_layer_config():
    req = GeoRequest(bbox=(0.0, 0.0, 1.0, 1.0))
    a = WFSLayer("p__l", "https://example.org/wfs", typename="A")
    b = WFSLayer("p__l", "https://example.org/wfs", typename="B")
    assert a._cache_key(req) != b._cache_key(req)
    # Same layer, same request → stable key.
    assert a._cache_key(req) == WFSLayer("p__l", "https://example.org/wfs", typename="A")._cache_key(req)


def test_cache_key_ignores_datetime_for_wfs():
    layer = WFSLayer("p__l", "https://example.org/wfs", typename="A")
    k1 = layer._cache_key(GeoRequest(bbox=(0, 0, 1, 1), datetime="2024-01-01/2024-02-01"))
    k2 = layer._cache_key(GeoRequest(bbox=(0, 0, 1, 1), datetime="2025-06-01/2025-07-01"))
    assert k1 == k2


def test_cache_key_keeps_datetime_for_stac():
    layer = STACLayer("p__s", "https://example.org", collection="c")
    k1 = layer._cache_key(GeoRequest(bbox=(0, 0, 1, 1), datetime="2024-01-01/2024-02-01"))
    k2 = layer._cache_key(GeoRequest(bbox=(0, 0, 1, 1), datetime="2025-06-01/2025-07-01"))
    assert k1 != k2


def test_config_fingerprint_redacts_secrets():
    layer = WFSLayer("p__l", "https://example.org/wfs?a=1", typename="A")
    layer.kwargs["api_token"] = "super-secret-value"
    fp = layer._config_fingerprint()
    # The fingerprint must not contain the secret in clear text: rebuild the
    # payload the same way and check the redacted form hashes to fp.
    payload = {"url": layer.url, "layer_id": layer.layer_id}
    for k, v in vars(layer).items():
        if k.startswith("_") or k in ("kwargs", "settings", "layer_id", "url"):
            continue
        payload[k] = v
    blob = json.dumps(_redact_secrets(payload), sort_keys=True, default=str).encode()
    assert hashlib.sha256(blob).hexdigest()[:12] == fp


# --- retry on HTTP 429/5xx -------------------------------------------------

def _http_error(status: int) -> requests.exceptions.HTTPError:
    resp = requests.Response()
    resp.status_code = status
    return requests.exceptions.HTTPError(f"HTTP {status}", response=resp)


def test_retry_on_503_then_gives_up():
    calls = []

    @retry_on_network_error(retries=3, delay=0)
    def fetch():
        calls.append(1)
        raise _http_error(503)

    with pytest.raises(RuntimeError, match="Failed after 3 attempts"):
        fetch()
    assert len(calls) == 3


def test_retry_on_429_honours_retry_after():
    calls = []
    resp = requests.Response()
    resp.status_code = 429
    resp.headers["Retry-After"] = "0"

    @retry_on_network_error(retries=2, delay=0)
    def fetch():
        calls.append(1)
        raise requests.exceptions.HTTPError("429", response=resp)

    with pytest.raises(RuntimeError):
        fetch()
    assert len(calls) == 2


def test_no_retry_on_client_error_400():
    calls = []

    @retry_on_network_error(retries=3, delay=0)
    def fetch():
        calls.append(1)
        raise _http_error(400)

    with pytest.raises(requests.exceptions.HTTPError):
        fetch()
    assert len(calls) == 1


# --- memory guards ----------------------------------------------------------

def test_wmts_grid_size_and_zoom_fit():
    bbox = (0.0, 0.0, 10.0, 10.0)
    nx, ny = WMTSLayer._grid_size(bbox, 10)
    assert nx * ny > 16
    layer = WMTSLayer("p__w", "https://example.org/wmts", layer_name="L")
    fitted = layer._fit_zoom(bbox, 10, max_tiles=16)
    assert fitted < 10
    nx2, ny2 = WMTSLayer._grid_size(bbox, fitted)
    assert nx2 * ny2 <= 16
    # Already small enough → unchanged.
    assert layer._fit_zoom((0.0, 0.0, 0.01, 0.01), 10, max_tiles=4096) == 10
    # None disables the guard.
    assert layer._fit_zoom(bbox, 10, None) == 10


def test_wms_cap_size():
    assert WMSLayer._cap_size(10000, 10000, 50_000_000) == (7071, 7071)
    assert WMSLayer._cap_size(100, 100, 50_000_000) == (100, 100)
    assert WMSLayer._cap_size(100, 100, None) == (100, 100)


# --- multi-polygon error propagation ----------------------------------------

class _FailLayer(BaseLayer):
    kind = LayerKind.VECTOR

    def __init__(self):
        super().__init__("stub__fail", "https://example.org")

    def _fetch_sync(self, request):
        raise RuntimeError("boom")


def test_multi_polygon_errors_are_collected(tmp_path):
    cat = GeoDataCatalog(layers=[_FailLayer()], cache_dir=str(tmp_path))
    reqs = [GeoRequest(bbox=(0, 0, 1, 1), polygon_id="a"),
            GeoRequest(bbox=(2, 2, 3, 3), polygon_id="b")]
    errors_per_poly: dict = {}
    raw = cat._run_async(cat._fetch_all_polygons(
        reqs, ["stub__fail"], parallel=False, cache=cat.cache, errors_per_poly=errors_per_poly))
    assert set(errors_per_poly) == {"a", "b"}
    for pid in ("a", "b"):
        err = errors_per_poly[pid]["stub__fail"]
        assert isinstance(err, LayerError)
        assert err.status == LayerStatus.INVALID
        assert err.polygon_id == pid
        assert "boom" in err.message
    assert raw == [{"stub__fail": None}, {"stub__fail": None}]


# --- loud clip failure ------------------------------------------------------

def test_clip_failure_logs_warning(caplog):
    import numpy as np
    import xarray as xr

    da = xr.DataArray(np.zeros((1, 2, 2)), dims=["band", "y", "x"]).rio.write_crs("EPSG:3857")
    with caplog.at_level(logging.WARNING):
        out = _clip_to_aoi(da, None)  # aoi_gdf=None → AttributeError inside → warning
    assert out is da
    assert any("UNCLIPPED" in r.message for r in caplog.records)
