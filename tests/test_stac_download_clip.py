"""STAC download(clip=True): write the AOI window to disk without a full in-RAM load.

Offline: assets point at local files (a COG and a Zarr cube built in tmp_path).
"""
import numpy as np
import pystac
import pytest
import xarray as xr

from geodatacatalog import GeoRequest
from geodatacatalog.layers.stac import STACLayer

rasterio = pytest.importorskip("rasterio")


def _layer():
    return STACLayer("test__clip", "https://example.invalid/stac", collection="c")


def _item(asset_key, href, media_type):
    item = pystac.Item(
        id="item1",
        geometry={"type": "Polygon", "coordinates": [[[0, 0], [10, 0], [10, 10], [0, 10], [0, 0]]]},
        bbox=[0, 0, 10, 10],
        datetime="2024-01-15T00:00:00Z",
        properties={},
    )
    item.add_asset(asset_key, pystac.Asset(href=str(href), media_type=media_type))
    return item


def _write_cog(path, n=100, res=0.1):
    """A 100x100 single-band COG over lon/lat 0..10, pixel value = column index."""
    from rasterio.transform import from_origin
    data = np.tile(np.arange(n, dtype="uint16"), (n, 1))
    with rasterio.open(
        path, "w", driver="GTiff", width=n, height=n, count=1, dtype="uint16",
        crs="EPSG:4326", transform=from_origin(0, 10, res, res), tiled=True,
        blockxsize=32, blockysize=32, compress="deflate",
    ) as dst:
        dst.write(data, 1)
    return data


def _write_zarr(path, n=100):
    """A small Zarr cube: var 't2m' over (time=2, lat, lon), lat/lon 0..10."""
    rng = np.random.default_rng(0)
    times = np.array(["2024-01-01", "2024-01-02"], dtype="datetime64[ns]")
    lat = np.linspace(0, 10, n)
    lon = np.linspace(0, 10, n)
    ds = xr.Dataset(
        {"t2m": (("time", "lat", "lon"), rng.random((2, n, n)).astype("float32"))},
        coords={"time": times, "lat": lat, "lon": lon},
    )
    ds.to_zarr(path, mode="w")
    return ds


def test_download_clip_cog_writes_aoi_window(tmp_path):
    cog = tmp_path / "src.tif"
    src_data = _write_cog(cog)
    item = _item("B04", cog, "image/tiff; application=geotiff; profile=cloud-optimized")
    req = GeoRequest(bbox=(2.0, 2.0, 5.0, 5.0), datetime="2024-01-01/2024-01-31",
                     resolution=10)
    out = _layer().download([item], req, tmp_path / "out")

    assert len(out) == 1 and out[0].suffix == ".tif"
    with rasterio.open(out[0]) as ds:
        assert ds.crs.to_epsg() == 4326
        assert ds.width == 30 and ds.height == 30          # 0.1° pixels over a 3° AOI
        assert ds.bounds.left == pytest.approx(2.0)
        assert ds.bounds.bottom == pytest.approx(2.0)
        assert ds.bounds.right == pytest.approx(5.0)
        assert ds.bounds.top == pytest.approx(5.0)
        data = ds.read(1)
    # pixel values match the source window (value = column index: cols 20..49)
    np.testing.assert_array_equal(data, src_data[50:80, 20:50])


def test_download_raw_cog_copies_whole_file(tmp_path):
    cog = tmp_path / "src.tif"
    _write_cog(cog)
    item = _item("B04", cog, "image/tiff")
    req = GeoRequest(bbox=(2.0, 2.0, 5.0, 5.0), datetime="2024-01-01/2024-01-31",
                     resolution=10)
    out = _layer().download([item], req, tmp_path / "out", clip=False)

    assert len(out) == 1 and out[0].name == "item1_B04.tif"
    with rasterio.open(out[0]) as ds:
        assert ds.width == 100 and ds.height == 100          # whole granule, not clipped


def test_download_clip_zarr_writes_aoi_window(tmp_path):
    store = tmp_path / "cube.zarr"
    src = _write_zarr(store)
    item = _item("t2m", store, "application/vnd.zarr")
    req = GeoRequest(bbox=(2.0, 2.0, 5.0, 5.0), datetime="2024-01-01/2024-01-31",
                     resolution=10)
    out = _layer().download([item], req, tmp_path / "out", bands=["t2m"])

    assert len(out) == 1 and out[0].name == "item1_t2m.zarr"
    ds = xr.open_zarr(out[0])
    n_full = src.sizes["lat"]
    assert 0 < ds.sizes["lat"] < n_full                     # windowed, not the full cube
    assert 0 < ds.sizes["lon"] < n_full
    assert ds.sizes["time"] == 2                            # datetime range kept both steps
    assert ds["lat"].values.min() >= 2.0 and ds["lat"].values.max() <= 5.0
    assert ds["lon"].values.min() >= 2.0 and ds["lon"].values.max() <= 5.0
    # values identical to the source window
    np.testing.assert_allclose(
        ds["t2m"].isel(time=0).values,
        src["t2m"].isel(time=0).sel(lat=slice(2, 5), lon=slice(2, 5)).values,
    )


def test_download_clip_zarr_outside_aoi_raises(tmp_path):
    store = tmp_path / "cube.zarr"
    _write_zarr(store)
    item = _item("t2m", store, "application/vnd.zarr")
    req = GeoRequest(bbox=(50.0, 50.0, 51.0, 51.0), datetime="2024-01-01/2024-01-31",
                     resolution=10)
    with pytest.raises(RuntimeError, match="no Zarr data in this area"):
        _layer().download([item], req, tmp_path / "out")


def test_download_clip_cog_outside_aoi_raises(tmp_path):
    cog = tmp_path / "src.tif"
    _write_cog(cog)
    item = _item("B04", cog, "image/tiff")
    req = GeoRequest(bbox=(50.0, 50.0, 51.0, 51.0), datetime="2024-01-01/2024-01-31",
                     resolution=10)
    with pytest.raises(RuntimeError, match="does not overlap"):
        _layer().download([item], req, tmp_path / "out")
