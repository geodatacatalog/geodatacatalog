"""defaultRequest precedence: explicit request fields must win over layer pins."""
import pytest

from geodatacatalog import GeoRequest
from geodatacatalog.layers.stac import STACLayer


def _layer():
    layer = STACLayer(
        "test__pinned",
        "https://example.invalid/stac",
        collection="test-collection",
        default_request={
            "bbox": [5.10, 51.20, 5.45, 51.40],
            "crs": "EPSG:4326",
            "resolution": 20,
            "datetime": "2026-11-26T00:00:00Z/2026-11-26T23:59:59Z",
        },
    )
    return layer


def test_explicit_bbox_datetime_resolution_win():
    layer = _layer()
    req = GeoRequest(bbox=(12.0, 46.0, 21.0, 52.0), datetime="2024-09-12/2024-09-20",
                     resolution=100)
    eff = layer.effective_request(req)
    assert eff.bbox == (12.0, 46.0, 21.0, 52.0)
    assert eff.datetime == "2024-09-12/2024-09-20"
    assert eff.resolution == 100


def test_layer_defaults_fill_what_was_not_asked():
    layer = _layer()
    req = GeoRequest(bbox=(12.0, 46.0, 21.0, 52.0))
    eff = layer.effective_request(req)
    # bbox asked → kept; date/resolution not asked → layer pins apply
    assert eff.bbox == (12.0, 46.0, 21.0, 52.0)
    assert eff.datetime == "2026-11-26T00:00:00Z/2026-11-26T23:59:59Z"
    assert eff.resolution == 20


def test_empty_explicit_keeps_every_layer_pin():
    layer = _layer()
    req = GeoRequest(bbox=(12.0, 46.0, 21.0, 52.0), explicit=frozenset())
    eff = layer.effective_request(req)
    assert eff.bbox == (5.10, 51.20, 5.45, 51.40)
    assert eff.resolution == 20


def test_default_crs_does_not_count_as_explicit():
    req = GeoRequest(bbox=(1.0, 43.0, 1.5, 43.5))
    assert "crs" not in req.explicit
    req2 = GeoRequest(bbox=(1.0, 43.0, 1.5, 43.5), crs="EPSG:2154")
    assert "crs" in req2.explicit
