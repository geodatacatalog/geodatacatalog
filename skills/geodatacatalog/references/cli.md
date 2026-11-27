# geodatacatalog CLI reference

Global flags: `-v/--verbose` (info logging), `--debug` (DEBUG + log every HTTP request),
`--registry <path>` (custom `sources.yml`; default: the bundled registry).

Fallback invocation if not on PATH: `python -m geodatacatalog.explorer.cli <command>`.

## Discovery / configuration (operate on the source registry)

### `search` — FR/EN thematic search
```
geodatacatalog search "<keyword>"
geodatacatalog search <keyword> --coverage <scope> --limit 15
```
Options: `query` (positional), `--coverage {france|europe|global...}`, `--limit` (default 15).
Query matches French or English keywords across the ~90 curated sources.

### `show` — a source's details + how to access it
```
geodatacatalog show <source_id>
```
Prints type, provider, coverage, themes, endpoint, auth, status, notes and the next commands.
Use it especially for meta-catalogues and download/registry sources.

`<source>` must be a **registry id**. `unknown source id` usually means the string is a **provider
key of `~/.geodatacatalog/catalog.yml`** instead — same spelling, different namespace (the two often coincide, but
not always). Then use `geodatacatalog info ~/.geodatacatalog/catalog.yml --grep <x>` / grep the YAML instead of
`show`/`layers`.

### `layers` — list a source's layers/collections
```
geodatacatalog layers <source_id> --grep <kw>
geodatacatalog layers earth_search --limit 50
```
Options: `source` (positional), `--grep`, `--limit` (default 50).
Outputs `id  title`, where `id` is the exact value to pass to `add`/`preview`.

### `discover` — search a meta-catalogue by keyword
```
geodatacatalog discover <meta_catalogue_source> "<keyword>"
geodatacatalog discover <dataset_catalogue> "<keyword>"
geodatacatalog discover <meta_catalogue_source> "<keyword>" --bbox <minx,miny,maxx,maxy> --limit 20
```
Options: `source` (a meta-catalogue source id), `query`, `--bbox minx,miny,maxx,maxy` (EPSG:4326),
`--limit` (default 20).
Finds services not in the registry; results give service URLs to feed into `add --endpoint`.

### `add` — add layers to a catalog.yml (creates/merges)
```
geodatacatalog add <source_id> <layer>                        # writes the configured catalog
geodatacatalog add <source_id> <layer> -o other.yml           # explicit target
geodatacatalog add <name> <layer> --type WFS --endpoint https://...
```
Options: `source` + `layers...` (positional); for ad-hoc services: `--type {WFS|WMS|WMTS|WCS|STAC|REST}`
and `--endpoint <url>` (both required together), `--auth {none|api_key|oauth}`.
`-o/--output` defaults to the `catalog` setting (never a hard-coded path); `--stdout` prints the
YAML block instead of writing.
Generated blocks are validated with `load_catalog()` before being written.

### `init-catalog` — full catalog from a theme
```
geodatacatalog init-catalog --theme <theme> -o ~/.geodatacatalog/catalog.yml
geodatacatalog init-catalog --theme <theme> --coverage <scope> -o ~/.geodatacatalog/catalog.yml
```
Options: `--theme` (repeatable), `--coverage <scope>`, `--include-failing`, `-o/--output`
(default: the `catalog` setting), `--force` (overwrite an existing file).

### `preview` — fetch one layer on a small bbox → Folium HTML
```
geodatacatalog preview <source_id> <layer> --bbox <minx,miny,maxx,maxy> --open
geodatacatalog preview <source_id> <layer> --datetime <YYYY-MM-DD/YYYY-MM-DD> -o preview.html
```
Options: `source`, `layer`, `--bbox` (a small default test extent is used when omitted), `--datetime`,
`-o/--output` (default `preview.html`), `--open`.

### `check` / `md` — health-check the registry
```
geodatacatalog check                 # probe every service, update sources.yml + SOURCES.md
geodatacatalog check --id <source_id> --fetch
geodatacatalog md                    # regenerate SOURCES.md without probing
```
`check` options: `--theme` (repeatable), `--id` (repeatable), `--timeout` (default 20),
`--concurrency` (default 10), `--fetch` (fetch-test layers), `--max-layers` (default 1),
`--bboxes <path>` (dump test AOIs as GeoJSON).
(These are maintenance commands — rarely needed for a data request.)

## Use (operate on your catalog.yml)

**Canonical file: `~/.geodatacatalog/catalog.yml` (cache `~/.geodatacatalog/cache`).** Always target it; never
create a new catalog elsewhere. The `catalog` positional and `--cache-dir` are now **optional**:
without them the commands use the `catalog` / `cache_dir` settings of `geodatacatalog.config.yml`
This *is* the single source of truth: no command hard-codes the path — so plain `geodatacatalog info` /
`geodatacatalog fetch ...` already hit the canonical file. `--plugin-dir` (repeatable) adds extra
dirs for `.py` plugins.

## Settings — `config`
```
geodatacatalog config              # which config file is in effect + effective values
geodatacatalog config --init [PATH]  # write an editable copy of the defaults
                                     # (default PATH: ~/geodatacatalog.config.yml)
```
Lookup order: explicit path → `$GEODATACATALOG_CONFIG` → `./geodatacatalog.config.yml` →
`~/geodatacatalog.config.yml` → packaged default inside the wheel.

### `info` — list the layers of a catalog.yml
```
geodatacatalog info catalog.yml
geodatacatalog info --grep <kw> --kind VECTOR
```
Options: `--grep` (any column, including `description`), `--kind {VECTOR|RASTER|STAC_ITEMS}`.

Gotchas:
- `--grep -i X` **fails** (argparse: `expected one argument`). Use `--grep X`; matching already
  matches case-insensitively on `info`/`layers` (accents are not normalised: try both spellings).
- The `description` column is truncated to ~70 chars in the table; with a single matching row the
  full text is printed underneath.
- `-l`/`--layer` accepts the layer id **or** the provider identifier (WFS typename, STAC
  collection, WMS/WMTS layer, WCS coverage), with or without its `ns:` prefix. Unknown names fail
  with close-match suggestions instead of being skipped.

### `fetch` — fetch layers from a catalog.yml and export
```
geodatacatalog fetch -l <layer_id> --bbox <minx,miny,maxx,maxy> \
                     -o out --explore map.html --open
geodatacatalog fetch catalog.yml --aoi zones.geojson --datetime 2024-06-01/2024-08-31 \
                     --crs EPSG:2154 --resolution 10 --format gpkg -o out
```
Options:
- `-l/--layer` (repeatable; default: all layers)
- `--bbox minx,miny,maxx,maxy` (EPSG:4326; a small default test extent is used when omitted)
- `--aoi <vector file>` (geojson/gpkg; overrides `--bbox`, enables clipping)
- `--datetime` (e.g. `2024-06-01/2024-08-31`)
- `--crs` (default `EPSG:3857`), `--resolution` (m/pixel, raster)
- `-o/--output <dir>` (export results), `--format {gpkg|geojson|shp|tif|nc}` (all layers)
- `--explore <html>` (save Folium map), `--explore-full` (embed full geometries/all columns),
  `--open`
- `--no-cache` (bypass the disk cache)

## AI-assisted (optional)

`chat` (one-shot or REPL), `aoi` (NL area → candidate AOI GeoJSON), `fetch-aoi` (AOI + NL request →
relevant layers, optionally fetch/export). These need an AI key (`MISTRAL_API_KEY` free, or
`ANTHROPIC_API_KEY` with `pip install "geodatacatalog[ai]"`). Not required for normal use.
