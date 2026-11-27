"""WFS provider → GeoDataFrame (owslib)."""
from __future__ import annotations

import io
import logging
import re
import threading
from concurrent.futures import ThreadPoolExecutor

import geopandas as gpd
import pandas as pd

from ..base import BaseLayer, LayerKind, OwsServiceException, retry_on_network_error
from ..request import GeoRequest

log = logging.getLogger(__name__)

#: ``numberMatched`` (WFS 2.0) / ``numberOfFeatures`` (WFS 1.x) in the
#: FeatureCollection header — the total result count *before* paging caps.
_NUMBER_MATCHED_RES = (
    re.compile(rb'numberMatched="(\d+)"'),
    re.compile(rb'numberOfFeatures="(\d+)"'),
)

#: Candidate column names for de-duplicating features that straddle a tile
#: border (a WFS bbox query returns every feature *intersecting* the bbox).
_ID_COLUMN_CANDIDATES = ("gml_id", "id", "fid", "cleabs", "id_parcel", "cle_abs")

#: Process-wide cap on *concurrent* WFS HTTP requests, shared by every
#: WFSLayer. The catalog already fetches several layers in parallel, and the
#: auto-grid fetches tiles in parallel inside a layer — without this
#: semaphore those two levels would multiply into an unbounded number of
#: simultaneous GetFeature calls (which servers like data.geopf.fr answer
#: with truncated/empty pages). Size: ``2 × settings.max_workers``.
_WFS_HTTP_SEM: threading.Semaphore | None = None
_WFS_HTTP_SEM_LOCK = threading.Lock()


def _wfs_http_semaphore() -> threading.Semaphore:
    global _WFS_HTTP_SEM
    if _WFS_HTTP_SEM is None:
        with _WFS_HTTP_SEM_LOCK:
            if _WFS_HTTP_SEM is None:
                _WFS_HTTP_SEM = threading.Semaphore(max(1, 2 * _max_workers_setting()))
    return _WFS_HTTP_SEM


def _number_matched(payload: bytes) -> int | None:
    """Extract the total matched-feature count from a GetFeature response."""
    head = payload[:8192]
    for rx in _NUMBER_MATCHED_RES:
        m = rx.search(head)
        if m:
            return int(m.group(1))
    return None


#: OGC exception markers in a GetFeature response that arrived with HTTP 200
#: (overloaded server, query too heavy, ...). Provider-agnostic: any WFS/WCS
#: server can answer this way instead of a FeatureCollection.
# NB: ``(?:\s[^>]*)?`` after the tag name prevents ``ServiceException`` from
# matching inside ``ServiceExceptionReport``.
_OGC_EXCEPTION_RES = (
    re.compile(rb"<(?:[\w.-]+:)?ExceptionReport(?:\s[^>]*)?>", re.IGNORECASE),
    re.compile(rb"<(?:[\w.-]+:)?ServiceException(?:\s[^>]*)?>", re.IGNORECASE),
)
_EXCEPTION_TEXT_RE = re.compile(
    rb"<(?:[\w.-]+:)?(?:ExceptionText|exceptionText)(?:\s[^>]*)?>(.*?)</(?:[\w.-]+:)?(?:ExceptionText|exceptionText)\s*>",
    re.IGNORECASE | re.DOTALL,
)
_SERVICE_EXCEPTION_BODY_RE = re.compile(
    rb"<(?:[\w.-]+:)?ServiceException(?:\s[^>]*)?>(.*?)</(?:[\w.-]+:)?ServiceException\s*>",
    re.IGNORECASE | re.DOTALL,
)


def _ows_exception_text(payload: bytes) -> str | None:
    """Return the OGC exception message if ``payload`` is an ExceptionReport, else None."""
    head = payload[:16384]
    if not any(rx.search(head) for rx in _OGC_EXCEPTION_RES):
        return None
    m = _EXCEPTION_TEXT_RE.search(head) or _SERVICE_EXCEPTION_BODY_RE.search(head)
    text = m.group(1).decode("utf-8", "replace").strip() if m else ""
    return text or "OGC ExceptionReport (no exception text)"


class WFSLayer(BaseLayer):
    """
    OGC WFS service accessed through owslib.
    Native CRS auto-detected from GetCapabilities, automatic pagination.

    Pagination is driven by the server's own ``numberMatched`` count, so a
    server-side page cap (e.g. the Géoplateforme's 5 000-feature ceiling)
    can no longer truncate a result silently: pages keep being fetched until
    ``numberMatched`` is reached. When the matched count exceeds
    ``grid_max_features``, the bbox is automatically split into an adaptive
    2×2 grid (recursively, up to ``grid_max_depth``) and the tiles are fetched
    in parallel, merged and de-duplicated — no manual tiling needed.

    Example::
        WFSLayer(
            layer_id="communes",
            url="https://data.geopf.fr/wfs/ows",
            typename="ADMINEXPRESS-COG.LATEST:commune",
        )
        WFSLayer(
            layer_id="failles_brgm",
            url="http://mapsref.brgm.fr/wxs/1GG/BRGM_1M_INSPIRE_geolUnits_geolFaults",
            typename="gmlsp:GE_GeologicFault_BRGM_EN_1M_Surface",
        )

    Extra keyword arguments:
        page_size: features requested per GetFeature page (default 5000).
        auto_grid: split the bbox into an adaptive grid when the matched
            feature count exceeds ``grid_max_features`` (default True).
        grid_max_features: matched-count threshold that triggers the grid
            (default 20000).
        grid_max_depth: maximum 2×2 recursion depth of the grid
            (default 4 → up to 256 tiles).
        grid_workers: thread-pool size for fetching tiles (default:
            ``2 × settings.max_workers``, capped at 8).

    All GetFeature HTTP calls (paging, count peeks and grid tiles alike) go
    through a process-wide semaphore sized ``2 × settings.max_workers``, so
    the layer-level parallelism of ``catalog.fetch`` and the tile-level
    parallelism of the grid can never multiply into an unbounded number of
    concurrent requests against the server.
    """

    kind = LayerKind.VECTOR

    def __init__(self, layer_id, url, typename, version="2.0.0",
                 page_size=5000, auto_grid=True, grid_max_features=20000,
                 grid_max_depth=4, grid_workers=None, **kwargs):
        from types import SimpleNamespace
        super().__init__(layer_id, url, **kwargs)
        self.product = SimpleNamespace(
            typename=typename,
            version=version,
            page_size=page_size,
        )
        self.auto_grid = auto_grid
        self.grid_max_features = grid_max_features
        self.grid_max_depth = grid_max_depth
        self.grid_workers = grid_workers
        self._wfs_instance = None
        self._wfs_lock = threading.Lock()

    @retry_on_network_error()
    def _get_wfs(self):
        if self._wfs_instance is None:
            with self._wfs_lock:
                if self._wfs_instance is None:
                    from owslib.wfs import WebFeatureService
                    self._wfs_instance = WebFeatureService(
                        url=self.url, version=self.product.version, timeout=self.timeout
                    )
        return self._wfs_instance

    # ------------------------------------------------------------------
    # paging / gridding internals
    # ------------------------------------------------------------------

    def _get_page(self, wfs, bbox_proj, layer_crs, startindex):
        """One GetFeature page → (GeoDataFrame, numberMatched|None)."""
        with _wfs_http_semaphore():  # bound total concurrent WFS HTTP requests
            response = wfs.getfeature(
                typename=self.product.typename,
                bbox=bbox_proj,
                srsname=layer_crs,
                startindex=startindex,
                maxfeatures=self.product.page_size,
            )
            payload = response.read()
        matched = _number_matched(payload)
        if matched is None:
            # HTTP 200 but not a FeatureCollection: if it is an OGC
            # ExceptionReport, raise a retriable, grid-splittable error
            # instead of letting gpd.read_file() fail with an opaque
            # DataSourceError.
            exc = _ows_exception_text(payload)
            if exc is not None:
                raise OwsServiceException(exc)
        gdf_page = gpd.read_file(io.BytesIO(payload))
        if not gdf_page.empty and gdf_page.crs is None:
            gdf_page = gdf_page.set_crs(layer_crs)
        return gdf_page, matched

    def _peek_count(self, wfs, bbox_proj, layer_crs) -> int | None:
        """Cheap GetFeature(count=1) to learn the total matched feature count."""
        try:
            with _wfs_http_semaphore():
                response = wfs.getfeature(
                    typename=self.product.typename,
                    bbox=bbox_proj,
                    srsname=layer_crs,
                    startindex=0,
                    maxfeatures=1,
                )
                payload = response.read()
            matched = _number_matched(payload)
            if matched is not None:
                log.info(f"[{self.layer_id}] count peek: {matched:,} features matched in this bbox")
            return matched
        except Exception as e:  # noqa: BLE001 — a failed count must not kill the fetch
            log.warning(f"[{self.layer_id}] count peek failed ({e}) — paging without numberMatched")
            return None

    @retry_on_network_error()
    def _paginate(self, wfs, bbox_proj, layer_crs, request, matched_hint=None, report=True):
        """Fetch every page of one bbox (retried on its own, so one flaky
        grid tile never re-triggers the fetch of all the other tiles).

        The loop stops when a page is empty, when ``numberMatched`` is reached,
        or at ``request.max_features``. A partial page only means "end of
        result" when the server did not advertise ``numberMatched`` — many
        servers (e.g. data.geopf.fr) cap every page at 5 000 features no matter
        what ``maxfeatures`` asks for, and a partial page is then *not* the end.

        ``report=False`` silences the per-page progress reporting (used for
        grid tiles, which report a cumulative counter from ``_fetch_grid``).
        """
        all_gdfs, startindex = [], 0
        matched = matched_hint
        last_pct, last_bucket = 0.0, -1
        while True:
            gdf_page, page_matched = self._get_page(wfs, bbox_proj, layer_crs, startindex)
            if page_matched is not None:
                matched = page_matched
            if gdf_page.empty:
                break
            all_gdfs.append(gdf_page)
            startindex += len(gdf_page)
            page_no = len(all_gdfs)
            if report:
                # Live bar (TTY) always shows the absolute counter; INFO logs
                # are milestones only — every 10% when the total is known,
                # every 100k features otherwise — so parallel layers never
                # spam one line per page.
                self._report_progress(startindex, matched)
                if matched is not None:
                    pct = 100.0 * startindex / matched
                    log.debug(
                        f"[{self.layer_id}] WFS page {page_no}: +{len(gdf_page):,} → "
                        f"{startindex:,}/{matched:,} ({pct:.0f}%)"
                    )
                    if pct - last_pct >= 10.0 or startindex >= matched:
                        last_pct = pct
                        log.info(f"[{self.layer_id}] WFS progress: {startindex:,}/{matched:,} features ({pct:.0f}%)")
                else:
                    log.debug(
                        f"[{self.layer_id}] WFS page {page_no}: +{len(gdf_page):,} → "
                        f"{startindex:,} fetched (total unknown)"
                    )
                    bucket = startindex // 100_000
                    if bucket > last_bucket:
                        last_bucket = bucket
                        log.info(f"[{self.layer_id}] WFS progress: {startindex:,} features fetched (total unknown)")
            if request.on_progress is not None:
                try:
                    request.on_progress(self.layer_id, startindex, matched)
                except Exception:  # a broken progress callback must never break a fetch
                    pass
            if matched is not None:
                if startindex >= matched:
                    break
            elif len(gdf_page) < self.product.page_size:
                # legacy servers without numberMatched: a partial page is the end
                break
            if request.max_features and startindex >= request.max_features:
                # Hard network cap: stop paginating instead of walking every
                # page of a huge layer (some WFS expose thousands of pages).
                log.warning(
                    f"[{self.layer_id}] stopped pagination at {startindex:,} features "
                    f"(max_features={request.max_features:,})"
                )
                break
        if not all_gdfs:
            return gpd.GeoDataFrame(geometry=[], crs=layer_crs)
        gdf = pd.concat(all_gdfs, ignore_index=True)
        if gdf.crs is None:
            gdf = gdf.set_crs(layer_crs)
        return gdf

    def _dedupe(self, gdf: gpd.GeoDataFrame) -> gpd.GeoDataFrame:
        """Drop features returned twice because they straddle a tile border."""
        if gdf.empty:
            return gdf
        id_col = next(
            (c for c in gdf.columns if str(c).lower() in _ID_COLUMN_CANDIDATES), None
        )
        before = len(gdf)
        if id_col is not None:
            gdf = gdf.drop_duplicates(subset=[id_col], keep="first")
        else:
            gdf = gdf[~gdf.geometry.to_wkb().duplicated()]
        removed = before - len(gdf)
        if removed:
            log.info(f"[{self.layer_id}] grid merge: dropped {removed:,} border duplicates")
        return gdf.reset_index(drop=True)

    def _fetch_grid(self, wfs, bbox_proj, layer_crs, request, depth=0) -> gpd.GeoDataFrame:
        """Adaptive 2×2 recursive tiling of ``bbox_proj``.

        A tile is split while its matched count exceeds ``grid_max_features``
        or while the server refuses it with an OGC ExceptionReport
        (``OwsServiceException``), and always while ``depth < grid_max_depth``;
        leaves are fetched with normal pagination. Tiles are fetched in parallel.
        """
        matched = self._peek_count(wfs, bbox_proj, layer_crs)
        if (
            matched is None
            or matched <= self.grid_max_features
            or depth >= self.grid_max_depth
        ):
            if depth > 0 and matched is not None and matched > self.grid_max_features:
                log.warning(
                    f"[{self.layer_id}] tile still has {matched:,} features at max grid "
                    f"depth {self.grid_max_depth} — fetching it whole (paged)"
                )
            try:
                return self._paginate(
                    wfs, bbox_proj, layer_crs, request, matched_hint=matched,
                    report=depth == 0,  # grid tiles report a cumulative counter instead
                )
            except OwsServiceException as e:
                # The server refused this tile even after the retries inside
                # _paginate (HTTP 200 + ExceptionReport). If we can still go
                # deeper, split into 4 smaller tiles and try again; otherwise
                # give up on this tile with the original error.
                if depth >= self.grid_max_depth:
                    raise
                log.warning(
                    f"[{self.layer_id}] server returned an OGC exception for this tile "
                    f"at grid depth {depth} ({e}) — splitting into 4 smaller tiles"
                )
        else:
            log.info(
                f"[{self.layer_id}] auto-grid depth {depth}: {matched:,} features in bbox → "
                f"4 tiles of ~{matched // 4:,}"
            )
        x0, y0, x1, y1 = bbox_proj
        xm, ym = (x0 + x1) / 2, (y0 + y1) / 2
        sub_boxes = [
            (x0, y0, xm, ym), (xm, y0, x1, ym),
            (x0, ym, xm, y1), (xm, ym, x1, y1),
        ]
        workers = self.grid_workers or max(1, min(8, 2 * _max_workers_setting()))
        done = [0]  # cumulative feature count across tiles, for the progress bar

        def _tile(b):
            gdf = self._fetch_grid(wfs, b, layer_crs, request, depth + 1)
            done[0] += len(gdf)
            self._report_progress(done[0], matched)
            return gdf

        with ThreadPoolExecutor(max_workers=workers) as ex:
            parts = list(ex.map(_tile, sub_boxes))
        gdf = pd.concat(parts, ignore_index=True)
        return self._dedupe(gdf)

    def _fetch_sync(self, request: GeoRequest) -> gpd.GeoDataFrame:
        from pyproj import Transformer

        wfs = self._get_wfs()
        if self.product.typename not in wfs.contents:
            available = list(wfs.contents)
            raise ValueError(
                f"[{self.layer_id}] typename '{self.product.typename}' not found "
                f"in the WFS capabilities ({self.url}). "
                f"Available layers: {available}"
            )
        layer_crs = wfs.contents[self.product.typename].crsOptions[0].getcode()

        log.info(
            f"[{self.layer_id}] WFS GetFeature '{self.product.typename}' "
            f"bbox={tuple(round(float(v), 1) for v in request.bbox)} → srs={layer_crs}, "
            f"page_size={self.product.page_size:,}, auto_grid={self.auto_grid}"
        )
        assert request.bbox is not None
        if layer_crs.upper() not in ("EPSG:4326", "CRS:84"):
            t = Transformer.from_crs("EPSG:4326", layer_crs, always_xy=True)
            x0, y0 = t.transform(request.bbox[0], request.bbox[1])
            x1, y1 = t.transform(request.bbox[2], request.bbox[3])
            bbox_proj = [x0, y0, x1, y1]
        else:
            bbox_proj = list(request.bbox)

        if self.auto_grid:
            gdf = self._fetch_grid(wfs, bbox_proj, layer_crs, request, depth=0)
        else:
            gdf = self._paginate(wfs, bbox_proj, layer_crs, request)

        # When bbox was skipped (typename not in caps), clip spatially now.
        if bbox_proj is None and request.bbox is not None:
            from shapely.geometry import box
            bbox_wgs84 = box(*request.bbox)
            gdf_wgs84 = gdf.to_crs("EPSG:4326")
            gdf = gdf[gdf_wgs84.intersects(bbox_wgs84)].reset_index(drop=True)
            log.info(f"[{self.layer_id}] Post-fetch spatial filter: {len(gdf)} features in bbox")
        if request.crs and gdf.crs.to_epsg() != int(request.crs.split(":")[-1]):
            gdf = gdf.to_crs(request.crs)
        # Exact cap + explicit flag: a capped result must never look complete.
        truncated = bool(request.max_features and len(gdf) > request.max_features)
        if truncated:
            log.warning(
                f"[{self.layer_id}] {len(gdf):,} features retrieved, truncated to "
                f"max_features={request.max_features:,} — NOT the full extent"
            )
            gdf = gdf.iloc[: request.max_features].reset_index(drop=True)
        log.info(f"[{self.layer_id}] WFS: {len(gdf)} features")
        self._close_progress(len(gdf))
        if truncated:
            gdf.attrs["truncated"] = True
        return gdf


def _max_workers_setting() -> int:
    from ..settings import default_settings
    try:
        return int(default_settings().max_workers)
    except Exception:  # noqa: BLE001 — settings must never break a fetch
        return 4
