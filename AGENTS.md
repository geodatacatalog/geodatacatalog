# AGENTS.md — download geodata from any source with GeoDataCatalog

This repo (`geodatacatalog`, MIT) fetches heterogeneous geospatial sources —
WFS · WMS · WMTS · WCS · STAC · OSM · REST APIs · Python plugins — through one
YAML catalog, with disk caching, parallel fetch, AOI clipping and normalised
outputs (`GeoDataFrame` / `xarray` / `list[pystac.Item]`).

Task: "get data from source X over AOI Y" → follow the two flows below.

## 0. Setup (once per machine)

```bash
pip install -e ".[all]"          # or: uv pip install -e ".[all]"   (Python ≥ 3.11)
geodatacatalog config --init     # writes ~/geodatacatalog.config.yml (editable settings)
```

Defaults (all in the single YAML `geodatacatalog.config.yml`, see
`geodatacatalog config` to know which file is in effect): user catalog =
`~/catalog.yml` (visible in `$HOME`), disk cache = `~/.geodatacatalog/cache`.

## 1. Find a source (CLI, no code)

```bash
geodatacatalog search "forêt"                 # FR/EN thematic search, 159-source registry
geodatacatalog show <source_id>               # details, auth, status, how to access
geodatacatalog layers <source_id> --grep foret   # list layers/collections/typenames
geodatacatalog add <source_id> <layer> -o ~/catalog.yml   # materialise as a catalog layer
geodatacatalog check --id <source_id> --fetch # probe/update the registry (sources.yml, SOURCES.md)
```

Registry: `geodatacatalog/explorer/sources.yml` (human docs: `SOURCES.md`).
Ad-hoc service found elsewhere:
`geodatacatalog add myprov <layer> --type WFS --endpoint https://… -o ~/catalog.yml`
(types: WFS|WMS|WMTS|WCS|STAC|REST).

## 2. Download over an AOI (Python)

```python
from geodatacatalog import load_catalog, GeoRequest, geocode_aoi

catalog = load_catalog()                          # ~/catalog.yml by default
catalog.info()                                    # table of layers: provider__product

aoi = geocode_aoi("Haute-Garonne, France")        # place name → polygon AOI (Nominatim)
# …or a bbox=(minx,miny,maxx,maxy) in EPSG:4326, or your own GeoDataFrame
#   (multi-row GeoDataFrame = one parallel sub-fetch per polygon, merged)

req = GeoRequest(aoi_gdf=aoi, datetime="2024-06-01/2024-08-31")
results = catalog.fetch(req, layers=["ign__communes", "earth_search__S2_L2A"])
print(results)            # per-layer summary; failed layers land in results.errors
results.export("output/") # geojson/gpkg/tif/nc + _request.json (reload: CatalogResults.from_files("output/"))
```

CLI equivalent:

```bash
geodatacatalog fetch ~/catalog.yml -l ign__communes --bbox 1.40,43.55,1.50,43.65 -o output/ --explore map.html
# negative (west/south) bbox: join with '=' → --bbox=-1.9,40.7,-1.1,41.25
```

## 3. STAC layers (search → items → raster)

`fetch` on a STAC layer returns `list[pystac.Item]`; load to xarray on demand:

```python
results.sel("earth_search__S2_L2A").sort("cloud_cover").filter(coverage=100).first().load()
# .download() saves raw asset files instead of loading them
```

Visualise: `results.explore()` (Folium map; CLI `--explore out.html`).
Stats per polygon/layer: `results.compute_stats()`.

## Conventions & gotchas

- Layer ids are `<provider>__<product>`; provider identifiers (WFS typename,
  STAC collection, WMS layer…) also resolve — `catalog.info(layer="sa:Sage_FXX")`.
- Secrets never in YAML: write `${MY_API_KEY}` in the catalog; resolved from the
  environment at load time (`${VAR:-default}` works). Providers with
  `need_auth: true` and no credentials are skipped with a warning.
- Cache: disk (SQLite + GeoTIFF), key = layer config hash + relevant request
  fields; TTL/size-limit in the settings YAML. Bypass once: `fetch(req, no_cache=True)`;
  wipe: `catalog.clear_cache()`.
- AOI clipping is automatic on results (vector + raster). A failed clip logs a
  warning and returns UNCLIPPED data — check the logs.
- Errors: `results.errors` = `{layer_id: msg}` (multi-polygon:
  `{polygon_id: {layer_id: msg}}`).
- Retries on timeout/429/5xx with backoff; `max_tiles`/`max_pixels` guards cap
  WMTS/XYZ/WMS rasters (zoom auto-reduced, warning logged).
- Adding a source with custom logic: a Python plugin — `search.type: my_plugin.py`
  exposing `fetch(request, product_type, config)`; see the `PythonPluginLayer`
  docstring in `geodatacatalog/layers/plugin.py`.

## Repo map / dev

```
geodatacatalog/            request.py · base.py · catalog.py · config.py · results.py · settings.py
geodatacatalog/layers/     one module per protocol + plugins/
geodatacatalog/explorer/   the `geodatacatalog` CLI + sources.yml registry
catalog.yml                curated example catalog (repo root)
geodatacatalog.config.yml  default settings (single source of truth, shipped in the wheel)
tests/                     offline, fast: python -m pytest -q   (<1 s)
ruff check geodatacatalog  # lint
README.md                  full workflows · SOURCES.md = 159 sources · notebooks/example.ipynb
```
