# AGENTS.md — download geodata from any source over any AOI with GeoDataCatalog

> Full agent playbook (installable skill): [`skills/geodatacatalog/SKILL.md`](skills/geodatacatalog/SKILL.md)
> — install it into your agent's skills directory (the exact path depends on your agent — check
> its documentation) under the name `geodatacatalog/`, so it triggers on any geospatial request,
> from any project. This file is the in-repo summary.

Repo = `geodatacatalog`: WFS · WMS · WMTS · WCS · STAC · OSM · REST · Python plugins behind one YAML
catalog, with disk cache, parallel fetch, AOI clipping, normalised outputs
(`GeoDataFrame` / `xarray` / `list[pystac.Item]`).

## Non-negotiable rules

1. **Use geodatacatalog first** for ANY geospatial data need — never ad-hoc `owslib` /
   `pystac-client` / `osmnx` / `curl` / hand-written downloads. Only fall back to bespoke code if
   the source is absent from both the catalog and the registry (then `add --endpoint …` or a
   plugin so it stays reusable).
2. **One canonical catalog: `~/.geodatacatalog/catalog.yml`** — never create another catalog file. Extend it with
   `geodatacatalog add <source> <layer> -o ~/.geodatacatalog/catalog.yml`. Cache default: `~/.geodatacatalog/cache`.
3. **Catalog-first**: before searching the registry, `geodatacatalog info --grep "<theme>"` —
   `search` reads only the registry and never ranks already-configured layers.
4. **Several plausible layers → ask the user** (2–5 options, recommendation first, labelled
   `(Recommended)`, with catalog status: already configured/cached vs needs `add`) — unless the
   prompt says "you pick".

## Setup (once)

```bash
pip install -e ".[all]"            # Python ≥ 3.11
geodatacatalog config --init       # writes ~/geodatacatalog.config.yml (editable settings)
```

Settings (cache dir/TTL/size, workers, timeouts, `max_tiles`/`max_pixels` guards, retries) live in
one YAML only — lookup: explicit path → `$GEODATACATALOG_CONFIG` (optional) →
`./geodatacatalog.config.yml` → `~/geodatacatalog.config.yml` → packaged default in the wheel.
Check which file is in effect: `geodatacatalog config`.

## Find a source → add it → fetch it

```bash
geodatacatalog info --grep "<keyword>"               # 1) already in ~/.geodatacatalog/catalog.yml?
geodatacatalog search "<keyword EN + local language>" --limit 20   # 2) registry (try English keywords too)
geodatacatalog show <source_id>                       # details/auth/status (registry id!)
geodatacatalog layers <source_id> --grep <kw>        # exact layer ids  (--grep -i X FAILS: argparse eats -i)
geodatacatalog preview <source_id> <layer> --bbox <minx,miny,maxx,maxy>   # schema + count + Folium map
geodatacatalog add <source_id> <layer> -o ~/.geodatacatalog/catalog.yml
# ad-hoc service: geodatacatalog add myprov <layer> --type WFS --endpoint https://… -o ~/.geodatacatalog/catalog.yml
# meta-catalogues: geodatacatalog discover <meta_catalogue_source> "<keyword>"
```

CLI fetch (bbox is always **lon/lat EPSG:4326**; negative bbox needs `--bbox=-1.9,40.7,…`):

```bash
geodatacatalog fetch -l <layer_id> --bbox <minx,miny,maxx,maxy> -o output/ --explore map.html
```

Python:

```python
from geodatacatalog import load_catalog, GeoRequest, geocode_aoi

catalog = load_catalog()                      # ~/.geodatacatalog/catalog.yml + settings defaults
catalog.info()                                # layer table (provider__product)
req = GeoRequest(geocode_aoi("<place name>"), datetime="<YYYY-MM-DD/YYYY-MM-DD>")
results = catalog.fetch(req, layers=["<layer_id>"])   # ids from catalog.info()
print(results)                                # summary; failures in results.errors
results.export("output/")                     # geojson/gpkg/tif/nc + _request.json
# STAC layers return list[pystac.Item] first — then:
results.sel("<stac_layer_id>").sort("cloud_cover").filter(coverage=100).first().load(bands=["<band>", ...])
```

AOI = one named feature (a named administrative/management zone…): fetch a generous bbox, filter the name column
**client-side** (`gdf[col].str.strip().str.casefold() == value`) — `GeoRequest` has no attribute
filter; validate (1 feature, `is_valid`, metric area, `total_bounds`).

## Gotchas (learned the hard way)

- `show`/`layers` take a **registry id**; `unknown source id` ⇒ it was a provider key of
  `~/.geodatacatalog/catalog.yml` ⇒ use `info --grep <x>` instead. The two namespaces are disjoint
  (`search` never sees `~/.geodatacatalog/catalog.yml`; `info`/`fetch` never see the registry).
- Never probe a service with `curl`/`owslib` "just to see" — raw `getfeature` bbox is lat/lon on
  WFS 2.0 (0 features = your axis-order bug, not missing data). `preview`/`fetch` normalise it.
- 0 features over a non-empty bbox ⇒ suspect the config first (unknown keys and empty REST
  responses are logged as warnings by `load_catalog`/`fetch`).
- Secrets: `${ENV_VAR}` in the YAML (`.env` + `load_dotenv()`); providers with `need_auth` and no
  creds are skipped with a warning. Never hardcode keys.
- Layer ids drift but resolve: `fetch`/`info(layer=…)` accept provider identifiers
  (WFS typename `ns:Layer`, STAC collection…), with close-match suggestions on error.
- STAC band names: declare `bandMapping` (asset → pivot like `wtr`/`red`) in the YAML, then
  `load(bands=["wtr"])` is provider-agnostic. `legend:` maps pixel values → labels
  (`da.attrs["legend"]`).
- Cache: key = layer-config hash + relevant request fields; `no_cache=True` / `--no-cache` for one
  call, `catalog.clear_cache()` to wipe. Failed AOI clips log a warning and return UNCLIPPED data.
- Errors: `results.errors` = `{layer_id: LayerError}` (multi-polygon: `{polygon_id: {layer_id: LayerError}}`).
  `LayerError.status` (`LayerStatus`: `OK`/`EMPTY`/`NETWORK`/`TIMEOUT`/`PARSE`/`CONFIG`/`INVALID`)
  distinguishes "no data" from "source down"/"bad config"; `results.statuses` has the status of
  every layer, `results.request_id` correlates the log lines. Async code: `await catalog.fetch_async(...)`
  (same result); sync `fetch()` delegates to it via `geodatacatalog.asyncutil.run_sync` (Jupyter-safe).
- Adding a source missing from the registry: edit `geodatacatalog/explorer/sources.yml` →
  `geodatacatalog check --id <id> --fetch` → `geodatacatalog md` (SOURCES.md is generated, never
  hand-edit it) → `geodatacatalog add <id> <layer> -o ~/.geodatacatalog/catalog.yml`.

## Repo map / dev

```
geodatacatalog/            request.py · base.py · catalog.py · config.py · results.py · settings.py
geodatacatalog/layers/     one module per protocol + plugins/   (plugin contract: PythonPluginLayer docstring)
geodatacatalog/explorer/   CLI + sources.yml registry (159 sources)
catalog.yml · geodatacatalog.config.yml   curated catalog · default settings (shipped in the wheel)
skills/geodatacatalog/     installable agent skill (SKILL.md + references/)
tests/                     offline & fast: python -m pytest -q   (<1 s) · ruff check geodatacatalog
README.md · SOURCES.md · notebooks/example.ipynb
```
