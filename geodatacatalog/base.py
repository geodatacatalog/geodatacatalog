"""Core types: LayerKind, LayerStatus, LayerResult and the abstract BaseLayer."""
from __future__ import annotations

import asyncio
import contextvars
import logging
import os
import tempfile
import time
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import diskcache
import geopandas as gpd
import rioxarray  # noqa: F401 — registers the .rio accessor on xarray
import xarray as xr

from .request import GeoRequest
from .settings import Settings, default_settings
from .utils import (
    _attach_legend,
    _export_dataarray_to_raster,
    _export_dataset_to_raster,
    _gdf_to_geojson_features,
)

log = logging.getLogger(__name__)

#: HTTP status codes worth retrying (rate limiting + transient server errors).
_RETRYABLE_STATUS = frozenset({429, 500, 502, 503, 504})

#: Key names whose values are masked before they can reach a cache key.
_SECRET_KEY_HINTS = ("key", "token", "secret", "password", "auth", "credential", "header")


def _redact_secrets(obj):
    """Recursively mask secret-looking values so they never land in a cache key."""
    from types import SimpleNamespace

    if isinstance(obj, SimpleNamespace):
        return _redact_secrets(vars(obj))
    if isinstance(obj, dict):
        return {
            k: ("***" if any(h in str(k).lower() for h in _SECRET_KEY_HINTS) else _redact_secrets(v))
            for k, v in obj.items()
        }
    if isinstance(obj, (list, tuple)):
        return [_redact_secrets(v) for v in obj]
    return obj


def _retry_after_seconds(response, cap: float = 60.0) -> float | None:
    """Parse a ``Retry-After`` header (delta-seconds or HTTP-date) into seconds, capped."""
    value = response.headers.get("Retry-After") if response is not None else None
    if not value:
        return None
    try:
        return min(float(value), cap)
    except ValueError:
        from email.utils import parsedate_to_datetime
        try:
            import time as _time
            return min(max(parsedate_to_datetime(value).timestamp() - _time.time(), 0.0), cap)
        except (TypeError, ValueError):
            return None


def _is_empty_result(data) -> bool:
    """True for a result holding no record/pixel — such results are not cached.

    Caching an empty payload turns a transient/configuration error (wrong URL,
    silent API failure) into a persistent one, since the cache would keep
    serving "0 feature" even after the config is fixed.
    """
    if isinstance(data, gpd.GeoDataFrame):
        return len(data) == 0
    if isinstance(data, (list, tuple)):
        return len(data) == 0
    size = getattr(data, "size", None)
    return isinstance(size, int) and size == 0


class OwsServiceException(Exception):
    """The server answered HTTP 200 with an OGC ExceptionReport instead of a
    feature collection — typically an overloaded server or a too-heavy query.

    Generic (any OGC server can do this, not just one provider). Retriable:
    transient overloads succeed on retry; persistent ones are handled by the
    WFS auto-grid, which splits the offending tile into 4 smaller tiles.
    """


def retry_on_network_error(retries: int | None = None, delay: float | None = None, extra_exceptions: tuple = ()):
    """Exponential-backoff retry decorator for synchronous network calls.

    Retries connection/timeout errors, HTTP 429/5xx responses (honouring
    the ``Retry-After`` header when present) and OGC ExceptionReport payloads
    (HTTP 200 + ``OwsServiceException``); other HTTP errors raise at once.
    ``retries``/``delay`` default to the user settings (``retry_attempts`` /
    ``retry_delay`` in ``geodatacatalog.config.yml``). ``extra_exceptions`` adds
    exception types to retry (e.g. pystac_client APIError).
    """
    import functools

    import requests

    def decorator(func):
        @functools.wraps(func)
        def wrapper(*args, **kwargs):
            st = default_settings()
            attempts = retries if retries is not None else st.retry_attempts
            base_delay = delay if delay is not None else st.retry_delay
            retriable = (
                requests.exceptions.Timeout,
                requests.exceptions.ConnectionError,
                requests.exceptions.ChunkedEncodingError,
                OwsServiceException,
                *extra_exceptions,
            )
            for attempt in range(attempts):
                try:
                    return func(*args, **kwargs)
                except requests.exceptions.HTTPError as e:
                    # Only rate limiting and transient server errors are retried;
                    # a 4xx client error would fail identically on every attempt.
                    status = getattr(getattr(e, "response", None), "status_code", None)
                    if status not in _RETRYABLE_STATUS:
                        raise
                    if attempt < attempts - 1:
                        wait = _retry_after_seconds(e.response) or base_delay * (2 ** attempt)
                        log.warning(f"HTTP {status} (attempt {attempt+1}/{attempts}), retry in {wait:.1f}s")
                        time.sleep(wait)
                    else:
                        raise RuntimeError(f"Failed after {attempts} attempts: {e}") from e
                except retriable as e:
                    if attempt < attempts - 1:
                        wait = base_delay * (2 ** attempt)
                        log.warning(f"{type(e).__name__} (attempt {attempt+1}/{attempts}), retry in {wait}s")
                        time.sleep(wait)
                    else:
                        raise RuntimeError(f"Failed after {attempts} attempts: {e}") from e
                except Exception:
                    raise
        return wrapper
    return decorator


class LayerKind(str, Enum):
    VECTOR = "vector"       # → GeoDataFrame
    RASTER = "raster"       # → xarray.DataArray ou Dataset
    STAC_ITEMS = "stac_items"  # → list[pystac.Item]


class LayerStatus(str, Enum):
    """Outcome of one layer fetch — lets the caller tell apart a source that
    genuinely has no data from one that is down, misconfigured or timed out."""
    OK = "ok"               # data fetched (or cache hit)
    OK_WARNING = "ok_warning"  # data fetched, with a non-fatal warning
    EMPTY = "empty"         # source reachable, but no data in the AOI/window
    NETWORK = "network"     # connection error, HTTP 429/5xx, OGC ExceptionReport
    TIMEOUT = "timeout"     # the provider exceeded the deadline
    PARSE = "parse"         # the response could not be parsed
    CONFIG = "config"       # bad layer configuration or request (LayerConfigError)
    INVALID = "invalid"     # any other failure (unexpected/invalid response)


class LayerConfigError(Exception):
    """A layer is misconfigured (bad typename/collection, missing parameter,
    invalid request). Classified as ``LayerStatus.CONFIG`` in results.errors."""


@dataclass
class LayerError:
    """Typed failure of one layer (one polygon) of a fetch.

    ``results.errors`` maps ``layer_id → LayerError`` (single polygon) or
    ``polygon_id → {layer_id → LayerError}`` (multi-polygon).
    """
    status: LayerStatus
    message: str
    layer_id: str | None = None
    polygon_id: Any = None
    request_id: str | None = None
    exception: str | None = None   # exception class name, when one was raised

    def __str__(self) -> str:
        loc = f" polygon={self.polygon_id}" if self.polygon_id is not None else ""
        rid = f" req={self.request_id}" if self.request_id else ""
        return f"[{self.status.value}]{loc}{rid} {self.message}"


def classify_exception(exc: BaseException) -> LayerStatus:
    """Map an exception raised during a layer fetch to a :class:`LayerStatus`."""
    import asyncio
    import json as _json
    import xml.etree.ElementTree as _et

    if isinstance(exc, LayerConfigError):
        return LayerStatus.CONFIG
    if isinstance(exc, (asyncio.TimeoutError, TimeoutError)):
        return LayerStatus.TIMEOUT
    try:
        import requests as _requests
        if isinstance(exc, _requests.exceptions.Timeout):
            return LayerStatus.TIMEOUT
        if isinstance(exc, _requests.exceptions.ConnectionError):
            return LayerStatus.NETWORK
        if isinstance(exc, _requests.exceptions.HTTPError):
            code = getattr(getattr(exc, "response", None), "status_code", None)
            return LayerStatus.NETWORK if (code in _RETRYABLE_STATUS or (code or 0) >= 500) else LayerStatus.INVALID
    except ImportError:
        pass
    try:
        import aiohttp as _aiohttp
        if isinstance(exc, _aiohttp.ServerTimeoutError):
            return LayerStatus.TIMEOUT
        if isinstance(exc, _aiohttp.ClientConnectionError):
            return LayerStatus.NETWORK
        if isinstance(exc, _aiohttp.ClientResponseError):
            return LayerStatus.NETWORK if (exc.status in _RETRYABLE_STATUS or exc.status >= 500) else LayerStatus.INVALID
    except ImportError:
        pass
    if isinstance(exc, OwsServiceException):
        # HTTP 200 + OGC ExceptionReport: server overload or too-heavy query.
        return LayerStatus.NETWORK
    if isinstance(exc, (_json.JSONDecodeError, _et.ParseError, KeyError, UnicodeDecodeError)):
        return LayerStatus.PARSE
    try:
        import shapely.errors as _shapely_errors
        if isinstance(exc, _shapely_errors.ShapelyError):
            return LayerStatus.PARSE
    except ImportError:
        pass
    return LayerStatus.INVALID


#: Cache fields for raster layers — resolution and zoom change the output pixels.
RASTER_CACHE_FIELDS = frozenset({"bbox", "crs", "resolution", "zoom"})


@dataclass
class LayerResult:
    layer_id: str
    kind: LayerKind
    data: gpd.GeoDataFrame | xr.DataArray | xr.Dataset | list
    crs: str
    bbox: tuple[float, float, float, float]
    source_url: str
    cached: bool = False
    cloud_coverage: float | None = None   # % nuages dans l'AOI (STAC SCL)
    image_coverage: float | None = None   # % de l'AOI couvert par l'image
    status: LayerStatus = LayerStatus.OK
    warnings: list[str] = field(default_factory=list)

    def to_file(self, path: str | Path):
        path = Path(path)
        if self.kind == LayerKind.STAC_ITEMS:
            raise NotImplementedError("STAC items must be loaded via odc.stac.load before export")
        if self.kind == LayerKind.VECTOR:
            assert isinstance(self.data, gpd.GeoDataFrame)
            suffix = path.suffix or ".gpkg"
            self.data.to_file(path.with_suffix(suffix), driver="GPKG")
        elif isinstance(self.data, xr.DataArray):
            _export_dataarray_to_raster(self.data, path.with_suffix(".tif"))
        else:
            assert isinstance(self.data, xr.Dataset)
            _export_dataset_to_raster(self.data, path.with_suffix(".tif"))
        log.info(f"[{self.layer_id}] → {path}")


class BaseLayer(ABC):
    #: Set to False on layers whose results must not be disk-cached
    #: (local files, dynamic plugins, ...).
    cacheable: bool = True

    #: GeoRequest fields that actually change this layer's output. Only those
    #: enter the cache key, so e.g. a WFS layer is not re-cached when the
    #: request ``datetime`` changes. ``None`` means "all fields" (used by
    #: layers whose behaviour is only known at runtime, e.g. plugins/STAC).
    #: Include ``"aoi"`` when the layer sends the AOI *geometry* to the server
    #: (spatial filter, item selection): its result then differs between two
    #: masks sharing the same bbox, so the cache key must separate them.
    #: Layers that only send a bbox are clipped after the cache write and must
    #: NOT include it, so masks over the same bbox share one entry.
    cache_fields: frozenset[str] | None = frozenset({"bbox", "crs", "max_features"})

    def __init__(self, layer_id: str, url: str, settings: Settings | None = None, **kwargs):
        self.layer_id = layer_id
        self.url = url
        self.timeout: int = int(kwargs.get('timeout', 60))
        self.kwargs = kwargs
        #: Per-layer request defaults (``defaultRequest`` in catalog.yml): a
        #: ``{bbox, datetime, crs, resolution, bands, …}`` mapping merged into any
        #: incoming GeoRequest. Lets a catalog group several "sample" layers with
        #: their own AOI/date and fetch them all in one ``catalog.fetch()``.
        self.default_request: dict = dict(kwargs.get("default_request") or {})
        #: Free-form labels (``tags:`` in catalog.yml) used to select layers by
        #: group from the CLI (``geodatacatalog fetch --tag <tag>``).
        self.tags: list[str] = list(kwargs.get("tags") or [])
        #: Export format override for this layer (``exportFormat: nc``), when the
        #: output is not a plain GeoTIFF (e.g. a multi-step NetCDF time series).
        self.export_format: str | None = kwargs.get("export_format")
        # Wired to the catalog's settings when the layer joins a GeoDataCatalog.
        self.settings: Settings = settings if settings is not None else default_settings()

    #: GeoRequest fields a layer is allowed to override through ``defaultRequest``.
    _DEFAULT_REQUEST_FIELDS = frozenset({
        "bbox", "datetime", "crs", "resolution", "bands", "max_features",
        "zoom", "sort_by", "cloud_cover",
    })

    def effective_request(self, request):
        """``request`` with this layer's ``defaultRequest`` overlays applied.

        Layer defaults are **fallbacks**: a field the caller explicitly asked
        for (``GeoRequest.explicit``, inferred from the values actually given)
        is never overridden — e.g. ``fetch --bbox …`` beats a layer's pinned
        bbox. Fields left at their defaults take the layer's value (that is how
        a sample catalog pins its own AOI/date while a single ``fetch`` runs).
        ``bbox`` is normalised to a tuple of floats. Unknown keys are ignored.
        """
        defaults = getattr(self, "default_request", None)
        if not defaults or request is None:
            return request
        import dataclasses
        explicit = getattr(request, "explicit", None) or frozenset()
        overrides = {}
        for key, value in defaults.items():
            key = str(key)
            key = "".join("_" + c.lower() if c.isupper() else c for c in key).lstrip("_")
            if key not in self._DEFAULT_REQUEST_FIELDS or value is None:
                continue
            if key in explicit:
                continue
            if key == "bbox":
                value = tuple(float(v) for v in value)
            elif key == "resolution" and value == "native":
                value = 0  # 0 = keep the source's native pixel size (None would
                #            be re-derived from the bbox by GeoRequest)
            overrides[key] = value
        return dataclasses.replace(request, **overrides) if overrides else request

    def _report_progress(self, fetched: int, total: int | None = None,
                         unit: str | None = None) -> None:
        """Update this layer's live progress bar (one per layer, refreshed in
        place on a TTY; no-op otherwise). Every provider calls this from its
        download loops — WFS pages, REST pages, XYZ/WMTS tiles, STAC assets… —
        so parallel fetches show one growing counter per layer. ``total`` may
        be ``None`` when the server does not advertise it (the bar then shows
        only the absolute count + rate); ``unit`` labels the counter."""
        from . import progress as _progress
        _progress.update(self.layer_id, fetched, total, unit=unit)

    def _close_progress(self, fetched: int | None = None, total: int | None = None,
                        unit: str | None = None) -> None:
        """Mark this layer's progress bar as finished."""
        from . import progress as _progress
        _progress.close(self.layer_id, fetched, total, unit=unit)

    @property
    @abstractmethod
    def kind(self) -> LayerKind: ...

    async def fetch_async(
        self,
        request: GeoRequest,
        cache: diskcache.Cache,
        session,
        parallel: bool = True,
    ) -> LayerResult:
        """Template method: cache check → _fetch_sync (inline or executor) → cache save.

        Caching is handled entirely here: subclasses only implement
        ``_fetch_sync(request)`` and never touch the cache. A stale cache entry
        (missing GeoTIFF, corrupted payload) is evicted and the data is fetched
        again instead of raising.
        """
        key = self._cache_key(request)
        if self.cacheable and key in cache:
            try:
                result = self._cache_load(key, cache, request)
                log.info(f"[{self.layer_id}] Cache hit ({type(self).__name__.replace('Layer', '')})")
                return result
            except Exception as e:
                log.warning(f"[{self.layer_id}] Stale cache entry ({e}) — refetching")
                try:
                    del cache[key]
                except KeyError:
                    pass

        domain = urlparse(self.url).netloc or self.url
        kind_label = type(self).__name__.replace("Layer", "")
        log.info(f"[{self.layer_id}] \U0001f310 requesting {domain} ({kind_label}) …")
        t0 = time.monotonic()
        # Create this layer's bar before the (blocking) request, so a provider
        # that does not report per-chunk counts still shows a live spinner
        # instead of nothing while it works (WCS, single-granule plugins…).
        self._report_progress(0, unit="item")
        try:
            if parallel:
                loop = asyncio.get_running_loop()
                # Copy the context: run_in_executor does not, and the provider
                # logs from that thread must still carry the fetch's request_id
                # (ContextVar set by GeoDataCatalog.fetch_async).
                ctx = contextvars.copy_context()
                data = await loop.run_in_executor(None, ctx.run, self._fetch_sync, request)
            else:
                data = self._fetch_sync(request)
        finally:
            self._close_progress()
        log.info(f"[{self.layer_id}] ✓ {domain} responded in {time.monotonic() - t0:.1f}s")

        if self.kind == LayerKind.RASTER and getattr(request, "resolution_auto", False):
            log.warning(
                f"[{self.layer_id}] raster fetched at the automatic resolution "
                f"{request.resolution:.2f} m/px derived from the bbox — pass an "
                f"explicit resolution= for reproducible scientific output"
            )

        # A static legend declared in catalog.yml applies to every provider that
        # did not attach its own (WCS, single-granule plugins, HDF…). The legend
        # is then exported as a GDAL RAT next to the pixels.
        legend = getattr(getattr(self, "product", None), "legend", None)
        if legend:
            data = _attach_legend(data, legend)

        if self.cacheable and not getattr(cache, '_is_noop', False):
            if _is_empty_result(data):
                log.info(f"[{self.layer_id}] empty result — not cached")
            else:
                self._cache_save(data, key, cache)
        status = LayerStatus.EMPTY if _is_empty_result(data) else LayerStatus.OK
        return LayerResult(self.layer_id, self._infer_kind(data), data,
                           request.crs, request.bbox, self.url, status=status)

    def _infer_kind(self, data) -> LayerKind:
        """Kind of the fetched data — static by default, overridable for
        layers whose output type is only known at runtime (plugins)."""
        return self.kind

    def _fetch_sync(self, request: GeoRequest):
        raise NotImplementedError(
            f"{type(self).__name__} must implement _fetch_sync or override fetch_async"
        )

    def _cache_load(self, key: str, cache, request: GeoRequest) -> LayerResult:
        """Rebuild data from a self-describing cache entry.

        Entries carry their own kind, so layers whose output type is only
        known at runtime (plugins) are cached like any other layer. Any
        malformed entry raises and is evicted by ``fetch_async``.
        """
        entry = cache[key]
        kind = LayerKind(entry["kind"])

        if kind == LayerKind.RASTER:
            # The entry stores the GeoTIFF file name; resolve it against the
            # cache directory so entries survive cwd changes and dir moves.
            # Read eagerly and close the file: a lazily-opened (rasterio-backed)
            # DataArray keeps a GDAL dataset alive, whose __del__ raises during
            # interpreter finalisation ("Error in sys.excepthook").
            data = xr.open_dataarray(Path(cache.directory) / entry["file"])
            try:
                data = data.load()
            finally:
                data.close()
            # Cached GeoTIFFs don't carry the legend attribute (a RAT is not
            # surfaced by rioxarray), so restore it from the entry or config.
            legend = entry.get("legend") or getattr(
                getattr(self, "product", None), "legend", None)
            if legend:
                data = _attach_legend(data, legend)
        elif kind == LayerKind.STAC_ITEMS:
            import pystac
            data = [pystac.Item.from_dict(d) for d in entry["items"]]
        else:
            features = entry["features"]
            if not features:
                data = gpd.GeoDataFrame(geometry=gpd.GeoSeries([], dtype="geometry"), crs="EPSG:4326")
            else:
                data = gpd.GeoDataFrame.from_features(features, crs="EPSG:4326")
            if request.crs != "EPSG:4326":
                data = data.to_crs(request.crs)
        return LayerResult(self.layer_id, kind, data, request.crs, request.bbox, self.url, cached=True)

    def _cache_save(self, data, key: str, cache) -> None:
        ttl = getattr(self.settings, "cache_ttl", None)
        kind = self._infer_kind(data)

        if kind == LayerKind.RASTER:
            cache_path = Path(cache.directory) / f"{key}.tif"
            # Write to a temporary .tif then rename atomically: two parallel
            # fetches of the same key (multi-polygon mode) must never leave a
            # half-written GeoTIFF, and readers must never see one. The tmp
            # name keeps the .tif suffix so rasterio infers the GTiff driver.
            fd, tmp_name = tempfile.mkstemp(
                dir=cache.directory, prefix=f"{key}.", suffix=".tmp.tif")
            os.close(fd)
            tmp_path = Path(tmp_name)
            try:
                if isinstance(data, xr.Dataset):
                    _export_dataset_to_raster(data, tmp_path)
                else:
                    data.rio.to_raster(tmp_path, driver="GTiff")
                os.replace(tmp_path, cache_path)
            except BaseException:
                tmp_path.unlink(missing_ok=True)
                raise
            entry = {"kind": kind.value, "file": cache_path.name}
            if data.attrs.get("legend"):
                # Keep runtime-derived legends (CF flags, STAC classes) across
                # cache hits, so a cached layer still exports its RAT.
                entry["legend"] = data.attrs["legend"]
        elif kind == LayerKind.STAC_ITEMS:
            entry = {"kind": kind.value, "items": [item.to_dict() for item in data]}
        else:
            features = _gdf_to_geojson_features(data.to_crs("EPSG:4326"))
            entry = {"kind": kind.value, "features": features}
        cache.set(key, entry, expire=ttl)

    def _config_fingerprint(self) -> str:
        """Stable hash of the layer configuration (url, product, params, …).

        Part of the cache key: editing ``catalog.yml`` (typename, layer_name,
        legend, band_mapping…) must invalidate cached results instead of
        serving stale data until the TTL expires. Secret-looking values
        (tokens, passwords, auth headers) are redacted before hashing so they
        never land in the on-disk cache key.
        """
        import hashlib
        import json

        payload = {"url": self.url, "layer_id": self.layer_id}
        for key, value in vars(self).items():
            if key.startswith("_") or key in ("kwargs", "settings", "layer_id", "url"):
                continue
            payload[key] = value
        clean = _redact_secrets(payload)
        blob = json.dumps(clean, sort_keys=True, default=str).encode()
        return hashlib.sha256(blob).hexdigest()[:12]

    def _cache_key(self, request: GeoRequest) -> str:
        return (
            f"{self.layer_id}:{self._config_fingerprint()}:"
            f"{request.cache_key(self.layer_id, fields=self.cache_fields)}"
        )

    def __repr__(self):
        from types import SimpleNamespace
        lines = [f"{type(self).__name__}"]
        lines.append(f"  layer_id : {self.layer_id!r}")
        lines.append(f"  url      : {self.url!r}")
        for k, v in self.__dict__.items():
            if k.startswith("_") or k in ("kwargs", "layer_id", "url"):
                continue
            if isinstance(v, SimpleNamespace):
                attrs = {sk: sv for sk, sv in vars(v).items()
                         if sv is not None and sv != {} and sv != []}
                if attrs:
                    lines.append(f"  {k}:")
                    for sk, sv in attrs.items():
                        lines.append(f"    {sk} : {sv!r}")
            elif v is not None and v != {} and v != []:
                lines.append(f"  {k} : {v!r}")
        return "\n".join(lines)
