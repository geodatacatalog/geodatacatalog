"""GeoDataCatalog — multi-provider catalogue with caching and parallel fetch."""
from __future__ import annotations

import asyncio
import difflib
import logging
from pathlib import Path

import diskcache
import pandas as pd
import xarray as xr

from . import progress as _progress
from .asyncutil import REQUEST_ID, install_request_id_filter, new_request_id, run_sync
from .base import BaseLayer, LayerError, LayerKind, classify_exception
from .request import GeoRequest
from .results import CatalogResults, _clip_to_aoi, _make_sub_request
from .settings import Settings

log = logging.getLogger(__name__)

#: Attributes on ``layer.product`` that carry the provider's own layer name.
_PRODUCT_SELECTOR_ATTRS = ("typename", "collection", "layer_name", "coverage_id", "product_type")

#: Columns of the :meth:`Catalog.info` frame.
_INFO_COLUMNS = ("layer_id", "provider", "product", "type", "kind", "url", "description")


def _layer_ref_variants(value: str) -> set[str]:
    """Normalise a layer reference: casefold, strip, and drop ``ns:``/``provider__`` prefixes."""
    v = str(value).strip().casefold()
    return {v, v.split(":")[-1], v.split("__")[-1]}


class _NullCache:
    """No-op cache — never hits, never writes. Used when no_cache=True."""
    _is_noop = True

    def __contains__(self, key): return False
    def __getitem__(self, key): raise KeyError(key)
    def set(self, key, value, **kwargs): pass
    def get(self, key, default=None): return default


class _FakeBool:
    """Mimics a Checkbox widget (fallback when ipywidgets is unavailable)."""
    def __init__(self, value: bool):
        self.value = value


class LayerSelection:
    """Result of :meth:`GeoDataCatalog.select_layers`.

    Tick the layers in the Jupyter widget, then call ``.get()`` to retrieve
    the list of selected layer ids.
    """

    def __init__(self, checkboxes: dict):
        self._checkboxes = checkboxes

    def get(self) -> list[str]:
        return [lid for lid, cb in self._checkboxes.items() if cb.value]

    def __repr__(self) -> str:
        selected = self.get()
        return f"LayerSelection({len(selected)} selected layers): {selected}"


class GeoDataCatalog:
    """Multi-provider catalogue with disk caching and parallel download.

    Layers are usually built from a YAML file via :func:`geodatacatalog.load_catalog`,
    but the catalog can also be assembled programmatically::

        catalog = GeoDataCatalog(
            layers=[
                WFSLayer("communes", "https://data.geopf.fr/wfs/ows",
                         typename="ADMINEXPRESS-COG.LATEST:commune"),
                WMTSLayer("foret", "https://data.geopf.fr/wmts",
                           layer_name="LANDCOVER.FORESTINVENTORY.V2",
                           legend={"#6CBB3C": "Feuillus"}),
                STACLayer("s2", "https://earth-search.aws.element84.com/v1",
                          collection="sentinel-2-l2a", bands=["red","green","blue"],
                          cloud_cover=20, band_mapping={"red":"red","green":"green","blue":"blue"}),
            ],
            cache_dir="./geo_cache",
        )

        aoi = gpd.read_file("zone.gpkg")
        request = GeoRequest(
            aoi_gdf=aoi,
            crs="EPSG:4326",
            resolution=10,
            datetime="2024-06-01/2024-08-31",
        )
        results = catalog.fetch(request)
        # → CatalogResults with .explore(), .export(), .sel(), .load()
    """

    def __init__(
        self,
        layers: list[BaseLayer],
        cache_dir: str | None = None,
        cache_ttl: int | None = None,
        max_workers: int | None = None,
        http_timeout: int | None = None,
        user_agent: str | None = None,
        settings: Settings | None = None,
    ):
        from .settings import load_settings

        # Runtime knobs come from the settings (geodatacatalog.config.yml at
        # the project root by default); explicit constructor args win over it.
        self.settings: Settings = settings if settings is not None else load_settings()
        self.layers: dict[str, BaseLayer] = {l.layer_id: l for l in layers}
        for layer in self.layers.values():
            layer.settings = self.settings
        cache_dir = cache_dir or self.settings.cache_dir
        self.cache = diskcache.Cache(cache_dir, size_limit=self.settings.cache_size_limit)
        self.cache_ttl = cache_ttl if cache_ttl is not None else self.settings.cache_ttl
        self.max_workers = max_workers if max_workers is not None else self.settings.max_workers
        self.http_timeout = http_timeout if http_timeout is not None else self.settings.http_timeout
        self.user_agent = user_agent or self.settings.user_agent
        self._cache_dir = Path(cache_dir)
        self._cache_dir.mkdir(parents=True, exist_ok=True)
        #: Catalog file this instance was loaded from (set by load_catalog).
        self.catalog_path: Path | None = None

    def fetch(
        self,
        request: GeoRequest,
        layers: list[str] | None = None,
        parallel_requests: bool | int = True,
        no_cache: bool = False,
    ) -> "CatalogResults":
        """Synchronous wrapper around :meth:`fetch_async` — safe to call from a
        plain script, from Jupyter, or from code that already runs an event loop
        (see :func:`geodatacatalog.asyncutil.run_sync`).

        Prefer ``await catalog.fetch_async(...)`` from async code.
        """
        return run_sync(self.fetch_async(
            request, layers=layers, parallel_requests=parallel_requests, no_cache=no_cache))

    async def fetch_async(
        self,
        request: GeoRequest,
        layers: list[str] | None = None,
        parallel_requests: bool | int = True,
        no_cache: bool = False,
    ) -> "CatalogResults":
        """Download the requested layers and clip them to the AOI if provided.

        If ``request.aoi_gdf`` contains several polygons, one sub-fetch per
        polygon is launched and the results are merged.

        Args:
            request: The unified :class:`GeoRequest`.
            layers: Layer ids to fetch (default: every layer in the catalog).
            parallel_requests: ``False`` disables asyncio.gather — useful for
                debugging or providers that throttle concurrent connections.
                An int limits the number of concurrent polygons (semaphore).
            no_cache: Bypass the disk cache entirely (no reads, no writes).

        The returned ``CatalogResults`` carries:

        - ``errors``: ``{layer_id → LayerError}`` for failed layers, or
          ``{polygon_id → {layer_id → LayerError}}`` in multi-polygon mode.
          ``LayerError.status`` tells apart EMPTY / NETWORK / TIMEOUT / PARSE /
          CONFIG / INVALID, so "no data" is never confused with "source down".
        - ``statuses``: same shape, ``{layer_id → LayerStatus}`` for every
          layer, including successful and empty ones.
        - ``request_id``: short id shared by every log line of this fetch.
        """
        request_id = new_request_id()
        install_request_id_filter()
        token = REQUEST_ID.set(request_id)
        try:
            return await self._fetch(request, layers=layers,
                                     parallel_requests=parallel_requests,
                                     no_cache=no_cache, request_id=request_id)
        finally:
            REQUEST_ID.reset(token)

    async def _fetch(self, request: GeoRequest, layers: list[str] | None,
                     parallel_requests: bool | int, no_cache: bool,
                     request_id: str) -> "CatalogResults":
        requested = list(self.layers.keys()) if layers is None else layers
        # Accept provider identifiers too (WFS typename, STAC collection, …) and
        # fail early with close matches instead of silently skipping the layer.
        target = [self.resolve_layer_id(lid) for lid in requested]
        cache = _NullCache() if no_cache else self.cache
        if request.aoi_gdf is not None and len(request.aoi_gdf) > 1:
            aoi_4326 = request.aoi_gdf.to_crs("EPSG:4326")
            id_col = next((c for c in aoi_4326.columns if c.lower() in ("id", "fid", "uid", "identifiant")), None)
            sub_requests = [
                _make_sub_request(
                    request, row,
                    row.get("datetime") if "datetime" in aoi_4326.columns else None,
                    polygon_id=row[id_col] if id_col else idx,
                )
                for idx, row in aoi_4326.iterrows()
            ]
            # {polygon_id: {layer_id: LayerError}} — per-polygon failures must not
            # stay silent (a failed polygon degrades to None values, but the
            # typed error records why, per layer).
            errors_per_poly: dict = {}
            statuses_per_poly: dict = {}
            all_raw_list = await self._fetch_all_polygons(
                sub_requests, target, parallel=parallel_requests,
                cache=cache, errors_per_poly=errors_per_poly,
                statuses_per_poly=statuses_per_poly, request_id=request_id)
            poly_results = []
            for raw, sub_req in zip(all_raw_list, sub_requests):
                pid = sub_req.polygon_id
                for layer_data in raw.values():
                    if isinstance(layer_data, list) and layer_data:
                        try:
                            import pystac as _pystac
                            if isinstance(layer_data[0], _pystac.Item):
                                for item in layer_data:
                                    item.properties["_polygon_id"] = pid
                        except Exception:
                            pass
                poly_results.append(CatalogResults(raw, self, sub_req))
            results = CatalogResults(poly_results, self, request)
            results.errors = errors_per_poly
            results.statuses = statuses_per_poly
            results.request_id = request_id
            return results
        else:
            errors: dict = {}
            statuses: dict = {}
            raw = await self._fetch_all(request, target, parallel=parallel_requests,
                                        cache=cache, errors=errors, statuses=statuses,
                                        request_id=request_id)
        results = CatalogResults(raw, self, request)
        results.errors = errors      # {layer_id: LayerError} for layers whose fetch raised
        results.statuses = statuses  # {layer_id: LayerStatus} for every layer
        results.request_id = request_id
        return results

    def _run_async(self, coro):
        """Run ``coro`` from sync code in any environment (kept for backwards
        compatibility — see :func:`geodatacatalog.asyncutil.run_sync`)."""
        return run_sync(coro)

    async def _fetch_all_polygons(self, sub_requests: list, layer_ids: list[str], parallel: bool | int = True,
                                  cache=None, errors_per_poly: dict | None = None,
                                  statuses_per_poly: dict | None = None,
                                  request_id: str | None = None) -> dict:
        n = len(sub_requests)
        rid = request_id or new_request_id()
        log.info(f"[req {rid}] Fetching {n} polygons × {len(layer_ids)} layers")
        if cache is None:
            cache = self.cache

        counter = 0

        def _errors_for(req):
            # One error dict per polygon, so layer failures are attributable.
            return errors_per_poly.setdefault(req.polygon_id, {}) if errors_per_poly is not None else None

        def _statuses_for(req):
            return statuses_per_poly.setdefault(req.polygon_id, {}) if statuses_per_poly is not None else None

        if parallel:
            sem = asyncio.Semaphore(parallel if isinstance(parallel, int) else 3)

            async def _fetch_with_sem(req):
                nonlocal counter
                async with sem:
                    result = await self._fetch_all(req, layer_ids, parallel=True, cache=cache,
                                                   errors=_errors_for(req), statuses=_statuses_for(req),
                                                   request_id=rid)
                counter += 1
                log.info(f"[req {rid}] Polygon {counter}/{n} OK")
                return result

            all_raw = await asyncio.gather(
                *[_fetch_with_sem(req) for req in sub_requests],
                return_exceptions=True,
            )
        else:
            all_raw = []
            for req in sub_requests:
                try:
                    r = await self._fetch_all(req, layer_ids, parallel=False, cache=cache,
                                              errors=_errors_for(req), statuses=_statuses_for(req),
                                              request_id=rid)
                    all_raw.append(r)
                    counter += 1
                    log.info(f"[req {rid}] Polygon {counter}/{n} OK")
                except Exception as e:
                    all_raw.append(e)

        results = []
        for i, r in enumerate(all_raw):
            if isinstance(r, Exception):
                pid = sub_requests[i].polygon_id
                status = classify_exception(r)
                log.warning(f"[req {rid}] Polygon {i + 1}/{n} ({pid}) failed: "
                            f"{type(r).__name__}: {r} → {status.value}")
                if errors_per_poly is not None:
                    per_layer = errors_per_poly.setdefault(pid, {})
                    for lid in layer_ids:
                        per_layer[lid] = LayerError(
                            status, f"{type(r).__name__}: {r}", layer_id=lid,
                            polygon_id=pid, request_id=rid, exception=type(r).__name__)
                if statuses_per_poly is not None:
                    per_status = statuses_per_poly.setdefault(pid, {})
                    for lid in layer_ids:
                        per_status[lid] = status
                results.append({lid: None for lid in layer_ids})
            else:
                results.append(r)
        return results

    def clear_cache(self, layer_id: str | None = None):
        """Clear the disk cache (index entries and cached GeoTIFF files)."""
        if layer_id:
            keys = [k for k in self.cache.iterkeys() if k.startswith(f"{layer_id}:")]
            for k in keys:
                del self.cache[k]
            for f in self._cache_dir.glob(f"{layer_id}:*.tif"):
                f.unlink(missing_ok=True)
            log.info(f"Cache cleared for {layer_id} ({len(keys)} entries)")
        else:
            self.cache.clear()
            for f in self._cache_dir.glob("*.tif"):
                f.unlink(missing_ok=True)
            log.info("Cache fully cleared")

    def add_layer(self, layer: BaseLayer):
        layer.settings = self.settings
        self.layers[layer.layer_id] = layer

    def remove_layer(self, layer_id: str):
        self.layers.pop(layer_id, None)

    def info(self, layer: str | None = None, *, index: bool = True) -> "pd.DataFrame":
        """Return a DataFrame describing every layer in the catalog.

        Args:
            layer: optional filter to a single layer — canonical layer id or a
                provider identifier (WFS typename, STAC collection, …), resolved
                with :meth:`resolve_layer_id`; an unknown name raises a
                ``ValueError`` listing close matches instead of returning an
                empty frame.
            index: index the frame by ``layer_id`` (default), so
                ``catalog.info().loc[<layer_id>]`` works. ``layer_id`` is kept
                as a column too (``drop=False``), so filtering on the column
                keeps working. Pass ``index=False`` for the legacy RangeIndex.

        Example::

            catalog.info(layer="sa:Sage_FXX")
            catalog.info().loc["sandre_zpl__sage_bassins_versants_nommes"]
        """
        import pandas as pd
        rows = []
        for lid, l in self.layers.items():
            parts = lid.split("__", 1)
            desc = " ".join(str(getattr(l, "description", "") or "").split())
            rows.append({
                "layer_id": lid,
                "provider": parts[0],
                "product": parts[1] if len(parts) > 1 else "",
                "type": type(l).__name__.replace("Layer", ""),
                "kind": l.kind.name,
                "url": l.url,
                "description": (desc[:70] + "…") if len(desc) > 70 else desc,
            })
        df = pd.DataFrame(rows, columns=list(_INFO_COLUMNS))
        if layer is not None:
            df = df[df["layer_id"] == self.resolve_layer_id(layer)]
        return df.set_index("layer_id", drop=False) if index else df

    def resolve_layer_id(self, name: str) -> str:
        """Return the canonical layer id matching ``name``.

        Accepts the exact layer id, or the provider's own identifier — WFS
        typename, STAC collection, WMS/WMTS layer, WCS coverage — with or
        without its namespace prefix (``sa:X`` == ``X``). Raises ``ValueError``
        with close matches rather than silently returning nothing.
        """
        if name in self.layers:
            return name
        # ref (normalised) -> layer id, for both ids and provider identifiers
        refs: dict[str, str] = {}
        for lid, layer in self.layers.items():
            values = _layer_ref_variants(lid)
            product = getattr(layer, "product", None)
            for attr in _PRODUCT_SELECTOR_ATTRS:
                value = getattr(product, attr, None) if product is not None else None
                if isinstance(value, str) and value:
                    values |= _layer_ref_variants(value)
            for v in values:
                refs.setdefault(v, lid)

        matches = {refs[v] for v in _layer_ref_variants(name) if v in refs}
        if len(matches) == 1:
            return matches.pop()
        if matches:
            raise ValueError(
                f"{name!r} is ambiguous: it matches {sorted(matches)}. Pass the exact layer id."
            )
        close = difflib.get_close_matches(name.strip().casefold(), list(refs), n=3, cutoff=0.5)
        hint = f" Did you mean {sorted({refs[c] for c in close})}?" if close else ""
        raise ValueError(
            f"Unknown layer {name!r}.{hint} Available ids: {list(self.layers)}"
        )

    def select_layers(
        self,
        kind: str | None = None,
        provider: str | None = None,
        default_selected: list[str] | None = None,
    ) -> "LayerSelection":
        """Display an interactive Jupyter widget to pick layers.

        Args:
            kind: "RASTER" | "VECTOR" | None — filter by data type.
            provider: filter by provider name (e.g. "ign").
            default_selected: pre-ticked layer ids (default: none).

        Returns:
            LayerSelection — call ``.get()`` to retrieve the selected layer ids.

        Example::

            sel = catalog.select_layers(kind="RASTER")
            results = catalog.fetch(request, layers=sel.get())
        """
        candidates = {
            lid: l for lid, l in self.layers.items()
            if (kind is None or l.kind.name == kind)
            and (provider is None or lid.startswith(provider + "__"))
        }

        try:
            import ipywidgets as widgets
            from IPython.display import display

            checkboxes = {}
            for lid, l in candidates.items():
                label = f"{lid}  [{type(l).__name__.replace('Layer', '')} · {l.kind.name}]"
                checked = (default_selected is not None) and (lid in default_selected)
                checkboxes[lid] = widgets.Checkbox(
                    value=checked,
                    description=label,
                    indent=False,
                    layout=widgets.Layout(width="700px"),
                )

            display(widgets.VBox(list(checkboxes.values())))
            return LayerSelection(checkboxes)

        except ImportError:
            import pandas as pd
            rows = []
            for lid, l in candidates.items():
                parts = lid.split("__", 1)
                rows.append({
                    "layer_id": lid,
                    "provider": parts[0],
                    "product": parts[1] if len(parts) > 1 else "",
                    "type": type(l).__name__.replace("Layer", ""),
                    "kind": l.kind.name,
                })
            print(pd.DataFrame(rows).to_string(index=False))
            selected = default_selected if default_selected is not None else []
            return LayerSelection({lid: _FakeBool(lid in selected) for lid in candidates})

    def from_files(self, path: str) -> "CatalogResults":
        """Reconstruit un CatalogResults depuis des fichiers exportés, avec ce catalogue attaché.

        Équivalent à CatalogResults.from_files(path) mais avec catalog=self, ce qui permet
        d'appeler .load() sur les items STAC rechargés.

        Args:
            path: Dossier (ex: "output/") ou pattern glob (ex: "output/*fwi*.tif")
        """
        results = CatalogResults.from_files(path)
        results._catalog = self
        if results._poly_list is not None:
            for cr in results._poly_list:
                cr._catalog = self
        return results

    # --- Internals --------------------------------------------------------

    async def _fetch_all(self, request: GeoRequest, layer_ids: list[str], parallel: bool | int = True,
                         cache=None, errors: dict | None = None, statuses: dict | None = None,
                         request_id: str | None = None) -> dict:
        import aiohttp

        rid = request_id or new_request_id()
        if cache is None:
            cache = self.cache
        connector = aiohttp.TCPConnector(limit=self.max_workers)
        headers = {"User-Agent": self.user_agent}
        timeout = aiohttp.ClientTimeout(total=self.http_timeout)

        async with aiohttp.ClientSession(
            connector=connector, headers=headers, timeout=timeout
        ) as session:
            for lid in layer_ids:
                if lid not in self.layers:
                    log.warning(f"Layer '{lid}' not found in the catalog. Available: {list(self.layers.keys())}")
            _progress.expect(layer_ids)
            # A layer may pin its own bbox/date/resolution (`defaultRequest` in
            # catalog.yml), so several sample layers with different AOIs can be
            # fetched in one parallel `catalog.fetch()`.
            requests_by_layer = {
                lid: self.layers[lid].effective_request(request)
                for lid in layer_ids if lid in self.layers
            }
            for lid, req_l in requests_by_layer.items():
                log.info(f"[req {rid}] [{lid}] fetch start — bbox={req_l.bbox} crs={req_l.crs}")
            tasks = {
                lid: self.layers[lid].fetch_async(req_l, cache, session, parallel=parallel)
                for lid, req_l in requests_by_layer.items()
            }
            if parallel:
                results_raw = await asyncio.gather(*tasks.values(), return_exceptions=True)
            else:
                results_raw = []
                for coro in tasks.values():
                    try:
                        results_raw.append(await coro)
                    except Exception as e:
                        results_raw.append(e)

        output = {}
        for layer_id, result in zip(tasks.keys(), results_raw):
            if isinstance(result, Exception):
                import traceback as _tb
                tb = "".join(_tb.format_exception(type(result), result, result.__traceback__))
                err = LayerError(
                    classify_exception(result), f"{type(result).__name__}: {result}",
                    layer_id=layer_id, polygon_id=getattr(request, "polygon_id", None),
                    request_id=rid, exception=type(result).__name__)
                log.error(f"[req {rid}] [{layer_id}] Error ({err.status.value}): {result}\n{tb}")
                if errors is not None:
                    errors[layer_id] = err
                if statuses is not None:
                    statuses[layer_id] = err.status
                output[layer_id] = None
            else:
                if statuses is not None:
                    statuses[layer_id] = result.status
                origin = "cache" if result.cached else "downloaded"
                if result.kind == LayerKind.VECTOR:
                    count = f"{len(result.data):,} features"
                elif result.kind == LayerKind.STAC_ITEMS:
                    count = f"{len(result.data):,} STAC items"
                else:
                    d = result.data
                    if isinstance(d, xr.Dataset):
                        d = next(iter(d.data_vars.values()))
                    count = f"raster {' × '.join(str(s) for s in d.shape[-2:])}"
                layer_type = type(self.layers[layer_id]).__name__.replace("Layer", "")
                log.info(f"[req {rid}] [{layer_id}] OK ({origin}, {result.status.value}) "
                         f"[{layer_type}] — {count}")
                self.layers[layer_id]._close_progress()
                data = result.data
                if request.aoi_gdf is not None:
                    data = _clip_to_aoi(data, request.aoi_gdf)
                output[layer_id] = data

        _progress.close_all()
        return output
