"""Lots 1–3: AOI-aware cache keys, atomic raster cache, resolution heuristic,
typed per-layer statuses, request ids, and the public fetch_async API.

Fully offline: fake layers, no network.
"""
from __future__ import annotations

import asyncio
import json
from pathlib import Path

import geopandas as gpd
import pytest
import requests
from shapely.geometry import box

from geodatacatalog import GeoRequest, LayerError, LayerStatus
from geodatacatalog.asyncutil import REQUEST_ID, RequestIdFilter, new_request_id, run_sync
from geodatacatalog.base import BaseLayer, LayerConfigError, LayerKind, classify_exception
from geodatacatalog.catalog import GeoDataCatalog
from geodatacatalog.request import _resolution_from_bbox

# --- fake layers -------------------------------------------------------------

class _OkLayer(BaseLayer):
    kind = LayerKind.VECTOR

    def __init__(self, lid="stub__ok"):
        super().__init__(lid, "https://example.org")

    def _fetch_sync(self, request):
        return gpd.GeoDataFrame({"v": [1]}, geometry=[box(0, 0, 1, 1)], crs="EPSG:4326")


class _EmptyLayer(BaseLayer):
    kind = LayerKind.VECTOR

    def __init__(self, lid="stub__empty"):
        super().__init__(lid, "https://example.org")

    def _fetch_sync(self, request):
        return gpd.GeoDataFrame(geometry=gpd.GeoSeries([], dtype="geometry"), crs="EPSG:4326")


class _TimeoutLayer(BaseLayer):
    kind = LayerKind.VECTOR

    def __init__(self, lid="stub__timeout"):
        super().__init__(lid, "https://example.org")

    def _fetch_sync(self, request):
        raise TimeoutError("deadline exceeded")


class _NetLayer(BaseLayer):
    kind = LayerKind.VECTOR

    def __init__(self, lid="stub__net"):
        super().__init__(lid, "https://example.org")

    def _fetch_sync(self, request):
        raise requests.exceptions.ConnectionError("refused")


class _ParseLayer(BaseLayer):
    kind = LayerKind.VECTOR

    def __init__(self, lid="stub__parse"):
        super().__init__(lid, "https://example.org")

    def _fetch_sync(self, request):
        raise json.JSONDecodeError("bad json", "doc", 0)


def _catalog(tmp_path, *layers) -> GeoDataCatalog:
    return GeoDataCatalog(layers=list(layers), cache_dir=str(tmp_path))


# --- Lot 1.1: the cache key must include the AOI geometry, not just the bbox --
# ...but only for the layers that actually send that geometry to the server.

def test_cache_key_separates_same_bbox_different_aoi():
    g1 = gpd.GeoDataFrame(geometry=[box(0, 0, 1, 1)], crs="EPSG:4326")
    # Force the SAME bbox with two different geometries:
    r1 = GeoRequest(bbox=(0, 0, 2, 2), aoi_gdf=g1)
    r2 = GeoRequest(bbox=(0, 0, 2, 2), aoi_gdf=gpd.GeoDataFrame(geometry=[box(0, 0, 1, 2)], crs="EPSG:4326"))
    r3 = GeoRequest(bbox=(0, 0, 2, 2), aoi_gdf=g1)  # identical to r1
    r4 = GeoRequest(bbox=(0, 0, 2, 2))             # no AOI at all
    k1 = r1.cache_key("layer")
    assert r2.cache_key("layer") != k1          # same bbox, different polygon → different key
    assert r3.cache_key("layer") == k1          # identical AOI → same key
    assert r4.cache_key("layer") != k1          # no AOI → distinct from any AOI
    # An AOI-aware layer (declares "aoi") separates them:
    aoi_layer = _OkLayer()
    aoi_layer.cache_fields = BaseLayer.cache_fields | {"aoi"}
    assert aoi_layer._cache_key(r1) != aoi_layer._cache_key(r2)
    # A bbox-only layer does not: the clip happens after the cache write, so
    # both masks legitimately share the same server response.
    bbox_layer = _OkLayer()
    assert bbox_layer._cache_key(r1) == bbox_layer._cache_key(r2)


def test_aoi_hash_is_crs_insensitive_and_stable():
    g4326 = gpd.GeoDataFrame(geometry=[box(0, 0, 1, 1)], crs="EPSG:4326")
    g3857 = g4326.to_crs("EPSG:3857")
    r_a = GeoRequest(aoi_gdf=g4326)
    r_b = GeoRequest(aoi_gdf=g3857)
    assert r_a.aoi_hash == r_b.aoi_hash
    # Same explicit bbox + same AOI (modulo CRS round-trip) → same cache key:
    r_b2 = GeoRequest(bbox=(0, 0, 1, 1), aoi_gdf=g3857)
    assert r_a.cache_key("l") == r_b2.cache_key("l")


def test_two_aoi_same_bbox_do_not_share_a_cache_entry(tmp_path):
    """End-to-end: a layer whose result depends on the AOI geometry must not be
    served from the cache of another polygon with the same bbox (OSM/STAC-style
    server-side filtering)."""
    seen = []

    class _AoiAwareLayer(BaseLayer):
        kind = LayerKind.VECTOR
        cache_fields = BaseLayer.cache_fields | {"aoi"}

        def __init__(self):
            super().__init__("stub__aoi", "https://example.org")

        def _fetch_sync(self, request):
            seen.append(request.aoi_hash)
            n = 1 if request.aoi_gdf.geometry.iloc[0].equals(box(0, 0, 1, 1)) else 2
            return gpd.GeoDataFrame(
                {"v": list(range(n))},
                geometry=[box(0, 0, 1, 1)] * n, crs="EPSG:4326")

    cat = _catalog(tmp_path, _AoiAwareLayer())
    g1 = gpd.GeoDataFrame(geometry=[box(0, 0, 1, 1)], crs="EPSG:4326")
    g2 = gpd.GeoDataFrame(geometry=[box(0, 0, 1, 1.5)], crs="EPSG:4326")  # same bbox width, taller
    # Same bbox for both requests:
    r1 = GeoRequest(bbox=(0, 0, 1, 2), aoi_gdf=g1)
    r2 = GeoRequest(bbox=(0, 0, 1, 2), aoi_gdf=g2)
    out1 = cat.fetch(r1, layers=["stub__aoi"])
    out2 = cat.fetch(r2, layers=["stub__aoi"])
    assert len(out1["stub__aoi"]) == 1
    assert len(out2["stub__aoi"]) == 2      # NOT the cached 1-feature result
    assert len(set(seen)) == 2               # both fetches really hit the layer


def test_only_aoi_aware_layers_key_on_the_aoi_geometry():
    """Which real layers separate two masks sharing a bbox, and which share.

    Locked-in invariant: a future narrowing of ``cache_fields`` on STAC or a
    plugin would otherwise silently reintroduce stale cache hits, and adding
    ``aoi`` to a bbox-only layer would needlessly fragment its cache.
    """
    from geodatacatalog.layers.osmnx import OSMNXLayer
    from geodatacatalog.layers.plugin import PythonPluginLayer
    from geodatacatalog.layers.stac import STACLayer
    from geodatacatalog.layers.wcs import WCSLayer
    from geodatacatalog.layers.wfs import WFSLayer
    from geodatacatalog.layers.xyz import XYZLayer

    cases = [
        (lambda: OSMNXLayer("l", url="https://example.org/osm"), True),
        (lambda: STACLayer("l", "https://example.org/stac", "collection"), True),
        (lambda: PythonPluginLayer("l", "https://example.org", "mod.py", "product"), True),
        (lambda: WFSLayer("l", "https://example.org/wfs", "ns:layer"), False),
        (lambda: WCSLayer("l", "https://example.org/wcs"), False),
        (lambda: XYZLayer("l", "https://example.org/{z}/{x}/{y}.png"), False),
    ]
    g1 = gpd.GeoDataFrame(geometry=[box(0, 0, 1, 1)], crs="EPSG:4326")
    g2 = gpd.GeoDataFrame(geometry=[box(0, 0, 1, 1.5)], crs="EPSG:4326")  # same bbox
    r1 = GeoRequest(bbox=(0, 0, 1, 2), aoi_gdf=g1)
    r2 = GeoRequest(bbox=(0, 0, 1, 2), aoi_gdf=g2)
    for factory, expects_aoi in cases:
        layer = factory()
        separated = layer._cache_key(r1) != layer._cache_key(r2)
        assert separated is expects_aoi, f"{type(layer).__name__}: expected aoi in key = {expects_aoi}"


def test_bbox_only_layer_shares_a_cache_entry_between_masks(tmp_path):
    """The other half of the rule: a bbox-only layer is clipped *after* the
    cache write, so two masks over the same bbox must cost one server call."""
    calls = []

    class _BboxLayer(BaseLayer):
        kind = LayerKind.VECTOR

        def __init__(self):
            super().__init__("stub__bbox", "https://example.org")

        def _fetch_sync(self, request):
            calls.append(request.bbox)
            return gpd.GeoDataFrame(
                {"v": [1]}, geometry=[box(0, 0, 1, 1)], crs="EPSG:4326")

    cat = _catalog(tmp_path, _BboxLayer())
    g1 = gpd.GeoDataFrame(geometry=[box(0, 0, 1, 1)], crs="EPSG:4326")
    g2 = gpd.GeoDataFrame(geometry=[box(0, 0, 1, 1.5)], crs="EPSG:4326")  # same bbox
    r1 = GeoRequest(bbox=(0, 0, 1, 2), aoi_gdf=g1)
    r2 = GeoRequest(bbox=(0, 0, 1, 2), aoi_gdf=g2)
    out1 = cat.fetch(r1, layers=["stub__bbox"])
    out2 = cat.fetch(r2, layers=["stub__bbox"])
    assert len(calls) == 1                  # one server call, one cache entry
    assert len(out1["stub__bbox"]) == len(out2["stub__bbox"]) == 1


# --- Lot 1.2: atomic raster cache write ---------------------------------------
def test_raster_cache_write_is_atomic_and_leaves_no_tmp(tmp_path):
    import numpy as np
    import xarray as xr

    class _RasterLayer(BaseLayer):
        kind = LayerKind.RASTER

        def __init__(self):
            super().__init__("stub__raster", "https://example.org")

        def _fetch_sync(self, request):
            da = xr.DataArray(np.zeros((1, 4, 4)), dims=["band", "y", "x"],
                              coords={"band": ["b1"], "y": range(4), "x": range(4)})
            return da.rio.write_crs("EPSG:3857")

    cat = _catalog(tmp_path, _RasterLayer())
    req = GeoRequest(bbox=(0, 0, 1, 1), resolution=10)
    res = cat.fetch(req, layers=["stub__raster"])
    assert res.statuses["stub__raster"] == LayerStatus.OK
    tifs = list(Path(cat.cache.directory).glob("*.tif"))
    assert len(tifs) == 1                       # exactly one final GeoTIFF
    assert not list(Path(cat.cache.directory).glob("*.tmp.tif"))  # no leftover tmp
    # Second fetch → cache hit, same file, still no tmp
    res2 = cat.fetch(req, layers=["stub__raster"])
    assert res2.statuses["stub__raster"] == LayerStatus.OK
    assert len(list(Path(cat.cache.directory).glob("*.tif"))) == 1


# --- Lot 1.3: resolution heuristic ---------------------------------------------

def test_resolution_follows_the_larger_span():
    # Same latitude band, dlon doubled → resolution exactly doubled (span rule).
    assert _resolution_from_bbox((0, 0, 2, 1)) == pytest.approx(2 * _resolution_from_bbox((0, 0, 1, 1)))
    # The same 2° span reached through the width or through the height gives the
    # same resolution (cos(lat) correction only) — the docstring's real claim.
    assert _resolution_from_bbox((0, 0, 2, 1)) == pytest.approx(_resolution_from_bbox((0, 0, 1, 2)), rel=1e-3)
    assert _resolution_from_bbox((0, 0, 0.01, 3)) == pytest.approx(
        _resolution_from_bbox((0, 0, 3, 0.01)), rel=1e-3)
    # Square at the equator: unchanged vs the width-only heuristic
    assert _resolution_from_bbox((0, 0, 1, 1)) == pytest.approx(_resolution_from_bbox((0, 0, 1, 0.999)))


def test_resolution_keeps_elongated_bboxes_under_the_pixel_guard():
    """The point of the span rule: a narrow, tall emprise must not be sampled
    at the resolution of its (tiny) width, which would explode the raster."""
    bbox = (0.0, 0.0, 0.01, 3.0)          # ~1 km wide, ~333 km tall
    res = _resolution_from_bbox(bbox)
    width_m = 1_113.0                      # 0.01° at the equator
    height_m = 331_700.0                   # 3° of latitude
    assert (width_m / res) * (height_m / res) <= 4_000_000
    # ...and it is coarser than what the old width-only heuristic produced
    # (z ≈ log2(720/0.01) = 16.1 → ~2.2 m/px over that area).
    assert res > 100


def test_resolution_auto_flag():
    r_auto = GeoRequest(bbox=(0, 0, 1, 1))
    assert r_auto.resolution_auto is True
    r_expl = GeoRequest(bbox=(0, 0, 1, 1), resolution=10)
    assert r_expl.resolution_auto is False
    assert r_expl.resolution == 10
    # dataclasses.replace (used by effective_request) keeps the flag consistent:
    import dataclasses
    r2 = dataclasses.replace(r_auto, resolution=30)
    assert r2.resolution_auto is False and r2.resolution == 30


def test_raster_layer_warns_on_auto_resolution(tmp_path, caplog):
    import logging

    import numpy as np
    import xarray as xr

    class _RasterLayer(BaseLayer):
        kind = LayerKind.RASTER

        def __init__(self):
            super().__init__("stub__raster", "https://example.org")

        def _fetch_sync(self, request):
            da = xr.DataArray(np.zeros((1, 4, 4)), dims=["band", "y", "x"]).rio.write_crs("EPSG:3857")
            return da

    cat = _catalog(tmp_path, _RasterLayer())
    with caplog.at_level(logging.WARNING, logger="geodatacatalog.base"):
        cat.fetch(GeoRequest(bbox=(0, 0, 1, 1)), layers=["stub__raster"], no_cache=True)
    assert any("automatic resolution" in r.message for r in caplog.records)


# --- Lot 2: typed statuses, classification, request id -------------------------

def test_classify_exception():
    assert classify_exception(TimeoutError("x")) == LayerStatus.TIMEOUT
    assert asyncio.TimeoutError is TimeoutError  # 3.11+: same class, one check suffices
    assert classify_exception(requests.exceptions.Timeout("x")) == LayerStatus.TIMEOUT
    assert classify_exception(requests.exceptions.ConnectionError("x")) == LayerStatus.NETWORK
    assert classify_exception(LayerConfigError("bad typename")) == LayerStatus.CONFIG
    assert classify_exception(json.JSONDecodeError("m", "d", 0)) == LayerStatus.PARSE
    assert classify_exception(KeyError("features")) == LayerStatus.PARSE
    assert classify_exception(RuntimeError("weird")) == LayerStatus.INVALID
    resp = requests.Response()
    resp.status_code = 503
    assert classify_exception(requests.exceptions.HTTPError("err", response=resp)) == LayerStatus.NETWORK
    resp.status_code = 404
    assert classify_exception(requests.exceptions.HTTPError("err", response=resp)) == LayerStatus.INVALID


def test_fetch_reports_typed_errors_and_request_id(tmp_path):
    cat = _catalog(tmp_path, _OkLayer(), _TimeoutLayer(), _NetLayer(), _ParseLayer(), _EmptyLayer())
    res = cat.fetch(GeoRequest(bbox=(0, 0, 1, 1)),
                    layers=["stub__ok", "stub__timeout", "stub__net", "stub__parse", "stub__empty"])
    assert res.request_id and len(res.request_id) == 8
    assert res.statuses["stub__ok"] == LayerStatus.OK
    assert res.statuses["stub__empty"] == LayerStatus.EMPTY
    assert res.statuses["stub__timeout"] == LayerStatus.TIMEOUT
    assert res.statuses["stub__net"] == LayerStatus.NETWORK
    assert res.statuses["stub__parse"] == LayerStatus.PARSE
    assert res["stub__ok"] is not None and res["stub__timeout"] is None
    for lid, status in (("stub__timeout", LayerStatus.TIMEOUT),
                        ("stub__net", LayerStatus.NETWORK),
                        ("stub__parse", LayerStatus.PARSE)):
        err = res.errors[lid]
        assert isinstance(err, LayerError)
        assert err.status == status
        assert err.layer_id == lid
        assert err.request_id == res.request_id
    assert "stub__ok" not in res.errors and "stub__empty" not in res.errors


def test_multi_polygon_fetch_typed_errors_per_polygon(tmp_path):
    cat = _catalog(tmp_path, _OkLayer(), _TimeoutLayer())
    aoi = gpd.GeoDataFrame(
        {"id": ["a", "b"]},
        geometry=[box(0, 0, 1, 1), box(2, 2, 3, 3)], crs="EPSG:4326")
    res = cat.fetch(GeoRequest(aoi_gdf=aoi), layers=["stub__ok", "stub__timeout"])
    assert set(res.errors) == {"a", "b"}
    for pid in ("a", "b"):
        assert res.errors[pid]["stub__timeout"].status == LayerStatus.TIMEOUT
        assert res.errors[pid]["stub__timeout"].polygon_id == pid
        assert "stub__ok" not in res.errors[pid]
        assert res.statuses[pid]["stub__ok"] == LayerStatus.OK
    assert res.request_id
    # repr mentions the request id
    assert f"req={res.request_id}" in repr(res)


def test_request_id_in_log_records(tmp_path, caplog):
    import logging
    cat = _catalog(tmp_path, _OkLayer())
    with caplog.at_level(logging.INFO, logger="geodatacatalog"):
        res = cat.fetch(GeoRequest(bbox=(0, 0, 1, 1)), layers=["stub__ok"])
    recs = [r for r in caplog.records if getattr(r, "request_id", None) == res.request_id]
    assert recs, "log records should carry the fetch's request_id"


def test_request_id_reaches_provider_threads(tmp_path, caplog):
    """``run_in_executor`` does not copy the context by itself: the layer logs
    emitted from the worker thread must still carry the fetch's request_id."""
    import logging

    class _ThreadLoggingLayer(BaseLayer):
        kind = LayerKind.VECTOR

        def __init__(self):
            super().__init__("stub__threadlog", "https://example.org")

        def _fetch_sync(self, request):
            from geodatacatalog.asyncutil import REQUEST_ID
            from geodatacatalog.base import log as base_log
            base_log.info(f"from-worker ctx={REQUEST_ID.get() or '-'}")
            return gpd.GeoDataFrame({"v": [1]}, geometry=[box(0, 0, 1, 1)], crs="EPSG:4326")

    cat = _catalog(tmp_path, _ThreadLoggingLayer())
    with caplog.at_level(logging.INFO, logger="geodatacatalog"):
        res = cat.fetch(GeoRequest(bbox=(0, 0, 1, 1)), layers=["stub__threadlog"])
    worker = [r for r in caplog.records if "from-worker" in r.getMessage()]
    assert worker, "the worker thread should have logged"
    assert worker[0].request_id == res.request_id
    assert f"ctx={res.request_id}" in worker[0].getMessage()


# --- Lot 3: fetch_async / run_sync ----------------------------------------------

def test_fetch_async_is_awaitable_and_concurrent(tmp_path):
    cat = _catalog(tmp_path, _OkLayer(), _EmptyLayer())

    async def main():
        # Two fetches concurrently on the same catalog, plus one nested fetch
        # through the sync wrapper (loop already running → nest_asyncio path).
        r1, r2, r3 = await asyncio.gather(
            cat.fetch_async(GeoRequest(bbox=(0, 0, 1, 1)), layers=["stub__ok"]),
            cat.fetch_async(GeoRequest(bbox=(2, 2, 3, 3)), layers=["stub__empty"]),
            asyncio.to_thread(cat.fetch, GeoRequest(bbox=(4, 4, 5, 5)), layers=["stub__ok"]),
        )
        return r1, r2, r3

    r1, r2, r3 = asyncio.run(main())
    assert r1.statuses["stub__ok"] == LayerStatus.OK
    assert r2.statuses["stub__empty"] == LayerStatus.EMPTY
    assert r3.statuses["stub__ok"] == LayerStatus.OK
    assert len({r1.request_id, r2.request_id, r3.request_id}) == 3


def test_fetch_inside_running_loop_without_nest_asyncio(tmp_path, monkeypatch):
    """Loop already running + nest_asyncio unavailable → dedicated-thread fallback."""
    import geodatacatalog.asyncutil as au
    monkeypatch.setattr(au, "_apply_nest_asyncio", lambda: False)
    cat = _catalog(tmp_path, _OkLayer())

    async def main():
        return cat.fetch(GeoRequest(bbox=(0, 0, 1, 1)), layers=["stub__ok"])

    res = asyncio.run(main())
    assert res.statuses["stub__ok"] == LayerStatus.OK


def test_run_sync_no_running_loop(tmp_path):
    async def coro():
        return 42
    assert run_sync(coro()) == 42


def test_request_id_contextvar_roundtrip():
    rid = new_request_id()
    token = REQUEST_ID.set(rid)
    try:
        import logging
        rec = logging.LogRecord("geodatacatalog.test", logging.INFO, __file__, 1, "m", (), None)
        assert RequestIdFilter().filter(rec)
        assert rec.request_id == rid
    finally:
        REQUEST_ID.reset(token)
    rec = logging.LogRecord("geodatacatalog.test", logging.INFO, __file__, 1, "m", (), None)
    assert RequestIdFilter().filter(rec)
    assert rec.request_id == "-"
