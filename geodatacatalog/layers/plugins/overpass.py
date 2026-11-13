"""OpenStreetMap Overpass API plugin — OSM features in a bbox → GeoDataFrame.

The Overpass API is queried with Overpass QL over POST (the generic REST layer can
only do templated GET), so this plugin builds the QL, posts it, and converts the
elements to geometries: nodes → points, ways → lines/polygons.

``productType`` is an OSM tag filter:
* a key — ``"amenity"`` (any node/way tagged amenity),
* a key=value — ``"amenity=restaurant"``,
* several, separated by ``,`` or ``|`` (any-of) — ``"amenity=cafe|amenity=restaurant"``.

A tag filter alone matches EVERY feature carrying that tag in the bbox (e.g. every
``waterway=river``, not one river). To narrow to a SINGLE named feature, append
``;name=<text>`` — a case-insensitive match ANDed onto every tag filter, e.g.
``"waterway=river;name=Nile"``. It checks several name-ish tags (``name``,
``name:en``, ``int_name``, ``alt_name``), not just ``name``: in many regions the
primary ``name`` is in the local script (e.g. the Nile in Egypt is tagged
``name=نهر النيل``, with the Latin name only in ``name:en``), so matching ``name``
alone would silently return nothing for a large share of the world.

Failover: the public instances are frequently saturated (502/504/ReadTimeout).
``api_endpoints`` (or ``mirrors``) adds fallback instances; the configured
``api_endpoint`` is tried first, then the mirrors in order, and the first one that
answers wins. The winner is remembered for ``endpoint_ttl`` seconds so the next
calls go straight to a working instance.

There is deliberately **no** ``/api/status`` pre-check: that endpoint goes through
the same dispatcher/queue as a query, so when an instance is overloaded the health
check hangs just like the query (measured: 40 s+ ReadTimeout on both
``overpass-api.de`` and ``kumi`` while the instance was saturated) — it doubles the
request count for no signal. A bounded real query with failover is the reliable
check; ``python -m geodatacatalog.layers.plugins.overpass --health`` runs a tiny
query against every endpoint and prints latencies.

catalog.yml::

    overpass:
      search:
        type: overpass.py
        api_endpoint: https://overpass-api.de/api/interpreter
        api_endpoints:                       # optional fallbacks, tried in order
          - https://overpass.kumi.systems/api/interpreter
          - https://overpass.private.coffee/api/interpreter
        hedge_timeout: 45                    # per-endpoint wall clock (s)
      products:
        restaurants: { productType: amenity=restaurant }
        roads:       { productType: highway }
        nile:        { productType: "waterway=river;name=Nile" }
"""
from __future__ import annotations

import logging
import re
import threading
import time

import geopandas as gpd
from shapely.geometry import LineString, Point, Polygon

log = logging.getLogger(__name__)

#: Tags checked by a ``;name=`` filter, in addition to the primary ``name``.
_NAME_TAGS = ("name", "name:en", "int_name", "alt_name")

#: Public Overpass instances used as fallbacks when ``api_endpoints`` is not set.
#: Ordered by expected availability; the two first are the historical pair of
#: official/community instances, the others are well-known mirrors.
DEFAULT_MIRRORS = (
    "https://overpass.kumi.systems/api/interpreter",
    "https://overpass.private.coffee/api/interpreter",
    "https://overpass.osm.ch/api/interpreter",
)

#: HTTP statuses that mean "this instance is unavailable right now" → try the next.
_FAILOVER_STATUS = (408, 425, 429, 500, 502, 503, 504)

#: Last endpoint that answered, reused to skip dead instances on the next call.
_LAST_GOOD: dict[str, float] = {}
_LAST_GOOD_LOCK = threading.Lock()

_HEADERS = {"User-Agent": "geodatacatalog (https://pypi.org/project/geodatacatalog/)"}


def _ql_escape(value: str) -> str:
    """Escape a value embedded in a double-quoted Overpass QL string literal."""
    return value.replace("\\", "\\\\").replace('"', '\\"')


def _filters(product_type: str) -> list[str]:
    """OSM tag filter(s) (+ optional ``;name=`` filter) → Overpass QL selectors."""
    tags, _, name = (product_type or "").partition(";name=")
    name = name.strip()
    base = []
    for part in re.split(r"[|,]", tags):
        part = part.strip()
        if not part:
            continue
        if "=" in part:
            key, value = part.split("=", 1)
            base.append(f'["{key.strip()}"="{value.strip()}"]')
        else:
            base.append(f'["{part}"]')
    if not base:
        base = ['["amenity"]']
    if not name:
        return base
    esc = _ql_escape(name)
    return [f'{b}["{tag}"~"{esc}",i]' for b in base for tag in _NAME_TAGS]


def _geometry(el: dict):
    if el.get("type") == "node" and el.get("lat") is not None:
        return Point(el["lon"], el["lat"])
    if el.get("type") in ("way", "relation"):
        coords = [(p["lon"], p["lat"]) for p in (el.get("geometry") or []) if "lon" in p]
        if len(coords) >= 4 and coords[0] == coords[-1]:
            return Polygon(coords)
        if len(coords) >= 2:
            return LineString(coords)
        c = el.get("center")
        if c:
            return Point(c["lon"], c["lat"])
    return None


def _endpoints(search: dict) -> list[str]:
    """Ordered instance list: last known-good first, then configured, then mirrors."""
    configured = search.get("api_endpoint")
    extra = search.get("api_endpoints") or search.get("mirrors") or []
    if isinstance(extra, str):
        extra = [extra]
    if search.get("mirrors") is False:
        extra = []

    ordered: list[str] = []
    for url in [configured, *extra, *([] if extra else DEFAULT_MIRRORS)]:
        url = (url or "").strip()
        if url and url not in ordered:
            ordered.append(url)

    with _LAST_GOOD_LOCK:
        ttl = float(search.get("endpoint_ttl", 600))
        last = next((u for u, ts in _LAST_GOOD.items() if time.time() - ts < ttl
                     and u in ordered), None)
    if last:
        ordered.remove(last)
        ordered.insert(0, last)
    return ordered


def _remember(url: str) -> None:
    with _LAST_GOOD_LOCK:
        _LAST_GOOD[url] = time.time()


def _query(url: str, ql: str, timeout: int, wall: float) -> list[dict]:
    """POST one Overpass QL query, returning the raw ``elements`` list."""
    import requests

    resp = requests.post(url, data={"data": ql}, timeout=wall, headers=_HEADERS)
    resp.raise_for_status()
    return resp.json().get("elements", [])


def _fetch_elements(search: dict, ql: str, timeout: int) -> list[dict]:
    """Run ``ql`` with failover across the configured instances.

    Each instance gets one bounded attempt (``hedge_timeout`` s, default
    ``timeout + 15``); an unavailable instance is abandoned immediately instead of
    being retried three times, and the next one is tried. Only when no instance is
    left does the error surface, listing what each one returned.
    """
    import requests

    endpoints = _endpoints(search)
    wall = float(search.get("hedge_timeout") or timeout + 15)
    errors: list[str] = []
    for i, url in enumerate(endpoints):
        try:
            elements = _query(url, ql, timeout, wall)
        except requests.exceptions.HTTPError as exc:
            status = exc.response.status_code if exc.response is not None else None
            errors.append(f"{url} → HTTP {status}")
            if status not in _FAILOVER_STATUS:
                raise
        except (requests.exceptions.RequestException, ValueError) as exc:
            errors.append(f"{url} → {type(exc).__name__}")
        else:
            _remember(url)
            if i:
                log.info(f"[overpass] using mirror {url} (after {i} failure(s))")
            return elements
        nxt = endpoints[i + 1] if i + 1 < len(endpoints) else None
        log.warning(f"[overpass] {url} unavailable ({errors[-1].split(' → ')[-1]})"
                    + (f" — switching to {nxt}" if nxt else " — no instance left"))
    raise requests.exceptions.RetryError(
        "all Overpass instances failed: " + "; ".join(errors))


def fetch(request, product_type, config):
    """Return OSM features matching ``product_type`` within ``request.bbox``."""
    import requests

    minx, miny, maxx, maxy = request.bbox
    s, w, n, e = miny, minx, maxy, maxx  # Overpass bbox order: south,west,north,east
    search = config.get("search") or {}
    timeout = int(search.get("timeout", 60))

    # A ;name= filter targets one specific feature. Once a `relation` matches, `out
    # geom` resolves and serialises ALL its members — for a long linear feature
    # (a big river, a long road) that can be the ENTIRE global geometry, far beyond
    # the query bbox, which is slow and prone to timing out the public API. The same
    # name is normally also tagged directly on the individual way segments (verified
    # against the Nile, whose relation carries thousands of members but whose
    # in-bbox `way`s are already named), so skip `relation` and keep node/way only.
    has_name_filter = ";name=" in (product_type or "")
    kinds = ("node", "way") if has_name_filter else ("node", "way", "relation")
    body = "".join(f"  {kind}{flt}({s},{w},{n},{e});\n"
                   for flt in _filters(product_type) for kind in kinds)
    ql = f"[out:json][timeout:{timeout}];\n(\n{body});\nout geom;"

    # overpass-api.de returns 406 to the default python-requests UA → set a real one.
    # The public instances are also prone to transient 502/503/504s under load, so the
    # query goes through _fetch_elements(), which fails over to the next instance
    # instead of retrying a saturated one (see the module docstring).
    elements = _fetch_elements(search, ql, timeout)

    geoms, rows = [], []
    for el in elements:
        geom = _geometry(el)
        if geom is None:
            continue
        props = dict(el.get("tags") or {})
        props["osm_id"], props["osm_type"] = el.get("id"), el.get("type")
        geoms.append(geom)
        rows.append(props)

    gdf = gpd.GeoDataFrame(rows, geometry=geoms, crs="EPSG:4326")
    log.info(f"[overpass] {len(gdf)} OSM feature(s) for {product_type!r} in {request.bbox}")
    if request.crs and request.crs != "EPSG:4326" and not gdf.empty:
        gdf = gdf.to_crs(request.crs)
    return gdf


#: Trivial query used by :func:`probe_endpoints` — small enough to be served quickly
#: even on a busy instance, but a *real* query, so it measures what a fetch will hit.
_PROBE_QL = "[out:json][timeout:5];node(1);out;"


def probe_endpoints(config: dict | None = None, timeout: float = 8.0) -> list[dict]:
    """Time every configured Overpass instance with a tiny query, in parallel.

    A ``/api/status`` call is not used on purpose (see the module docstring): it
    shares the query queue, so a saturated instance times out on it too. This runs
    the smallest possible real query instead.

    Returns one ``{"url", "ok", "ms", "detail"}`` dict per instance, fastest first.
    """
    import concurrent.futures as cf

    search = dict((config or {}).get("search") or {})
    endpoints = _endpoints(search)

    def _one(url: str) -> dict:
        t0 = time.perf_counter()
        try:
            _query(url, _PROBE_QL, int(timeout), timeout)
            return {"url": url, "ok": True, "ms": round((time.perf_counter() - t0) * 1000),
                    "detail": "ok"}
        except Exception as exc:  # noqa: BLE001 — a probe reports, it never raises
            status = getattr(getattr(exc, "response", None), "status_code", None)
            return {"url": url, "ok": False, "ms": round((time.perf_counter() - t0) * 1000),
                    "detail": f"HTTP {status}" if status else type(exc).__name__}

    with cf.ThreadPoolExecutor(max_workers=max(1, len(endpoints))) as ex:
        results = list(ex.map(_one, endpoints))
    return sorted(results, key=lambda r: (not r["ok"], r["ms"]))


if __name__ == "__main__":  # python -m geodatacatalog.layers.plugins.overpass --health
    import sys

    if "--health" in sys.argv:
        rows = probe_endpoints(timeout=float(sys.argv[sys.argv.index("--health") + 1])
                               if len(sys.argv) > sys.argv.index("--health") + 1 else 8.0)
        for r in rows:
            print(f"{'OK  ' if r['ok'] else 'FAIL'} {r['ms']:>7} ms  {r['url']}  ({r['detail']})")
        sys.exit(0 if any(r["ok"] for r in rows) else 1)
    print(__doc__)
