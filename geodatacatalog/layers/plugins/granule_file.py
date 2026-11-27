"""Direct granule source — HTTP(S) / SFTP / zip archive → raster or NetCDF.

For datasets that are *not* served through a STAC item API: a static archive
(FAO HWSD), an SFTP drop (GLEAM), or a single granule URL (LAADS VCDWD NRT).
The window is cropped with the same GDAL helper the STAC HDF path uses
(``geodatacatalog.layers.hdf``), so any HDF4/HDF5/NetCDF/plain-raster granule
works.

Example catalog block::

    fao_hwsd:
      search:
        type: granule_file.py
      products:
        hwsd2_mu:
          productType: HWSD2.bil
          source:
            url: https://.../HWSD2_RASTER.zip
            member: HWSD2.bil          # file to extract from the archive
            subdataset: HWSD2.bil
          defaultRequest: {bbox: [5.10, 51.20, 5.45, 51.40], crs: EPSG:4326}

    gleam_v43:
      search:
        type: granule_file.py
        need_auth: true
      auth:
        credentials:
          username: ${GLEAM_SFTP_USER}
          password: ${GLEAM_SFTP_PASSWORD}
      products:
        e_monthly_2024:
          productType: E_2024_GLEAM_v4.3a_MO.nc
          source:
            sftp: {host: ${GLEAM_SFTP_HOST}, port: ${GLEAM_SFTP_PORT},
                   remote: data/v4.3a/monthly/E/E_2024_GLEAM_v4.3a_MO.nc}
            variable: E               # read with xarray (keeps the time dim)
          exportFormat: nc
"""
from __future__ import annotations

import os
import zipfile
from pathlib import Path


def _cache_dir(config: dict) -> Path:
    explicit = (config.get("search") or {}).get("cache_dir") or config.get("cache_dir")
    if explicit:
        return Path(os.path.expanduser(str(explicit)))
    try:
        from geodatacatalog.settings import load_settings
        return Path(load_settings().cache_dir) / "_granules"
    except Exception:
        return Path(os.path.expanduser("~/.geodatacatalog/cache")) / "_granules"


def _headers(config: dict) -> dict:
    creds = ((config.get("auth") or {}).get("credentials") or {})
    token = creds.get("token")
    if token:
        return {"Authorization": f"Bearer {token}"}
    return {}


def _materialise(src: dict, cache: Path, config: dict) -> Path:
    """Download (and unzip) the granule; returns a local file path."""
    from geodatacatalog.layers.hdf import download, download_sftp

    sftp = src.get("sftp")
    if sftp:
        creds = ((config.get("auth") or {}).get("credentials") or {})

        def _val(v, key):
            return os.environ.get(v[2:-1], v) if isinstance(v, str) and v.startswith("${") else v

        remote = _val(sftp.get("remote"), "remote")
        local = cache / Path(str(remote)).name
        return download_sftp(
            host=_val(sftp.get("host"), "host"),
            port=int(_val(sftp.get("port", 22), "port")),
            user=creds.get("username") or os.environ.get("GLEAM_SFTP_USER", ""),
            password=creds.get("password") or os.environ.get("GLEAM_SFTP_PASSWORD", ""),
            remote=str(remote),
            dest=local,
        )

    url = src.get("url") or (config.get("search") or {}).get("api_endpoint")
    if not url:
        raise RuntimeError("granule_file: no `source.url` nor SFTP block in the product config")
    local = download(url, cache / Path(str(url).split("?")[0]).name,
                     headers=_headers(config))

    member = src.get("member")
    if member or zipfile.is_zipfile(local):
        target = cache / "unzipped" / str(member or "")
        if member and target.exists():
            return target
        with zipfile.ZipFile(local) as zf:
            if member:
                names = [n for n in zf.namelist() if n.endswith(str(member))]
                if not names:
                    raise RuntimeError(f"granule_file: {member!r} not in {local.name}")
                chosen = names[0]
                # GDAL needs the sidecars too (.hdr/.prj/.blw/.stx) for a BIL
                stem = str(Path(chosen).with_suffix(""))
                siblings = [n for n in zf.namelist()
                            if str(Path(n).with_suffix("")) == stem]
                out = None
                for n in siblings:
                    dst_path = cache / "unzipped" / n
                    dst_path.parent.mkdir(parents=True, exist_ok=True)
                    with zf.open(n) as fh, open(dst_path, "wb") as dst:
                        dst.write(fh.read())
                    if n == chosen:
                        out = dst_path
                return out
            # no member asked: extract every .bil/.tif/.hdf/.nc and use the first
            wanted = [n for n in zf.namelist()
                      if Path(n).suffix.lower() in (".bil", ".tif", ".hdf", ".h5", ".nc", ".nc4")]
            if not wanted:
                raise RuntimeError(f"granule_file: no raster in {local.name}")
            out = cache / "unzipped" / wanted[0]
            out.parent.mkdir(parents=True, exist_ok=True)
            with zf.open(wanted[0]) as fh, open(out, "wb") as dst:
                dst.write(fh.read())
            return out
    return local


def _read_xarray(path: Path, src: dict, bbox, request):
    """Open a NetCDF/HDF with xarray and window it on a lon/lat bbox."""
    import xarray as xr

    ds = xr.open_dataset(path)
    lon = src.get("lon_dim") or next(
        (d for d in ds.dims if d.lower() in ("lon", "longitude", "x")), None)
    lat = src.get("lat_dim") or next(
        (d for d in ds.dims if d.lower() in ("lat", "latitude", "y")), None)
    if lon is None or lat is None:
        raise RuntimeError(f"granule_file: no lon/lat dims in {path.name} ({list(ds.dims)})")

    if bbox:
        minx, miny, maxx, maxy = bbox
        yvals = ds[lat].values
        ascending = yvals[0] < yvals[-1]
        ds = ds.sel({lon: slice(minx, maxx),
                     lat: slice(miny, maxy) if ascending else slice(maxy, miny)})
        if ds.sizes.get(lon, 0) == 0 or ds.sizes.get(lat, 0) == 0:
            raise RuntimeError(
                f"granule_file: no data in {path.name} over bbox={bbox} — "
                f"is the window outside the grid?")

    variable = src.get("variable")
    if variable:
        if variable not in ds:
            raise RuntimeError(
                f"granule_file: variable {variable!r} absent from {path.name} "
                f"(available: {list(ds.data_vars)})")
        keep = [variable]
    else:
        keep = [v for v in ds.data_vars if lon in ds[v].dims and lat in ds[v].dims]
    return ds[keep].load()


def fetch(request, product_type, config, layer_id=None):
    """Plugin entry point — returns an ``xr.DataArray`` or ``xr.Dataset``.

    ``layer_id`` (optional, injected by ``PythonPluginLayer``) is only used to
    drive this layer's live progress bar: 1 = granule downloaded, 2 = window
    read/extracted.
    """
    import numpy as np
    import xarray as xr

    from geodatacatalog.layers.hdf import read_window, transform_bounds

    def _tick(done: int, total: int = 2) -> None:
        if not layer_id:
            return
        try:
            from geodatacatalog import progress
            progress.update(layer_id, done, total, unit="step")
        except Exception:  # progress display must never break a fetch
            pass

    product = config.get("_product") or {}
    src = dict(product.get("source") or {})
    defaults = dict(product.get("defaultRequest") or product.get("default_request") or {})

    bbox = tuple(float(v) for v in (defaults.get("bbox") or request.bbox or ()))
    if len(bbox) != 4:
        raise RuntimeError(
            "granule_file: give an AOI through `defaultRequest.bbox` or the request bbox")
    crs = defaults.get("crs") or request.crs or "EPSG:4326"
    resolution = defaults["resolution"] if "resolution" in defaults else request.resolution
    if resolution in (0, "native"):
        resolution = None  # keep the granule's native pixel size

    cache = _cache_dir(config)
    cache.mkdir(parents=True, exist_ok=True)
    _tick(0)
    path = _materialise(src, cache, config)
    _tick(1)

    if src.get("variable") or src.get("xarray"):
        out = _read_xarray(path, src, bbox, request)
        _tick(2)
        return out

    arr, transform, out_crs, nodata, var = read_window(
        path,
        transform_bounds(bbox, "EPSG:4326", crs),
        crs,
        resolution,
        subdataset=src.get("subdataset"),
        ullr=src.get("ullr"),
        srs=src.get("srs"),
        resample=src.get("resample", "near"),
        workdir=cache,
    )
    name = src.get("name") or var
    h, w = arr.shape
    da = xr.DataArray(
        arr,
        dims=("y", "x"),
        coords={
            "y": transform.f + transform.e * (np.arange(h) + 0.5),
            "x": transform.c + transform.a * (np.arange(w) + 0.5),
        },
        name=name,
    ).rio.write_crs(out_crs).rio.write_transform(transform)
    if nodata is not None:
        da.rio.write_nodata(nodata, inplace=True)
    _tick(2)
    return da
