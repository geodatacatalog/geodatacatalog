"""Legend extraction and GDAL RAT embedding on raster export."""

from types import SimpleNamespace

import numpy as np
import pytest
import xarray as xr


def _da(values, legend=None):
    values = np.asarray(values)
    da = xr.DataArray(values, dims=("y", "x"),
                      coords={"y": np.arange(values.shape[0], 0, -1) - 0.5,
                              "x": np.arange(values.shape[1]) + 0.5})
    if legend is not None:
        da.attrs["legend"] = legend
    return da


def test_legend_from_cf_flags():
    from geodatacatalog.utils import _legend_from_cf

    legend = _legend_from_cf({
        "flag_values": [0, 1, 2],
        "flag_meanings": "no_water open_water partial_surface_water",
    })
    assert legend == {
        0: {"label": "no water"},
        1: {"label": "open water"},
        2: {"label": "partial surface water"},
    }
    assert _legend_from_cf({"flag_values": [0, 1], "flag_meanings": "only_one"}) is None


def test_legend_for_data_prefers_explicit_attr():
    from geodatacatalog.utils import legend_for_data

    da = _da([[1]], legend={1: {"label": "Water", "color": "#0000ff"}})
    da.attrs["flag_values"] = [1]
    da.attrs["flag_meanings"] = "ignored"
    assert legend_for_data(da) == {1: {"label": "Water", "color": "#0000ff"}}


def test_classification_legend_from_stac_item():
    from geodatacatalog.layers.stac import _legend_from_classification

    classes = [
        {"value": 10, "description": "Tree cover", "color_hint": "006400"},
        {"value": 20, "name": "Shrubland", "color-hint": "#FFBB22"},
    ]
    item = SimpleNamespace(
        assets={"map": SimpleNamespace(extra_fields={"classification:classes": classes})},
        properties={},
    )
    legend = _legend_from_classification([item])
    assert legend[10] == {"label": "Tree cover", "color": "#006400"}
    assert legend[20] == {"label": "Shrubland", "color": "#FFBB22"}
    assert _legend_from_classification([SimpleNamespace(assets={}, properties={})]) is None


def test_band_legends_dataset_is_per_variable():
    from geodatacatalog.utils import _band_legends

    ds = xr.Dataset({
        "water": _da([[0, 1]], legend={0: "no water", 1: "open water"}),
        "prob": _da([[0.5, 0.7]]),
    })
    assert _band_legends(ds) == {1: {0: {"label": "no water"}, 1: {"label": "open water"}}}


def test_export_embeds_rat(tmp_path):
    import rioxarray  # noqa: F401  (registers the .rio accessor)
    from affine import Affine

    from geodatacatalog.utils import _export_dataarray_to_raster, _gdal_api

    if _gdal_api() is None:  # no GDAL shared library on this machine
        pytest.skip("no libgdal available for RAT writing")

    da = _da([[1, 2], [2, 1]], legend={1: {"label": "Water", "color": "#0000ff"},
                                      2: {"label": "Forest", "color": "#008000"}})
    da = da.rio.write_crs("EPSG:4326").rio.write_transform(Affine(1, 0, 0, 0, -1, 2))
    path = tmp_path / "classes.tif"
    _export_dataarray_to_raster(da, path)

    raw = path.read_bytes()
    assert b"DEFAULT_RASTER_ATTRIBUTE_TABLE" in raw
    assert b"Forest" in raw and not list(tmp_path.glob("*.aux.xml"))


def test_export_without_legend_writes_no_rat(tmp_path):
    import rioxarray  # noqa: F401
    from affine import Affine

    from geodatacatalog.utils import _export_dataarray_to_raster

    da = _da([[0.1, 0.2]], legend=None)
    da = da.rio.write_crs("EPSG:4326").rio.write_transform(Affine(1, 0, 0, 0, -1, 1))
    path = tmp_path / "continuous.tif"
    _export_dataarray_to_raster(da, path)
    assert b"DEFAULT_RASTER_ATTRIBUTE_TABLE" not in path.read_bytes()
