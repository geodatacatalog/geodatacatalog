"""Windowed reads of HDF4 / HDF5 / NetCDF granule subdatasets (via the GDAL CLI).

STAC assets from NASA's CMR-STAC services (LP DAAC, NSIDC, GES DISC) are
scientific granules — ``.hdf`` (HDF4-EOS), ``.h5`` (HDF5) or ``.nc4`` (NetCDF) —
not cloud-optimized GeoTIFFs. ``odc.stac``/``rasterio`` cannot read them, and the
GDAL bundled with rasterio has no HDF4 driver, so this module shells out to the
system ``gdalinfo`` / ``gdal_translate`` / ``gdalwarp`` binaries (which do ship
HDF4 + HDF5 + netCDF) and returns a normal georeferenced window.

Two usage paths share the same helpers:

* :class:`~geodatacatalog.layers.stac.STACLayer` — for items whose data asset is a
  granule (``STACLayer.load`` routes there when the product declares ``hdf:``);
* the ``granule_file.py`` plugin — for a direct URL / SFTP / zip archive.
"""
from __future__ import annotations

import json
import re
import shutil
import subprocess
import tempfile
from pathlib import Path
from typing import Any, Iterable

#: ``HDF4_EOS:``, ``HDF5:``, ``NETCDF:`` or a plain path (``GTIFF``/``.bil``).
_SUBDATASET_DRIVER_RE = re.compile(r"^(HDF4_EOS|HDF4|HDF5|NETCDF|GTIFF)\s*:", re.IGNORECASE)

#: Placeholder accepted in a fully-specified ``subdataset`` template.
PLACEHOLDER = "{path}"


def _run(cmd: list[str], what: str) -> str:
    proc = subprocess.run(cmd, capture_output=True, text=True)
    if proc.returncode != 0:
        tail = (proc.stderr or proc.stdout or "").strip().splitlines()[-6:]
        raise RuntimeError(f"{what} failed: " + " | ".join(tail))
    return proc.stdout


def list_subdatasets(path: str | Path) -> list[str]:
    """Every ``SUBDATASET_x_NAME`` of a granule, or ``[]`` for a plain raster."""
    try:
        out = _run(["gdalinfo", "-json", str(path)], f"gdalinfo {Path(path).name}")
        meta = (json.loads(out).get("metadata") or {}).get("SUBDATASETS") or {}
    except Exception:
        return []
    return [value for key, value in meta.items() if key.upper().endswith("_NAME")]


def resolve_subdataset(path: str | Path, spec: str | None) -> tuple[str, str]:
    """Return ``(gdal_name, variable_name)`` for ``spec`` inside ``path``.

    ``spec`` may be:

    * ``None`` — ``path`` is already a plain raster (``.bil``, ``.tif``…);
    * a full GDAL name (``HDF5:"{path}"://Grid/precipitation``), with the
      ``{path}`` placeholder substituted;
    * a substring of a subdataset name (``ET_500m``, ``Geophysical_Data/sm_surface``,
      ``Grid/precipitation``) — matched case-insensitively; the shortest match wins.
    """
    path_str = str(path)
    if spec and _SUBDATASET_DRIVER_RE.match(spec):
        return spec.replace(PLACEHOLDER, path_str), _variable_name(spec)

    candidates = list_subdatasets(path_str)
    if not candidates:  # plain georeferenced raster
        return path_str, spec or Path(path_str).stem

    if not spec:
        raise RuntimeError(
            f"{Path(path_str).name} exposes {len(candidates)} subdatasets and no "
            f"`subdataset` was given: {[c.split(':')[-1] for c in candidates[:6]]}"
        )
    needle = spec.casefold()
    matches = [c for c in candidates if needle in c.casefold()]
    if not matches:  # fall back to matching only the last path component
        matches = [c for c in candidates if needle in c.rsplit(":", 1)[-1].casefold()]
    if not matches:
        raise RuntimeError(
            f"no subdataset matching {spec!r} in {Path(path_str).name} — available: "
            f"{[c.split(':')[-1] for c in candidates[:10]]}"
        )
    chosen = min(matches, key=len)
    return chosen, _variable_name(chosen)


def _variable_name(gdal_name: str) -> str:
    """Last path component of a GDAL subdataset name (``…/ET_500m`` → ``ET_500m``)."""
    tail = re.split(r"[:/]", gdal_name.rstrip("/"))[-1]
    return tail or "band1"


def transform_bounds(bbox: tuple[float, float, float, float],
                     src_crs: str, dst_crs: str) -> tuple[float, float, float, float]:
    """``bbox`` from ``src_crs`` to ``dst_crs`` (always_xy)."""
    from pyproj import Transformer

    if src_crs == dst_crs:
        return bbox
    tr = Transformer.from_crs(src_crs, dst_crs, always_xy=True)
    xs, ys = tr.transform([bbox[0], bbox[2], bbox[0], bbox[2]],
                          [bbox[1], bbox[1], bbox[3], bbox[3]])
    return (min(xs), min(ys), max(xs), max(ys))


def _auto_georef(src: str) -> tuple[tuple[float, float, float, float] | None, str | None]:
    """``(ullr, srs)`` advertised by GDAL for a subdataset, if any."""
    try:
        meta = json.loads(_run(["gdalinfo", "-json", src], "gdalinfo subdataset"))
    except Exception:
        return None, None
    gt = meta.get("geoTransform")
    size = meta.get("size") or [0, 0]
    if not gt or not size[0] or not size[1] or list(gt) == [0.0, 1.0, 0.0, 0.0, 0.0, 1.0]:
        return None, None
    x0, dx, _, y0, _, dy = gt
    ullr = (x0, y0, x0 + dx * size[0], y0 + dy * size[1])
    srs = meta.get("coordinateSystem", {}).get("wkt") or None
    return ullr, srs


def read_window(
    path: str | Path,
    bbox: tuple[float, float, float, float],
    crs: str,
    resolution: tuple[float, float] | float | None = None,
    *,
    subdataset: str | None = None,
    ullr: Iterable[float] | None = None,
    srs: str | None = None,
    resample: str = "near",
    workdir: str | Path | None = None,
    nodata: float | None = None,
) -> tuple[Any, Any, Any, Any, str]:
    """Crop/reproject one subdataset window to ``bbox`` (in ``crs``).

    Returns ``(array, transform, crs, nodata, variable_name)`` — the array is 2-D
    (``y``, ``x``) in ``crs``.

    ``ullr`` (``(xmin, ymin, xmax, ymax)``) manually georeferences a granule whose
    subdataset carries no transform (GES DISC IMERG ``.nc4``, NSIDC SMAP ``.h5``);
    it is expressed in ``srs`` (default ``EPSG:4326``).
    """
    import numpy as np
    import rasterio

    src, var = resolve_subdataset(path, subdataset)
    if resolution is None:
        res_x = res_y = None
    elif isinstance(resolution, (int, float)):
        res_x = res_y = float(resolution)
    else:
        res_x, res_y = float(resolution[0]), float(resolution[1])

    tmp = Path(tempfile.mkdtemp(prefix="gdc_hdf_", dir=str(workdir) if workdir else None))
    try:
        pre = src
        if ullr is not None:
            geo = tmp / "georef.vrt"
            _run(["gdal_translate", "-q", "-of", "VRT", "-a_srs", srs or "EPSG:4326",
                  "-a_ullr", *[str(v) for v in ullr], src, str(geo)],
                 "gdal_translate (manual georeferencing)")
            pre = str(geo)
        else:
            detected, _detected_srs = _auto_georef(src)
            if detected is None:
                raise RuntimeError(
                    f"{Path(str(path)).name}: subdataset {var!r} has no georeferencing — "
                    f"declare `ullr` (and `srs`) in the catalog config"
                )

        out = tmp / "window.tif"
        cmd = ["gdalwarp", "-q", "-overwrite", "-of", "GTiff", "-t_srs", crs,
               "-te", *[str(v) for v in bbox]]
        if res_x:
            cmd += ["-tr", str(res_x), str(res_y), "-r", resample]
        if nodata is not None:
            cmd += ["-srcnodata", str(nodata), "-dstnodata", str(nodata)]
        cmd += [pre, str(out)]
        _run(cmd, f"gdalwarp {Path(str(path)).name}:{var}")

        with rasterio.open(out) as ds:
            arr = ds.read(1)
            transform = ds.transform
            out_crs = ds.crs
            out_nodata = ds.nodata
        if arr.size == 0:
            raise RuntimeError(f"empty window for {Path(str(path)).name}:{var} over {bbox}")
        sentinel = out_nodata if out_nodata is not None else -9999
        if not np.any(arr != sentinel):
            raise RuntimeError(
                f"window for {Path(str(path)).name}:{var} over {bbox} is entirely nodata"
            )
        return arr, transform, out_crs, out_nodata, var
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def download(url: str, dest: str | Path, headers: dict[str, str] | None = None,
             timeout: int = 900) -> Path:
    """Stream ``url`` to ``dest`` (idempotent: a non-empty file is reused)."""
    import requests

    dest = Path(dest)
    if dest.exists() and dest.stat().st_size > 0:
        return dest
    dest.parent.mkdir(parents=True, exist_ok=True)
    part = dest.with_name(dest.name + ".part")
    with requests.get(url, headers=headers or {}, stream=True, timeout=timeout) as r:
        r.raise_for_status()
        with open(part, "wb") as fh:
            for chunk in r.iter_content(1 << 20):
                fh.write(chunk)
    part.replace(dest)
    return dest


def download_sftp(host: str, port: int, user: str, password: str,
                  remote: str, dest: str | Path, timeout: int = 1800) -> Path:
    """Fetch ``remote`` over SFTP with the ``curl`` binary (libssh2)."""
    dest = Path(dest)
    if dest.exists() and dest.stat().st_size > 0:
        return dest
    dest.parent.mkdir(parents=True, exist_ok=True)
    part = dest.with_name(dest.name + ".part")
    url = f"sftp://{host}:{port}/{remote.lstrip('/')}"
    proc = subprocess.run(
        ["curl", "-sk", "--fail", "--max-time", str(timeout),
         "-u", f"{user}:{password}", url, "-o", str(part)],
        capture_output=True, text=True,
    )
    if proc.returncode != 0:
        raise RuntimeError(f"SFTP download failed: {proc.stderr.strip()[-400:]}")
    part.replace(dest)
    return dest
