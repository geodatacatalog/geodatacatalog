---
name: geodatacatalog
description: Use for ANY geospatial data need — finding, sourcing, fetching or downloading vector, raster, satellite, or geographic tabular data (WFS, WMS, WMTS, WCS, STAC, OSM, REST APIs, custom plugins). Also use to configure a catalog.yml or browse open geospatial sources. Triggers: any request to find, source, fetch or download geospatial data (vector, raster, imagery, tabular), in any language — e.g. "données de …", "données géo", bbox, AOI, emprise, "télécharger des données", or a named theme/place. Prefer this over ad-hoc owslib / pystac-client / osmnx / curl / requests / hand-written geopandas downloads.
---

# GeoDataCatalog

Unified access to ~90 curated open geospatial services (WFS/WMS/WMTS/WCS/STAC/OSM/REST/plugins)
via one YAML config, normalised outputs (`GeoDataFrame`, `xarray`, `pystac.Item`), disk cache and parallel fetch.

## Canonical catalog — do not create new catalog.yml files

There is **one** personal catalog, and the agent **must always use and extend it**:

```
~/.geodatacatalog/catalog.yml      cache: ~/.geodatacatalog/cache
```

- Never create a new `catalog.yml` anywhere else (no `./catalog.yml`, no per-task files).
- Add or merge layers into it: `geodatacatalog add <source> <layer>` (writes the configured catalog;
  `--stdout` prints the block, `-o` targets another file).
- Inspect it: `geodatacatalog info` (or `geodatacatalog info ~/.geodatacatalog/catalog.yml`).
- Fetch from it: `geodatacatalog fetch -l <layer> --bbox ...` (catalog and cache dir default to the settings below).
- In Python: `load_catalog()` — no arguments needed, it loads `~/.geodatacatalog/catalog.yml` with the default cache dir.

## Settings — `geodatacatalog.config.yml` (single source of truth)

Runtime defaults (cache dir/TTL/size, workers, timeouts, tile/pixel guards, retries) live in
**one YAML file**, looked up in this order: explicit path → `$GEODATACATALOG_CONFIG` (optional
override) → `./geodatacatalog.config.yml` (project) → `~/geodatacatalog.config.yml` (home, any
cwd) → the copy packaged inside the wheel. Edit it once:

```bash
geodatacatalog config            # which file is in effect + effective values
geodatacatalog config --init     # write an editable copy to ~/geodatacatalog.config.yml
```

## Non-negotiable rule

For **any** geospatial data need, use `geodatacatalog` **first**:

1. Before searching the registry, check the canonical catalog — it is the user's curated,
   already-validated, mostly-cached subset:
   `geodatacatalog info ~/.geodatacatalog/catalog.yml --grep "<theme>"`.
   **`search` reads only the registry (`sources.yml`) and knows nothing about `~/.geodatacatalog/catalog.yml`;
   it never ranks an already-configured layer higher.** So the catalog-first check is mandatory,
   not optional — otherwise recurring requests are slow and get re-added as duplicates.
2. Then search the registry (`geodatacatalog search "<theme>"`) for whatever is still missing.
3. Before writing any raw access code (owslib, pystac-client, osmnx, curl, requests, direct S3/HTTP),
   exhaust steps 1–2.
4. Only fall back to bespoke code when the source is genuinely absent from the registry **and** from meta-catalogues (`discover`). In that case, prefer adding it as an ad-hoc service (`geodatacatalog add <name> <layer> --type ... --endpoint ...`) or a plugin, so it is reusable.

Never invent flags, layer ids, or `catalog.yml` fields — always confirm against live tool output (see `references/cli.md`, `references/api.md`).

## Several candidate layers → ask the user (don't pick silently)

When `search` / `layers` / `discover` return **more than one plausible layer** for the request
(different providers, resolutions, vintages, themes, vector vs raster…), **stop and ask the user
which one they want** before fetching or adding anything — with a **recommendation**.

- Use the `question` tool (or a short numbered list in the reply): one option per candidate,
  and put your **recommended** candidate **first**, labelled `(Recommended)`.
- Each option: layer id, provider, what it is (theme/type), and the practical difference
  (resolution/scale, vintage/frequency, coverage, licence, fetch weight, schema richness).
- State the recommendation in one line: *"I recommend X because …"* — grounded in the actual
  request (AOI size → 10 m vs 100 m, need for dates → STAC, need for attributes → vector, etc.).
- Keep it short: 2–5 options max, pre-filtered (drop the duplicates/dead ones yourself).
- **Flag each candidate's catalog status**: `already configured in ~/.geodatacatalog/catalog.yml (cached)` vs
  `not yet configured (would need add)`. When two candidates are otherwise equivalent, prefer the
  configured one and say so — it fetches immediately and hits the disk cache on repeat requests.
- **Skip the question only if** the user's prompt explicitly says to decide for them
  ("choisis pour moi", "au plus adapté", "you pick", "no need to ask", …). In that case pick the
  best option, say in one line **what you chose and why**, and proceed.

Ask *before* a costly step (`add` into `~/.geodatacatalog/catalog.yml`, full fetch, multi-layer download), not
after. If candidates look equivalent, prefer the one already in `~/.geodatacatalog/catalog.yml` (cheaper, cached)
and mention it.

## Choosing a source: scope fit + English keywords

`search` already scans the whole registry — the work is in **choosing** well.

- **Always search the English keyword too**, or instead of the local-language one: registry notes
  are bilingual but English keywords are more stable. Query in English first, then locally.
- **This applies to `search` AND `discover`.** Run at least one English query against the registry
  and a meta-catalogue, even when the local-language query already returned hits — local-language
  queries often surface only national/regional items and miss the global ones.
- **Read the `coverage` column first.** Global is not "better", it is *broader*; national is finer.
  Pick the finest source that covers the AOI (national → continental → global).
  `search "<kw>" --coverage <scope>` keeps that scope **and** global sources; the `coverage:` facet
  line under the results shows how many candidates are national vs global at a glance.
- **Prefer a ready-made polygon to an assembly**: if a source already ships the zone as one
  feature (even a coarse-looking global one), take it before unioning sub-units.
- If a fetch returns 0 features over a non-empty bbox, suspect the **config** (wrong bbox key
  spelling, missing spatial filter) before concluding the data is absent — the log now warns on
  unknown keys and on empty REST responses.

## Decision tree (discover → configure → use)

```
Need data for a theme/area?
├─ Is it already in the canonical catalog?  → geodatacatalog info ~/.geodatacatalog/catalog.yml [--grep X]
│                                              then  geodatacatalog fetch ~/.geodatacatalog/catalog.yml -l <id> ...
└─ No → find the source
     ├─ geodatacatalog search "<keyword EN/local>"   # try the English keyword too
     ├─ geodatacatalog show <source>                # details + how to access
     ├─ geodatacatalog layers <source> [--grep X]   # exact layer/collection ids
     ├─ geodatacatalog discover <csw_source> "<kw>" # meta-catalogue (services not in registry)
     ├─ several good candidates? → ASK the user (+ recommendation)  ← see section above
     ├─ geodatacatalog preview <source> <layer> --bbox ...   # sanity-check one layer
     └─ geodatacatalog add <source> <layer> -o ~/.geodatacatalog/catalog.yml # generate/merge into the canonical file
```
(`init-catalog` also takes `-o ~/.geodatacatalog/catalog.yml` but prefer targeted `add` to avoid overwriting it.)

Commands that operate on the **registry** (discovery/config): `search`, `show`, `layers`, `discover`,
`add`, `init-catalog`, `preview`, `check`, `md`.
Commands that operate on **your catalog.yml** (use): `info`, `fetch`.

⚠️ The two namespaces are disjoint: `search`/`layers`/`discover` never look at `~/.geodatacatalog/catalog.yml`
(no ranking bonus, no dedupe), and `info`/`fetch` never look at the registry. Any discovery step
therefore needs the catalog grep (`info --grep`) *and* the registry search, then a manual
reconciliation of the two lists.

The CLI is on PATH (`geodatacatalog`). Fallback if not found: `python -m geodatacatalog.explorer.cli`.

### Getting to the right layer without wasted calls

- **`--grep X`, never `--grep -i X`** → argparse eats `-i` (`expected one argument`). `--grep` already
  matches case-insensitively on `info`/`layers` (accents are not normalised: try both spellings).
- **`info --grep` also matches `description:`.** The description column is truncated in the table;
  when a single layer matches, its full text is printed below. That is where curated hints live, so
  grep it before concluding a source is absent (`geodatacatalog info ~/.geodatacatalog/catalog.yml --grep <kw>` or
  `grep -n -B3 -A8 -i "<kw>" ~/.geodatacatalog/catalog.yml`).
- **`show <x>` / `layers <x>` need a *registry* id.** If `show` says `unknown source id`, `<x>` is
  probably a **provider key of `~/.geodatacatalog/catalog.yml`** instead (same spelling, different namespace): fall
  back to `info --grep <x>` / grep the YAML, not `show`.
- **`search` scores `name`/`notes`/`provider`/`id`, default `--limit 15`.** A themed query can miss
  a source whose notes use different wording: retry with a more domain-specific noun and a bigger
  `--limit` before falling back to `discover`.
- **Need the columns/schema? `preview <source> <layer> --bbox ...`.** One call gives the
  attribute list with sample values, the feature count and a Folium map (`preview.html`). `layers`
  only lists ids/titles — that is *not* a reason to inspect the service by hand.
- **Never probe a service with `owslib`/`curl` "just to see"** — neither for the schema nor for the
  bbox axis order. `preview` and `fetch` handle both. `GeoRequest(bbox=...)` and `--bbox` are always
  **lon/lat (EPSG:4326)**; WFS 2.0 natively defaults to **lat/lon**, so a raw `getfeature` returning
  0 features is your own axis-order bug, not missing data. Do not "fix" it outside the tool and then
  conclude the layer is empty or needs a manual swap.
- **Layer ids drift, but `fetch` resolves aliases.** `add` derives ids from the product key
  (`{provider}__{product}`) while the YAML may be edited later. `fetch`/`catalog.fetch` accept the
  provider identifier as well (WFS typename `ns:Layer`, STAC collection, WMS/WMTS layer, WCS
  coverage), with or without the `ns:` prefix, and raise `ValueError` listing close matches
  (`catalog.resolve_layer_id(name)`) instead of silently skipping. Still re-read
  `geodatacatalog info ~/.geodatacatalog/catalog.yml` before scripting an id.

## Recipe — AOI = one named feature (administrative unit, named basin, zone…)

Many layers carry the named boundaries you want as **one attribute value in a national layer**
(e.g. a named zone in a zones layer). Attributes are **not**
filtered server-side (see Pitfalls), so: fetch a generous bbox, mask the name column locally,
validate, export. Never rebuild a named area by unioning smaller units if a named polygon exists.

```bash
geodatacatalog search "<theme>" --limit 20            # find the source
geodatacatalog show <source>                          # notes often give the name/id field
geodatacatalog info ~/.geodatacatalog/catalog.yml --grep <source>     # exact current layer id
```

```python
from pathlib import Path
from geodatacatalog import load_catalog, GeoRequest

LAYER = "<provider>__<product>"                       # from the info output, not from memory
cat = load_catalog()   # ~/.geodatacatalog/catalog.yml + ~/.geodatacatalog/cache by default
res = cat.fetch(GeoRequest(bbox=(minx, miny, maxx, maxy), crs="EPSG:2154"), layers=[LAYER])

gdf = res[LAYER]
print(gdf.columns.tolist())                           # find the name column
name_col = "<name_column>"
aoi = gdf[gdf[name_col].str.strip().str.casefold() == "<value>"]
aoi.to_file("out.gpkg", layer="aoi", driver="GPKG")
aoi.to_crs(4326).to_file("out.geojson", driver="GeoJSON")
```

Always sanity-check before delivering: number of features (1 expected), `geometry.is_valid`,
projected area in a metric CRS, and the EPSG:4326 `total_bounds`. Name columns are often noisy
(`str.strip().str.casefold()`, or a `contains` match when the layer uses variants).

## Python API (fetch, then process)

```python
from geodatacatalog import load_catalog, GeoRequest

catalog = load_catalog()        # ~/.geodatacatalog/catalog.yml, cache ~/.geodatacatalog/cache (settings defaults)
catalog.info()                                  # DataFrame of available layers

request = GeoRequest(
    bbox=(1.42, 43.56, 1.46, 43.59),            # EPSG:4326, or use aoi_gdf= to auto-bbox + clip
    crs="EPSG:2154", resolution=10,
    datetime="2024-06-01/2024-08-31",
)
results = catalog.fetch(request, layers=["<layer_id>"])   # no_cache=True to bypass cache
results["<layer_id>"]        # GeoDataFrame  (vector)
results.explore()            # Folium map
results.export("./output")   # geojson/gpkg/shp/tif/nc
```

See `references/api.md` for `GeoRequest` fields, `CatalogResults` fluent API and the STAC workflow.

## Adding a source that is missing from the registry

`search` / `show` read the **registry** (`sources.yml`, ~90 curated services).
When the user asks for a source that returns *no match*, do **not** stop and do
**not** write raw requests code. Extend the registry, then wire it into the catalog:

1. **Confirm it is really absent** (before adding a duplicate):
   `geodatacatalog search "<keyword>"` and check `SOURCES.md` (repo root / installed package).
2. **Find its endpoint.** Prefer a meta-catalogue: `geodatacatalog discover <csw_source> "<kw>"`
   (a `type: csw` source), or the provider's own STAC/OGC landing page.
3. **Append an entry to the registry** `geodatacatalog/explorer/sources.yml`
   (or an editable copy; resolve the live path with
   `python -c "from geodatacatalog.explorer.registry import DEFAULT_REGISTRY; print(DEFAULT_REGISTRY)"`).
   Minimal shape — see `references/sources.md` for every field:

   ```yaml
   - id: my_provider
     name: My Provider
     type: stac            # stac | wfs | wms | wcs | wmts | rest | xyz | csw | registry
     endpoint: https://... # service root, no OGC query params
     provider: Org
     coverage: global
     themes: [satellite, water]
     auth: none            # none | api_key | oauth  (+ auth_url for the signup page)
     test: {collection: my-collection}   # or {layer: ns:layer} for OGC
     notes: What it serves and how to access it.
   ```
4. **Validate the entry** (catches typos, unknown `type`/`auth`):
   `python -c "from geodatacatalog.explorer.registry import load_registry; print(len(load_registry()))"`.
5. **Probe it** so `SOURCES.md` gets a real status + fetch column:
   `geodatacatalog check --id my_provider --fetch` (writes status back to `sources.yml`),
   then `geodatacatalog md` if you only need the Markdown regenerated.
6. **Turn it into a catalog layer** and use it:
   `geodatacatalog add my_provider <layer> -o ~/.geodatacatalog/catalog.yml` then `geodatacatalog fetch ...`.

Notes:
- `add --endpoint <url> --type <T>` configures an **ad-hoc** service without touching
  the registry — fine for a one-off, but if the user asked for a *missing source*,
  adding it to `sources.yml` is the reusable answer they want.
- `SOURCES.md` is **generated** — never hand-edit it; edit `sources.yml` and regenerate.
- Ask before writing to the shared registry if you are not sure the source belongs
  there (licensed/paid, or really just a one-off).

## Pivot band names & class legends (write provider-agnostic code)

Never hardcode a provider asset key or a class value in Python. Declare them in the catalog and
use the pivot names / legend labels instead.

**`bandMapping` = provider asset -> pivot/common name.** The pivot is the same
string on every provider, so `bands=["<pivot>"]` works everywhere:

```yaml
my_provider:
  products:
    my_product:
      productType: <collection-or-id>
      bandMapping:
      - <asset_key>: <pivot>   # asset key -> pivot name (e.g. red, nir, or a theme-specific one)
```

```python
res = cat.fetch(req, layers=["my_provider__my_product"])
ds  = res.sel("my_provider__my_product").load(bands=["<pivot>"])   # pivot, not the raw asset key
```

- `load(bands=[...])` resolves pivots via `eo:common_name` (odc-stac).
- `layer.download(bands=[...])` also accepts **either** the pivot name **or** the
  raw asset key (it resolves through `bandMapping`). Prefer `.sel(layer).load(bands=[...])`
  + xarray over `layer.download()` unless you really need files on disk without a RAM load.
  `download()` clips to the request AOI **by default** (`clip=True`): COG → clipped GeoTIFF,
  Zarr → local clipped `.zarr` (block/chunk-wise, so only the AOI tiles/chunks are fetched
  and memory stays bounded), NetCDF → clipped `.nc`. `clip=False` fetches the provider's
  exact raw bytes, streamed (no reprojection/mosaic) — also the fallback for non-clip-able
  formats (zipped/auth-gated archives…).

**`legend` = pixel value -> category label**, attached to `da.attrs["legend"]` so
you never re-declare classes in code:

```yaml
my_provider:
  products:
    my_categorical_product:
      productType: <collection>
      legend:
        1: <class label A>
        2: <class label B>
```

```python
da = res.sel("my_provider__my_categorical_product").load()
leg = da.attrs["legend"]                 # {1: {"label": "<class label A>"}, ...}
cls = next(v for v, e in leg.items() if e["label"] == "<class label A>")   # -> 1
```

- Two accepted shapes: `{value: label}` / `{value: {label, color}}` for categorical
  rasters (STAC integer classes), and the WMS/WMTS legacy `{hex_color: label}`
  (value = 1-based position of the entry).
- On the WMS/WMTS/XYZ path a `legend` additionally **reclassifies** the RGBA tile
  into a categorical band; on STAC it is only attached as the `legend` attribute.

## Pitfalls / conventions

- **Config key spelling**: `catalog.yml` keys accept both camelCase and snake_case
  (`bboxParams` / `bbox_params`, `dataKey` / `data_key`). An unknown key is reported as a warning
  by `load_catalog()` instead of being silently ignored — read those warnings after generating a
  config.

- **Validate before use**: `add`/`init-catalog` write configs validated by `load_catalog()`. Extend the
  single canonical `~/.geodatacatalog/catalog.yml` (merge with `add ... -o ~/.geodatacatalog/catalog.yml`); never spawn a new catalog file.
- **0 features from hand-written OGC code ≠ absent data.** geodatacatalog normalises the bbox axis
  order (lon/lat in, lat/lon on the wire); `owslib.getfeature(bbox=...)` does not. Some servers also
  reject `outputFormat=application/json` (e.g. SANDRE). Both traps disappear with `preview`/`fetch`:
  if raw code returns nothing, suspect the raw code first.
- **Slow GetCapabilities**: some WFS need `timeout: 120` (or more) per product; the default
  60 s layer timeout can fail on first fetch.
- **Cache**: disk cache keyed on layer+bbox+crs+resolution+datetime+bands+cloud_cover+max_features+sort_by+zoom.
  Use `no_cache=True` / `--no-cache` for one call, `catalog.clear_cache("layer")` to reset.
- **`GeoRequest` has no attribute filter**: selection on attribute values (a name column, a code,
  `INSEE_COM`, …) happens **client-side** after the fetch (`gdf[gdf[col] == value]`), or is capped
  with `max_features`. `fetch` likewise has no attribute/column option — for "exactly this named
  feature" use the API recipe above. When `max_features` truncates, a warning is logged and the
  frame carries `gdf.attrs["truncated"] = True`.
- **Secrets**: never hardcode. Use `${VAR}` in `catalog.yml`; load with `.env` (`set -a; source .env; set +a`)
  or `load_dotenv()`. Providers with missing credentials are skipped, the rest still works.
- **Outputs**: vector → `GeoDataFrame`; raster → `xarray.DataArray/Dataset`; STAC → `list[pystac.Item]`
  (inspect/filter/sort *then* `.load(bands=[...])`).
- **Multi-polygon AOI**: a multi-row `aoi_gdf` runs one sub-request per polygon (per-polygon `datetime`
  column supported) and returns a multi-polygon `CatalogResults`.
- **AOI clipping** is automatic when you pass `aoi_gdf` / `--aoi`.
- Vector tiles (MVT/PBF) are not fetchable via geodatacatalog — style them with MapLibre/folium instead.

## References

- `references/cli.md` — every command and option (registry + catalog.yml).
- `references/api.md` — Python API: `load_catalog`, `GeoRequest`, `CatalogResults`, catalog.yml schema.
- `references/sources.md` — source registry (`sources.yml`) schema + add-a-missing-source workflow.

Bundled data catalogue: `SOURCES.md` in the GeoDataCatalog repo root (or installed package).
