"""Unified request object shared by every provider."""
from __future__ import annotations

import hashlib
import json
import logging
from dataclasses import dataclass, field
from datetime import date
from typing import Any, Literal

import geopandas as gpd
from shapely.geometry import box

log = logging.getLogger(__name__)

_DEFAULT_CRS = "EPSG:3857"

#: Pseudo request field carrying the AOI geometry hash. A layer whose output
#: depends on the AOI geometry (server-side spatial filter, item selection, …)
#: declares it in ``cache_fields``; a layer that only queries a bbox (WFS, WMS,
#: WCS, XYZ, WMTS, REST) does not, so two different masks over the same bbox
#: share one cache entry.
AOI_FIELD = "aoi"

#: Bump when the *semantics* of :meth:`GeoRequest.cache_key` change, so old
#: entries are cleanly invalidated instead of colliding with new ones.
_CACHE_KEY_VERSION = 2


def _resolution_from_bbox(bbox: tuple, crs: str = "EPSG:4326") -> float:
    """Natural resolution derived from the bbox via XYZ/WMTS zoom levels.

    Always returns metres/pixel regardless of the CRS; layers convert to CRS
    units on the fly when needed. The span is the larger of the width and the
    height of the emprise (height converted to longitude-equivalent degrees at
    the central latitude): an elongated bbox is therefore sampled at the
    resolution of its *larger* dimension, so a narrow, tall AOI does not get an
    absurdly fine — and huge — raster.

    This is a convenience heuristic, not a precision guarantee: pass an
    explicit ``resolution=`` for scientific or production use.
    """
    import math
    lon_min, lat_min, lon_max, lat_max = bbox
    dlon = max(lon_max - lon_min, 1e-9)
    dlat = max(lat_max - lat_min, 1e-9)
    lat_c = (lat_min + lat_max) / 2
    cos_c = math.cos(math.radians(lat_c))
    span = max(dlon, dlat * cos_c)
    z = math.log2(720.0 / max(span, 1e-9))
    z = max(0.0, min(z, 24.0))
    return 156543.034 * cos_c / (2.0 ** z)


@dataclass
class GeoRequest:
    """Parameters shared by every fetch, whatever the provider.

    Provide either ``bbox`` or ``aoi_gdf`` (or both). If only ``aoi_gdf`` is
    given, ``bbox`` is derived from its ``total_bounds``.

    Attributes:
        bbox: Extent in EPSG:4326 (minx, miny, maxx, maxy). Derived from
            ``aoi_gdf`` when omitted.
        aoi_gdf: GeoDataFrame used to clip results after fetch. With several
            rows, ``fetch`` launches one sub-request per polygon in parallel.
            A ``"datetime"`` column (ISO string, e.g. ``"2024-06-01/2024-08-31"``)
            overrides ``request.datetime`` per polygon. Columns named ``"id"``,
            ``"fid"``, ``"uid"`` or ``"identifiant"`` populate ``polygon_id``
            in the results.
        crs: Target CRS of the result (default ``"EPSG:3857"``).
        resolution: Resolution in metres/pixel, regardless of the CRS. When
            omitted, a value is derived from the bbox (see
            ``resolution_auto``) — convenient, but not a precision guarantee.
        datetime: ISO time window, e.g. ``"2024-01-01/2024-12-31"``.
            If ``None`` and ``aoi_gdf`` has a single row with a ``"datetime"``
            column, that value is used. In multi-polygon mode each sub-request
            uses its own row value, falling back to this field.
            Default (when neither source is set): the last 7 days.
        max_features: Maximum number of features (vector layers).
        bands: STAC spectral bands to download (e.g. ``["red", "nir"]``).
        sort_by: STAC item ordering (``"cloud_cover"``, ``"date"`` for most
            recent first, or ``"date_asc"`` for oldest first).
        cloud_cover: Maximum cloud cover (%) — overrides the layer setting.
        polygon_id: Identifier of the source polygon; set automatically in
            multi-polygon mode.
        zoom: Forced XYZ zoom level (replaces the automatic computation).
        on_progress: Optional callable ``(layer_id, fetched, total)`` invoked
            after every download chunk (e.g. each WFS page) with the number of
            items fetched so far and the advertised total (``None`` when the
            server does not report one). Handy to drive a tqdm bar. Exceptions
            raised by the callback are swallowed so a broken progress bar can
            never break a fetch. Not part of the cache key.
        explicit: Names of the fields the caller really asked for; a layer's
            ``defaultRequest`` (``catalog.yml``) never overrides them. Inferred
            from the values actually supplied when left to ``None`` (``bbox``
            and ``aoi_gdf`` always count, as they are required). Pass an empty
            set to let every layer default win — that is how the CLI keeps the
            per-layer AOIs of a sample catalog when no ``--bbox`` is given.
    """
    bbox: tuple[float, float, float, float] | None = None
    aoi_gdf: gpd.GeoDataFrame | None = None
    crs: str | None = _DEFAULT_CRS
    resolution: float | None = None
    datetime: str | None = None
    max_features: int | None = None
    bands: list[str] | None = None
    sort_by: Literal["cloud_cover", "date", "date_asc"] | None = None
    cloud_cover: int | None = None
    polygon_id: Any = None
    zoom: int | None = None
    on_progress: Any = None
    explicit: frozenset[str] | None = None
    #: True when ``resolution`` was derived from the bbox instead of being
    #: passed explicitly (recomputed by ``__post_init__``, so
    #: ``dataclasses.replace`` keeps it consistent). Not part of the cache key.
    resolution_auto: bool = field(default=False, init=False)

    #: Fields a layer may pin through ``defaultRequest`` (see BaseLayer).
    _DEFAULTABLE_FIELDS = (
        "resolution", "datetime", "max_features", "bands", "sort_by",
        "cloud_cover", "zoom",
    )

    def __post_init__(self):
        if self.explicit is None:
            provided = set()
            if self.bbox is not None:
                provided.add("bbox")
            if self.aoi_gdf is not None:
                provided.update({"bbox", "aoi_gdf"})
            if self.crs not in (None, _DEFAULT_CRS):
                provided.add("crs")
            provided.update(
                f for f in self._DEFAULTABLE_FIELDS if getattr(self, f) is not None
            )
            self.explicit = frozenset(provided)
        if self.bbox is None and self.aoi_gdf is not None:
            self.bbox = tuple(self.aoi_gdf.to_crs("EPSG:4326").total_bounds.tolist())
        elif self.bbox is None:
            raise ValueError("Provide either bbox or aoi_gdf")
        # Normalise to floats so an explicit bbox=(0, 0, 1, 1) and one derived
        # from total_bounds hash identically in the cache key.
        self.bbox = tuple(float(v) for v in self.bbox)
        self.resolution_auto = self.resolution is None
        if self.resolution is None:
            self.resolution = _resolution_from_bbox(self.bbox, self.crs)
            log.info(
                f"resolution not set — auto-derived from bbox {tuple(self.bbox)}: "
                f"{self.resolution:.2f} m/px (pass resolution= explicitly for "
                f"reproducible output)"
            )
        if self.datetime is None:
            if self.aoi_gdf is not None and "datetime" in self.aoi_gdf.columns:
                if len(self.aoi_gdf) == 1:
                    self.datetime = str(self.aoi_gdf.iloc[0]["datetime"])
                else:
                    _s = self.aoi_gdf["datetime"].dropna()
                    _starts = _s.str.split("/").str[0]
                    _ends = _s.str.split("/").str[-1]
                    self.datetime = f"{_starts.min()}/{_ends.max()} (aoi_gdf['datetime'])"
            else:
                from datetime import timedelta
                today = date.today()
                self.datetime = f"{(today - timedelta(days=7)).isoformat()}/{today.isoformat()}"

    def save(self, path):
        """Serialise the request to JSON (aoi_gdf embedded as GeoJSON)."""
        import json
        from pathlib import Path as _Path
        d = {
            "bbox":         list(self.bbox) if self.bbox else None,
            "crs":          self.crs,
            "resolution":   self.resolution,
            "datetime":     self.datetime,
            "max_features": self.max_features,
            "bands":        self.bands,
            "sort_by":      self.sort_by,
            "cloud_cover":  self.cloud_cover,
            "polygon_id":   self.polygon_id,
            "zoom":         self.zoom,
            "aoi_gdf":      self.aoi_gdf.to_crs("EPSG:4326").to_json(default=str) if self.aoi_gdf is not None else None,
        }
        _Path(path).write_text(json.dumps(d, ensure_ascii=False), encoding="utf-8")

    @property
    def shapely_box(self):
        return box(*self.bbox)

    @property
    def aoi_hash(self) -> str | None:
        """Stable hash of the AOI geometry (EPSG:4326, ~0.1 m precision), or
        None when no ``aoi_gdf`` is set.

        Entered in the cache key only for layers that declare ``"aoi"`` in
        their ``cache_fields`` (see :meth:`cache_key`): those filter with the
        AOI geometry itself (OSM, STAC, plugins), so two different polygons
        sharing the same bbox must NOT share a cache entry. Layers that only
        send a bbox are clipped *after* the cache write, so their entries are
        legitimately shared between masks.
        """
        if self.aoi_gdf is None:
            return None
        cached = self.__dict__.get("_aoi_hash")
        if cached is not None:
            return cached
        import shapely
        geom = self.aoi_gdf.to_crs("EPSG:4326").union_all()
        # Snap to a ~0.1 m grid so the hash is stable across CRS round-trips,
        # and normalise so the ring start vertex / orientation cannot change
        # the WKB bytes of an identical geometry.
        geom = shapely.normalize(shapely.set_precision(geom, grid_size=1e-6))
        blob = shapely.to_wkb(geom)
        value = hashlib.sha256(blob).hexdigest()[:12]
        self.__dict__["_aoi_hash"] = value
        return value

    def explore(self, **kwargs):
        """Show the AOI and bbox on an interactive map (geopandas .explore())."""
        import geopandas as gpd

        from .viz import _new_folium_map

        meta = {
            "bbox":       str(self.bbox),
            "crs":        self.crs,
            "resolution": self.resolution,
            "datetime":   self.datetime,
            "bands":      str(self.bands) if self.bands else None,
            "sort_by":    self.sort_by,
        }
        meta = {k: v for k, v in meta.items() if v is not None}

        bbox_gdf = gpd.GeoDataFrame([meta], geometry=[box(*self.bbox)], crs="EPSG:4326")

        # Seed the map with a policy-friendly basemap: passing an actual Map
        # (rather than None) stops geopandas from adding OSM's blocked tiles.
        m = _new_folium_map()
        styles = [
            {"color": "#3388ff", "fillOpacity": 0.15},
            {"color": "#ff4444", "fillOpacity": 0.0, "weight": 2, "dashArray": "6 4"},
        ]

        if self.aoi_gdf is not None:
            m = self.aoi_gdf.to_crs("EPSG:4326").explore(
                m=m, name="AOI", style_kwds=styles[0], **kwargs
            )
        m = bbox_gdf.explore(m=m, name="bbox", style_kwds=styles[1], **kwargs)

        try:
            import folium
            folium.LayerControl().add_to(m)
        except ImportError:
            pass

        return m

    def cache_key(self, layer_id: str, fields: set[str] | None = None) -> str:
        """Deterministic SHA-256 key of the request parameters for one layer.

        ``fields`` restricts which request parameters enter the key (see
        ``BaseLayer.cache_fields``): a WFS layer does not depend on
        ``datetime``/``bands``, so changing them must not duplicate cache
        entries. ``None`` keeps every parameter, **including** the AOI hash.

        The AOI geometry hash (``"aoi"``, see :attr:`aoi_hash`) only enters the
        key when the layer declares it in ``cache_fields``: layers that filter
        server-side with the geometry produce different results for different
        polygons sharing a bbox, while layers that only send a bbox are clipped
        after the cache write and should share one entry between masks.
        """
        params = {
            "bbox": self.bbox,
            "crs": self.crs,
            "resolution": self.resolution,
            "datetime": self.datetime,
            "bands": self.bands,
            "cloud_cover": self.cloud_cover,
            "max_features": self.max_features,
            "sort_by": self.sort_by,
            "zoom": self.zoom,
        }
        if fields is not None:
            params = {k: v for k, v in params.items() if k in fields}
        if (fields is None or AOI_FIELD in fields) and self.aoi_hash is not None:
            params[AOI_FIELD] = self.aoi_hash
        payload = {"v": _CACHE_KEY_VERSION, "layer": layer_id, **params}
        return hashlib.sha256(json.dumps(payload, sort_keys=True, default=str).encode()).hexdigest()[:16]
