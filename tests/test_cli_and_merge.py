"""Regression tests: negative bbox parsing, provider refresh, empty-result caching."""

import geopandas as gpd
import pytest
import yaml

from geodatacatalog.base import _is_empty_result
from geodatacatalog.explorer.cli import _join_option_values
from geodatacatalog.explorer.inspect import merge_into_catalog

# --- --bbox with west/south coordinates -----------------------------------

def test_negative_bbox_is_joined_to_its_option():
    argv = ["fetch", "cat.yml", "--bbox", "-1.9,40.7,-1.1,41.25"]
    assert _join_option_values(argv) == [
        "fetch", "cat.yml", "--bbox=-1.9,40.7,-1.1,41.25"]


def test_positive_bbox_and_other_args_are_untouched():
    argv = ["fetch", "cat.yml", "--bbox", "1.4,43.5,1.5,43.6", "-l", "foo"]
    assert _join_option_values(argv) == argv


def test_bbox_option_without_comma_is_untouched():
    # Not a bbox: leave argparse's normal behaviour (and its error) alone.
    assert _join_option_values(["--bbox", "-5"]) == ["--bbox", "-5"]


def test_already_joined_bbox_is_untouched():
    argv = ["--bbox=-1.9,40.7,-1.1,41.25"]
    assert _join_option_values(argv) == argv


# --- merge_into_catalog(update=True) --------------------------------------

def _catalog(tmp_path, search, products, auth=None):
    cfg = {"prov": {"search": search, "products": products}}
    if auth:
        cfg["prov"]["auth"] = auth
    path = tmp_path / "catalog.yml"
    path.write_text(yaml.safe_dump(cfg), encoding="utf-8")
    return path


def test_merge_default_keeps_existing_config(tmp_path):
    path = _catalog(tmp_path, {"api_endpoint": "old"}, {"a": {"productType": "a"}})
    block = {"prov": {"search": {"api_endpoint": "new"},
                      "products": {"a": {"productType": "a2"},
                                   "b": {"productType": "b"}}}}
    merge_into_catalog(block, path, validate=False)
    cfg = yaml.safe_load(path.read_text())
    assert cfg["prov"]["search"]["api_endpoint"] == "old"
    assert cfg["prov"]["products"]["a"]["productType"] == "a"
    assert cfg["prov"]["products"]["b"]["productType"] == "b"


def test_merge_update_refreshes_search_and_products(tmp_path):
    path = _catalog(tmp_path, {"api_endpoint": "old"},
                    {"a": {"productType": "a"}, "keep": {"productType": "k"}},
                    auth={"credentials": {"api_key": "x"}})
    block = {"prov": {"search": {"api_endpoint": "new"},
                      "products": {"a": {"productType": "a2"}}}}
    merge_into_catalog(block, path, validate=False, update=True)
    cfg = yaml.safe_load(path.read_text())
    assert cfg["prov"]["search"]["api_endpoint"] == "new"
    assert cfg["prov"]["products"]["a"]["productType"] == "a2"
    assert cfg["prov"]["products"]["keep"]["productType"] == "k"   # kept
    assert cfg["prov"]["auth"]["credentials"]["api_key"] == "x"    # kept


# --- empty results are not cached -----------------------------------------

def test_empty_geodataframe_is_detected():
    empty = gpd.GeoDataFrame(geometry=gpd.GeoSeries([], dtype="geometry"))
    assert _is_empty_result(empty)


def test_non_empty_result_is_not_flagged():
    gdf = gpd.GeoDataFrame(geometry=gpd.GeoSeries.from_wkt(["POINT (0 0)"], crs=4326))
    assert not _is_empty_result(gdf)
    assert _is_empty_result([])
    assert not _is_empty_result([1])


# --- REST/ArcGIS error payloads are raised, not parsed as 0 feature --------

def test_arcgis_error_payload_raises(monkeypatch):
    import requests

    from geodatacatalog.layers.rest import RESTLayer
    from geodatacatalog.request import GeoRequest

    class _Resp:
        def raise_for_status(self):
            pass

        def json(self):
            return {"error": {"message": "Invalid query parameters"}}

    monkeypatch.setattr(requests, "get", lambda *a, **k: _Resp())
    layer = RESTLayer("demo", "https://example.org/FeatureServer/1/query")
    with pytest.raises(ValueError, match="Invalid query parameters"):
        layer._fetch_sync(GeoRequest(bbox=(0, 0, 1, 1)))
