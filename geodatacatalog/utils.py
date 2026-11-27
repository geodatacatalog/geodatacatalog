"""Shared helpers: raster export, GeoJSON serialisation, legend handling."""
from __future__ import annotations

import json
import logging
from pathlib import Path

import geopandas as gpd
import numpy as np
import xarray as xr

log = logging.getLogger(__name__)


def _export_dataset_to_raster(ds: xr.Dataset, path: Path):
    if "time" in ds.dims:
        from odc.algo import choose_first_valid
        ds = ds.map(lambda da: choose_first_valid(da) if "time" in da.dims else da).squeeze()
    data_vars = list(ds.data_vars)
    if not data_vars:
        log.warning("Empty dataset, nothing to export")
        return
    band_legends = _band_legends(ds)
    da = xr.concat([ds[v] for v in data_vars], dim="band")
    # A 3-band uint8 GeoTIFF defaults to PHOTOMETRIC=RGB (and identical
    # band descriptions when the vars are thematic), which makes QGIS show
    # "flood_extent (Red/Green/Blue)". Keep real RGB loads RGB, force plain
    # grey bands otherwise.
    is_rgb = [str(v).lower() for v in data_vars] == ["red", "green", "blue"]
    da.rio.to_raster(path, **({} if is_rgb else {"photometric": "MINISBLACK"}))
    if not is_rgb:
        _write_band_names(path, data_vars)
    _write_rats(path, band_legends)


def _write_band_names(path, names: list[str]) -> None:
    """Set one band description per band (best-effort, GeoTIFF only)."""
    try:
        import rasterio
        from rasterio.enums import ColorInterp

        with rasterio.open(path, "r+") as dst:
            if dst.driver != "GTiff":
                return
            for index, name in enumerate(names, start=1):
                dst.set_band_description(index, str(name))
            dst.colorinterp = tuple(ColorInterp.gray for _ in range(dst.count))
    except Exception as exc:  # noqa: BLE001 — metadata only, never fail the export
        log.warning("band names: cannot write descriptions in %s (%s)", path, exc)


def _gdf_to_geojson_features(gdf: gpd.GeoDataFrame) -> list:
    """Serialise a GeoDataFrame into GeoJSON features.
    Handles out-of-bounds Timestamps (e.g. dates < 1677) stored as dtype object."""
    import pandas as pd

    gdf = gdf.copy()
    geom_col = gdf.geometry.name

    for col in gdf.select_dtypes(
        include=["datetime64[ns]", "datetime64[ns, UTC]", "datetimetz"]
    ).columns:
        gdf[col] = gdf[col].astype(str)

    for col in gdf.select_dtypes(include=["object"]).columns:
        if col == geom_col:
            continue
        if gdf[col].dropna().map(lambda v: isinstance(v, pd.Timestamp)).any():
            gdf[col] = gdf[col].astype(str)

    return json.loads(gdf.to_json(default=str)).get("features", [])


def _rgba_to_classes(canvas: np.ndarray, x_coords, y_coords,
                     legend: dict[str, str]) -> xr.DataArray:
    """Convert an RGBA canvas into a categorical band following the {hex: label} legend."""
    color_to_class, class_meta = {}, {}
    for i, (hex_c, label) in enumerate(legend.items(), start=1):
        r, g, b = int(hex_c[1:3], 16), int(hex_c[3:5], 16), int(hex_c[5:7], 16)
        color_to_class[(r, g, b)] = i
        class_meta[i] = {"color": hex_c, "label": label}

    h, w = canvas.shape[1], canvas.shape[2]
    class_band = np.zeros((h, w), dtype=np.uint8)
    for (r, g, b), cls in color_to_class.items():
        class_band[(canvas[0] == r) & (canvas[1] == g) & (canvas[2] == b)] = cls

    return xr.DataArray(
        class_band[np.newaxis], dims=["band", "y", "x"],
        coords={"band": ["class"], "y": y_coords, "x": x_coords},
        attrs={"legend": class_meta},
    )


def _apply_legend(da: xr.DataArray, legend: dict[str, str]) -> xr.DataArray:
    """Apply a legend to an already-loaded RGBA DataArray (GeoTIFF)."""
    canvas = da.values
    if canvas.ndim == 3:
        x_coords = da.x.values if "x" in da.coords else np.arange(canvas.shape[2])
        y_coords = da.y.values if "y" in da.coords else np.arange(canvas.shape[1])
        return _rgba_to_classes(canvas, x_coords, y_coords, legend)
    return da


def _normalise_legend(legend: dict) -> dict:
    """Normalise a legend config into ``{int_value: {"color": ..., "label": ...}}``.

    Accepts the two shapes found in ``catalog.yml``:

    - ``{hex_color: label}`` — the WMS/WMTS/XYZ style (Corine, BD Forêt): the
      class value is the *position* of the entry (1-based), matching
      :func:`_rgba_to_classes`, and the color is the key.
    - ``{value: label}`` or ``{value: {label: ..., color: ...}}`` — the explicit
      style for already-categorical rasters (e.g. a STAC LULC collection that
      ships integer class codes): the key *is* the pixel value.

    The returned mapping is attached to ``da.attrs["legend"]`` so callers can
    resolve a category (e.g. "Water") without hardcoding its code.
    """
    out: dict[int, dict] = {}
    for i, (key, val) in enumerate(legend.items(), start=1):
        if isinstance(val, dict):  # {value: {label:..., color:...}}
            label = val.get("label")
            color = val.get("color")
        else:
            label, color = val, None
        # A hex string key → positional class value (WMS RGBA style);
        # otherwise the key is the pixel value itself (explicit style).
        if isinstance(key, str) and key.startswith("#") and len(key) == 7:
            value = i
            color = color or key
        else:
            try:
                value = int(key)
            except (TypeError, ValueError):
                value = i
        entry: dict = {"label": label}
        if color:
            entry["color"] = color
        out[value] = entry
    return out


def _attach_legend(data, legend: dict) -> xr.DataArray | xr.Dataset:
    """Attach a normalised legend to ``data`` (DataArray or Dataset), in place.

    Existing ``attrs["legend"]`` wins, so a provider-supplied legend (STAC
    classification, WMS conversion…) is never overwritten by the static
    ``catalog.yml`` one.
    """
    if not legend or not isinstance(data, (xr.DataArray, xr.Dataset)):
        return data
    norm = _normalise_legend(legend)
    if not norm:
        return data
    if isinstance(data, xr.DataArray):
        data.attrs.setdefault("legend", norm)
    else:
        data.attrs.setdefault("legend", norm)
        for var in data.data_vars.values():
            var.attrs.setdefault("legend", norm)
    return data


def _legend_from_cf(attrs: dict) -> dict | None:
    """Build a legend from the CF ``flag_values`` / ``flag_meanings`` pair.

    Both are standard NetCDF/CF attributes (``flag_meanings`` separates words
    with spaces and joins multi-word labels with ``_``), so any provider that
    reads its variables through xarray exposes a mappable legend for free.
    """
    values = attrs.get("flag_values")
    meanings = attrs.get("flag_meanings")
    if values is None or meanings is None:
        return None
    try:
        vals = [int(v) for v in np.asarray(values).ravel()]
    except (TypeError, ValueError):
        return None
    labels = str(meanings).replace(",", " ").split()
    if len(labels) != len(vals):
        return None
    return {v: {"label": lab.replace("_", " ")} for v, lab in zip(vals, labels)}


def legend_for_data(data) -> dict:
    """Normalised legend of a DataArray/Dataset, or ``{}`` when it has none.

    Looks for an explicit ``attrs["legend"]`` (catalog config, STAC
    classification, WMS palette) first, then falls back to the CF
    ``flag_values``/``flag_meanings`` convention.
    """
    attrs = getattr(data, "attrs", None) or {}
    legend = attrs.get("legend") or attrs.get("LEGEND")
    if legend:
        return _normalise_legend(legend)
    return _legend_from_cf(attrs) or {}


# --- Raster Attribute Table (RAT) ---------------------------------------------
#
# GeoTIFF can carry a thematic RAT next to the pixels (GDAL stores it in its
# GDAL_METADATA tag), so QGIS/ArcGIS show class names and colours without a
# sidecar. rasterio has no RAT API, so the table is written through the GDAL C
# API: the bindings used by rasterio (bundled libgdal) or the system one are
# loaded with ctypes. Everything is best-effort — a missing GDAL library must
# never make an export fail.

_GDAL_API = None
_GDAL_TRIED = False

# GDALRATFieldType / GDALRATFieldUsage (stable GDAL C enum values).
_GFT_INTEGER, _GFT_STRING = 0, 2
_GFU_NAME, _GFU_RED, _GFU_GREEN, _GFU_BLUE, _GFU_ALPHA = 2, 6, 7, 8, 9


def _find_gdal_library() -> str | None:
    """Path of a usable libgdal: rasterio's bundled one first, then the system."""
    import glob
    import os

    candidates: list[str] = []
    try:
        import rasterio
        base = os.path.dirname(os.path.dirname(rasterio.__file__))
        candidates += sorted(glob.glob(os.path.join(base, "rasterio.libs", "libgdal*.so*")))
    except Exception:  # rasterio absent → fall through to the system library
        pass
    import ctypes.util
    system = ctypes.util.find_library("gdal")
    if system:
        candidates.append(system)
    return candidates[0] if candidates else None


def _gdal_api():
    """Load and cache the minimal GDAL C API needed to write a RAT (or ``None``)."""
    global _GDAL_API, _GDAL_TRIED
    if _GDAL_TRIED:
        return _GDAL_API
    _GDAL_TRIED = True
    import ctypes

    path = _find_gdal_library()
    if not path:
        return None
    try:
        lib = ctypes.CDLL(path)
        lib.GDALAllRegister.argtypes = []
        lib.GDALOpenEx.restype = ctypes.c_void_p
        lib.GDALOpenEx.argtypes = [ctypes.c_char_p, ctypes.c_uint,
                                   ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p]
        lib.GDALGetRasterBand.restype = ctypes.c_void_p
        lib.GDALGetRasterBand.argtypes = [ctypes.c_void_p, ctypes.c_int]
        lib.GDALCreateRasterAttributeTable.restype = ctypes.c_void_p
        lib.GDALCreateRasterAttributeTable.argtypes = []
        lib.GDALRATSetRowCount.argtypes = [ctypes.c_void_p, ctypes.c_int]
        lib.GDALRATCreateColumn.argtypes = [ctypes.c_void_p, ctypes.c_char_p,
                                            ctypes.c_int, ctypes.c_int]
        lib.GDALRATSetValueAsInt.argtypes = [ctypes.c_void_p, ctypes.c_int,
                                             ctypes.c_int, ctypes.c_int]
        lib.GDALRATSetValueAsString.argtypes = [ctypes.c_void_p, ctypes.c_int,
                                                ctypes.c_int, ctypes.c_char_p]
        lib.GDALSetDefaultRAT.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
        lib.GDALDestroyRasterAttributeTable.argtypes = [ctypes.c_void_p]
        lib.GDALClose.argtypes = [ctypes.c_void_p]
        lib.GDALAllRegister()
        _GDAL_API = lib
    except Exception as e:  # pragma: no cover - depends on the local GDAL build
        log.debug(f"RAT: GDAL library {path!r} unusable ({e})")
    return _GDAL_API


def _parse_hex_color(value) -> tuple[int, int, int, int] | None:
    """``#rgb``/``#rrggbb``/``#rrggbbaa``/``rrggbb`` → RGBA bytes."""
    if not isinstance(value, str):
        return None
    s = value.strip().lstrip("#")
    if len(s) == 3:
        s = "".join(c * 2 for c in s)
    if len(s) not in (6, 8):
        return None
    try:
        parts = tuple(int(s[i:i + 2], 16) for i in range(0, len(s), 2))
    except ValueError:
        return None
    return parts if len(parts) == 4 else (*parts, 255)


def _legend_rows(legend: dict) -> list[tuple[int, str, int, int, int, int]]:
    """``(value, label, r, g, b, a)`` rows sorted by class value."""
    norm = _normalise_legend(legend)
    rows = []
    for value in sorted(norm):
        entry = norm[value]
        label = str(entry.get("label") if entry.get("label") is not None else value)
        r, g, b, a = _parse_hex_color(entry.get("color")) or (0, 0, 0, 0)
        rows.append((int(value), label, r, g, b, a))
    return rows


def _band_legends(data) -> dict[int, dict]:
    """``{band_index: legend}`` for a DataArray/Dataset about to be exported.

    Band order follows the GeoTIFF writer: a DataArray is one band, a Dataset
    concatenates its data variables along ``band`` in declaration order.
    """
    if isinstance(data, xr.DataArray):
        legend = legend_for_data(data)
        return {1: legend} if legend else {}
    if isinstance(data, xr.Dataset):
        out = {}
        for index, name in enumerate(data.data_vars, start=1):
            legend = legend_for_data(data[name])
            if legend:
                out[index] = legend
        if not out:
            legend = legend_for_data(data)
            if legend:
                out[1] = legend
        return out
    return {}


def _write_rats(path, band_legends: dict[int, dict]) -> None:
    """Embed one thematic RAT per band into an existing GeoTIFF (best-effort)."""
    if not band_legends:
        return
    import os

    lib = _gdal_api()
    if lib is None:
        log.warning("RAT: no usable GDAL library found — legend not embedded in %s", path)
        return
    # GDAL_OF_UPDATE (0x01) | GDAL_OF_RASTER (0x02)
    dataset = lib.GDALOpenEx(os.fsencode(str(path)), 0x01 | 0x02, None, None, None)
    if not dataset:
        log.warning("RAT: cannot reopen %s for update — legend not embedded", path)
        return
    try:
        for band_index, legend in band_legends.items():
            rows = _legend_rows(legend)
            if not rows:
                continue
            band = lib.GDALGetRasterBand(dataset, int(band_index))
            if not band:
                continue
            rat = lib.GDALCreateRasterAttributeTable()
            if not rat:
                continue
            try:
                lib.GDALRATSetRowCount(rat, len(rows))
                for name, ftype, usage in (
                    ("Value", _GFT_INTEGER, 5),        # GFU_MinMax
                    ("Class Name", _GFT_STRING, _GFU_NAME),
                    ("Red", _GFT_INTEGER, _GFU_RED),
                    ("Green", _GFT_INTEGER, _GFU_GREEN),
                    ("Blue", _GFT_INTEGER, _GFU_BLUE),
                    ("Alpha", _GFT_INTEGER, _GFU_ALPHA),
                ):
                    lib.GDALRATCreateColumn(rat, name.encode(), ftype, usage)
                for row, (value, label, r, g, b, a) in enumerate(rows):
                    lib.GDALRATSetValueAsInt(rat, row, 0, value)
                    lib.GDALRATSetValueAsString(rat, row, 1, label.encode("utf-8"))
                    lib.GDALRATSetValueAsInt(rat, row, 2, r)
                    lib.GDALRATSetValueAsInt(rat, row, 3, g)
                    lib.GDALRATSetValueAsInt(rat, row, 4, b)
                    lib.GDALRATSetValueAsInt(rat, row, 5, a)
                lib.GDALSetDefaultRAT(band, rat)
            finally:
                lib.GDALDestroyRasterAttributeTable(rat)
    finally:
        lib.GDALClose(dataset)


def _export_dataarray_to_raster(da: xr.DataArray, path, **kwargs) -> None:
    """Write a DataArray to GeoTIFF and embed its legend as a RAT, if any."""
    da.rio.to_raster(path, **kwargs)
    _write_rats(path, _band_legends(da))
