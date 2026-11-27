# Source registry (`sources.yml`) & adding a missing source

The **registry** (`geodatacatalog/explorer/sources.yml`) is the list of ~90 known
open geospatial services that `search` / `show` / `layers` / `add` / `init-catalog`
read. `SOURCES.md` is **generated** from it — never edit it by hand.

- Registry commands: `search`, `show`, `layers`, `discover`, `add`, `init-catalog`,
  `preview`, `check`, `md`.
- Your own catalog commands: `info`, `fetch`.

Resolve the live registry path (editable installs point at the repo copy):

```bash
python -c "from geodatacatalog.explorer.registry import DEFAULT_REGISTRY; print(DEFAULT_REGISTRY)"
```

## Two different YAML files — don't confuse them

| file | role | edited by |
|------|------|-----------|
| `sources.yml` | **registry** of known services (discovery) | you, by hand, then `check` |
| `~/.geodatacatalog/catalog.yml` | **your** fetchable layers (use) | `geodatacatalog add -o ~/.geodatacatalog/catalog.yml` |

Flow: `sources.yml` (a service exists) → `geodatacatalog add <id> <layer>` → `~/.geodatacatalog/catalog.yml`
(a specific layer) → `load_catalog` / `fetch`.

## `Source` schema (one YAML list item)

Validated by `Source.__post_init__` in `geodatacatalog/explorer/registry.py`.

| field | required | notes |
|-------|----------|-------|
| `id` | yes | unique slug, `[a-z0-9_]+`; used as `geodatacatalog <cmd> <id>` |
| `name` | yes | human-readable |
| `type` | yes | `stac` \| `wfs` \| `wms` \| `wcs` \| `wmts` \| `rest` \| `xyz` \| `csw` \| `registry` |
| `endpoint` | yes | service root, **no** OGC query params (`SERVICE=`, `REQUEST=`...) |
| `provider` | no | organisation |
| `coverage` | no (default `global`) | `global`, `europe`, `france`, ... |
| `themes` | no | canonical theme keywords used by `search` (any domain — imagery, boundaries, environment, climate, hazards…) |
| `auth` | no (default `none`) | `none` \| `api_key` \| `oauth` |
| `auth_url` | no | signup page (shown in SOURCES.md, clickable) — set even for `auth: none` sources whose **assets** are gated (NASA Earthdata, CDSE S3) |
| `paid` | no (default `false`) | no free tier at all |
| `test` | no | probe hints: `layer` (OGC), `collection` (STAC), `url` (rest/xyz/registry) |
| `layers` | no | curated `[{id, title}]` for REST APIs with no capabilities discovery |
| `catalog` | no | extra `search` config merged into the generated provider block (REST `queryParam`/`bboxParams`/`paginate`/`lonField`, ...) |
| `discover` | no | keyword-search config: `{"api": "ckan"\|"datagouv"\|"opendatasoft"\|"arcgis_hub"}` or `{"dataset_list": <url>}` |
| `notes` | no | free text (shown in search results + SOURCES.md detail) |
| `summary` | no | short one-liner for SOURCES.md |
| `status` | **written by `check`** | `{state, latency_ms, checked_at, detail}` |
| `fetch` | **written by `check --fetch`** | `{state, detail, layer, checked_at, count}` |

`save_registry()` drops empty optional fields and writes a stable key order +
the standard header, so round-tripping is safe.

## Workflow: add a source missing from the registry

```bash
# 1. confirm it's absent
geodatacatalog search "my theme"
grep -i "<provider>" SOURCES.md   # at the repo root / installed package

# 2. find the endpoint (meta-catalogue or provider landing page)
geodatacatalog discover <csw_source> "keyword"

# 3. append an entry to the registry (edit sources.yml by hand)
#    id/name/type/endpoint/themes/auth/test/notes  — cf. schema above

# 4. validate (raises on unknown type/auth, duplicate id)
python -c "from geodatacatalog.explorer.registry import load_registry as L; print(len(L()))"

# 5. probe -> writes status back into sources.yml, then regenerate SOURCES.md
geodatacatalog check --id my_provider --fetch
geodatacatalog md            # only if you need the Markdown refreshed without probing

# 6. wire a layer into your catalog and use it
geodatacatalog add my_provider <layer> -o ~/.geodatacatalog/catalog.yml
geodatacatalog fetch ~/.geodatacatalog/catalog.yml -l my_provider__<layer> --bbox ...
```

### Example entries

STAC (anonymous, assets auto-signed upstream):

```yaml
- id: my_stac
  name: My STAC
  type: stac
  endpoint: https://example.org/api/stac/v1
  provider: Example
  coverage: global
  themes: [satellite, imagery]
  auth: none
  test: {collection: my-collection}
  notes: What it serves; access conditions.
```

OGC WFS (with a slow first GetCapabilities):

```yaml
- id: my_wfs
  name: My WFS
  type: wfs
  endpoint: https://example.org/geoserver/wfs
  coverage: global
  themes: [water]
  auth: none
  test: {layer: ns:layer_name}
```

Ad-hoc (no registry edit) — for a genuine one-off:

```bash
geodatacatalog add my_provider ns:layer --endpoint https://... --type WFS -o ~/.geodatacatalog/catalog.yml
```
`--endpoint` requires `--type {WFS|WMS|WMTS|WCS|STAC|REST}`. Prefer a real
`source.yml` entry when the user asked for a **missing source** (reusable), and
only reach for `--endpoint` for a throwaway.

## `check` semantics

`geodatacatalog check` probes every service (`--id <id>` to narrow, `--theme` to filter, `--fetch`
to also fetch-test a layer) and writes the result back into `sources.yml`:
`status.state` ∈ `ok` / `error` / `skip`, plus `fetch.state` when `--fetch` is used.
`geodatacatalog md` regenerates `SOURCES.md` from the registry **without** probing.
