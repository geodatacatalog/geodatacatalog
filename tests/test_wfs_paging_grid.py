"""WFS pagination vs server-side page cap, and the adaptive auto-grid.

The fake WFS server mimics data.geopf.fr: it caps every GetFeature page at
``CAP`` features (whatever ``maxfeatures`` asks for) and advertises the true
total in ``numberMatched``.
"""
from __future__ import annotations

import io
from types import SimpleNamespace

from shapely.geometry import box

from geodatacatalog.layers.wfs import WFSLayer, _number_matched, _wfs_http_semaphore
from geodatacatalog.request import GeoRequest

CAP = 5000  # server-side page ceiling, like the Géoplateforme


def _make_features(n, cluster=0.8):
    """n small squares in (0,0,10,10); `cluster` share piled into (0,0,2,2)."""
    feats = []
    for i in range(n):
        if i < int(n * cluster):
            x = 0.01 + (i % 50) / 50 * 1.9
            y = 0.01 + (i // 50) / 50 * 1.9
        else:
            x = 2.0 + ((i * 7) % 800) / 800 * 7.9
            y = 2.0 + ((i * 13) % 800) / 800 * 7.9
        feats.append((f"f{i}", i, box(x, y, x + 0.01, y + 0.01)))
    return feats


def _gml(feats_page, matched, with_matched=True):
    members = []
    for fid, val, geom in feats_page:
        coords = " ".join(f"{x} {y}" for x, y in geom.exterior.coords)
        members.append(
            f'<wfs:featureMember><t:feat><t:gml_id>{fid}</t:gml_id><t:val>{val}</t:val>'
            f'<t:geom><gml:Polygon srsName="EPSG:4326"><gml:exterior><gml:LinearRing>'
            f'<gml:posList>{coords}</gml:posList></gml:LinearRing></gml:exterior>'
            f"</gml:Polygon></t:geom></t:feat></wfs:featureMember>"
        )
    nm = f'numberMatched="{matched}"' if with_matched else ""
    xml = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<wfs:FeatureCollection xmlns:wfs="http://www.opengis.net/wfs/2.0" '
        'xmlns:gml="http://www.opengis.net/gml/3.2" xmlns:t="http://t" '
        f'{nm} numberReturned="{len(feats_page)}">' + "".join(members) +
        "</wfs:FeatureCollection>"
    )
    return io.BytesIO(xml.encode())


class _FakeCRS:
    def getcode(self):
        return "EPSG:4326"


class FakeWFS:
    """Minimal WFS 2.0 stand-in with a hard per-page cap."""

    def __init__(self, feats, cap=CAP, with_matched=True):
        self.feats = feats
        self.cap = cap
        self.with_matched = with_matched
        self.contents = {"T:A": SimpleNamespace(crsOptions=[_FakeCRS()])}
        self.calls = []  # (bbox, startindex, maxfeatures)

    def getfeature(self, typename=None, bbox=None, srsname=None,
                   startindex=0, maxfeatures=None, **kw):
        self.calls.append((tuple(bbox), startindex, maxfeatures))
        b = box(*bbox)
        selected = [f for f in self.feats if f[2].intersects(b)]
        effective = min(maxfeatures or self.cap, self.cap)
        page = selected[startindex:startindex + effective]
        return _gml(page, len(selected), self.with_matched)


def _layer(feats, cap=CAP, with_matched=True, **kwargs):
    layer = WFSLayer("p__l", "https://fake.example/wfs", typename="T:A", **kwargs)
    layer._wfs_instance = FakeWFS(feats, cap=cap, with_matched=with_matched)
    return layer


def _fetch(layer, **req_kwargs):
    req = GeoRequest(bbox=(0, 0, 10, 10), crs="EPSG:4326", **req_kwargs)
    return layer._fetch_sync(req)


# --- numberMatched parsing ------------------------------------------------

def test_number_matched_parsing():
    assert _number_matched(b'<wfs:FeatureCollection numberMatched="345973" numberReturned="5">') == 345973
    assert _number_matched(b'<wfs:FeatureCollection numberOfFeatures="42"/>') == 42
    assert _number_matched(b"<root/>") is None


# --- the page-cap bug ------------------------------------------------------

def test_pagination_continues_past_server_cap():
    """page_size > server cap must NOT stop after one partial page."""
    feats = _make_features(12000)
    layer = _layer(feats, page_size=50000, auto_grid=False)
    gdf = _fetch(layer)
    assert len(gdf) == 12000
    assert not gdf["gml_id"].duplicated().any()


def test_pagination_with_matching_page_size():
    """Classic case: page_size == cap, partial last page ends the loop."""
    feats = _make_features(12000)
    layer = _layer(feats, page_size=5000, auto_grid=False)
    gdf = _fetch(layer)
    assert len(gdf) == 12000


def test_legacy_server_without_number_matched():
    """No numberMatched advertised → old rule kept: partial page = end."""
    feats = _make_features(12000)
    layer = _layer(feats, page_size=5000, auto_grid=False, with_matched=False)
    gdf = _fetch(layer)
    assert len(gdf) == 12000  # full pages then one partial page → stop, all data


def test_max_features_still_caps():
    feats = _make_features(12000)
    layer = _layer(feats, page_size=5000, auto_grid=False)
    gdf = _fetch(layer, max_features=7000)
    assert len(gdf) == 7000
    assert gdf.attrs.get("truncated") is True


# --- adaptive auto-grid ----------------------------------------------------

def test_auto_grid_splits_and_dedupes():
    """12k features (80% clustered) with a 2k grid threshold → grid + dedupe."""
    feats = _make_features(12000, cluster=0.8)
    layer = _layer(feats, page_size=5000, auto_grid=True,
                   grid_max_features=2000, grid_max_depth=4)
    gdf = _fetch(layer)
    assert len(gdf) == 12000
    assert not gdf["gml_id"].duplicated().any()  # border-straddling features de-duplicated


def test_auto_grid_not_triggered_below_threshold():
    feats = _make_features(1500)
    layer = _layer(feats, page_size=5000, auto_grid=True, grid_max_features=2000)
    fake = layer._wfs_instance
    gdf = _fetch(layer)
    assert len(gdf) == 1500
    # one count peek + one (partial) page only — no tiling happened
    assert len(fake.calls) <= 2


def test_auto_grid_disabled_uses_plain_paging():
    feats = _make_features(12000)
    layer = _layer(feats, page_size=5000, auto_grid=False)
    fake = layer._wfs_instance
    gdf = _fetch(layer)
    assert len(gdf) == 12000
    # no count peek when auto_grid is off: only full-page GetFeature calls
    assert all(mf == 5000 for _, _, mf in fake.calls)


# --- global HTTP semaphore --------------------------------------------------

def test_http_semaphore_is_shared_and_bounded():
    import threading

    from geodatacatalog.layers import wfs as wfs_mod
    from geodatacatalog.settings import default_settings
    sem = _wfs_http_semaphore()
    assert isinstance(sem, threading.Semaphore)
    assert sem is _wfs_http_semaphore()          # one process-wide instance
    assert sem is wfs_mod._wfs_http_semaphore()   # shared by every WFSLayer
    assert sem._value == max(1, 2 * default_settings().max_workers)
