# GeoDataCatalog Python API reference

```python
from geodatacatalog import load_catalog, GeoRequest
```

## `load_catalog(path=None, cache_dir=None, ..., settings=None, config_path=None)`

Loads a `catalog.yml` (YAML + `${VAR}` / `${VAR:-default}` env-var interpolation) and returns a
`GeoDataCatalog`. With **no arguments** it loads `~/.geodatacatalog/catalog.yml` with the cache dir from
`geodatacatalog.config.yml` (default `~/.geodatacatalog/cache`) — the usual call is `load_catalog()`.

```python
catalog = load_catalog()            # ~/.geodatacatalog/catalog.yml + settings defaults
catalog.info()                 # DataFrame indexed by layer_id (.loc[id] works)
catalog.info(layer="sa:Sage_FXX")      # filter: layer id or provider identifier
catalog.layers                 # dict of layer_id -> layer
catalog.select_layers(kind="VECTOR")   # ipywidgets checkbox picker (Jupyter)
catalog.clear_cache("<layer_id>")   # or clear_cache() for everything
```

Layer ids are `{provider_name}__{product_id}` (e.g. `<layer_id>`, `<stac_layer_id>`).

Providers whose required environment variables are unset are **skipped** at load time with a warning;
the rest of the catalog still works. Secrets live in `catalog.yml` as `${VAR}` and are resolved from
the environment (use `.env` + `load_dotenv()`, or `set -a; source .env; set +a`).

## `GeoRequest`

One request object, sent identically to every provider.

```python
request = GeoRequest(
    bbox=(-2.5, 43.0, 2.5, 45.5),   # EPSG:4326; or derive from aoi_gdf
    aoi_gdf=aoi,                    # GeoDataFrame: auto-bbox + clipping + multi-polygon
    crs="EPSG:2154",                # target CRS of results
    resolution=10,                  # m/pixel (auto-derived from bbox if omitted)
    datetime="2024-06-01/2024-08-31",
    cloud_cover=15,                 # max cloud % (overrides layer setting)
    bands=["red", "nir"],           # STAC band selection
    max_features=5000,              # vector feature cap
    zoom=14,                        # force WMTS/XYZ zoom
)
request.explore()                   # show AOI + bbox on a map
```

Filtering **attribute values** has no server-side equivalent: there is no `filters` parameter on
`GeoRequest`. Select rows client-side after the fetch (`gdf[gdf[col] == value]`), and use
`max_features` to cap volume (truncation is logged and flagged via `gdf.attrs["truncated"]`).

**Multi-polygon AOIs**: a multi-row `aoi_gdf` runs one sub-request per polygon (bounded concurrency)
and returns a multi-polygon `CatalogResults`. A `datetime` column gives a per-polygon time window;
an `id`/`fid`/`uid` column becomes the `polygon_id`.

## `catalog.fetch(request, layers=None, no_cache=False)`

Returns a `CatalogResults` (dict-like + fluent API). `layers` defaults to all layers.

```python
results = catalog.fetch(request, layers=["<layer_id>", "<stac_layer_id>"])
print(results)
```

## `CatalogResults`

```python
gdf   = results["<layer_id>"]            # vector  -> GeoDataFrame
da    = results["ign_wmts__foret"]          # raster  -> xarray.DataArray
items = results["<stac_layer_id>"]     # STAC    -> list[pystac.Item]

results.explore()                           # all layers on one Folium map
results.sel("ign_wmts__foret").explore()    # one layer
results.compute_stats()                     # per-polygon zonal statistics
results.export("./output")                  # geojson for vectors, GeoTIFF for rasters
results.export("./output", formats={"<layer_id>": "gpkg", "<stac_layer_id>": "nc"})

# reload later from exported files (request restored from _request.json)
results = catalog.from_files("./output")
results.compute_stats()
```

Multi-polygon mode: `results[0]` (first polygon), `results["layer_id"]` (that layer across polygons),
`results.sel("layer_id")` (filter every polygon to one layer), `results.compute_stats()` (one row/polygon).

### STAC workflow — inspect, filter, sort, then download

```python
sel = results.sel("<stac_layer_id>")    # items: date, cloud %, coverage %
(results
    .sort(by="cloud_cover")                  # or "datetime", "coverage"
    .filter(coverage=100)                    # full-AOI coverage only
    .first()                                 # keep the best item
    .load(bands=["red", "green", "blue"]))   # odc-stac -> xr.Dataset, clipped to AOI

# …or write the data to disk WITHOUT loading it in RAM — by default the AOI window only:
results.download("<stac_layer_id>", dest="output/", bands=["red"])
#   clip=True (default): COG -> clipped GeoTIFF (block-wise read: only the AOI tiles are
#   fetched via HTTP range requests), Zarr -> local clipped .zarr (chunk-wise: only the AOI
#   chunks), NetCDF -> clipped .nc; memory stays bounded by one block/chunk — the
#   granule/cube is never loaded whole.
results.download("<stac_layer_id>", dest="output/", clip=False)  # raw asset bytes, streamed
#   (also the fallback for non-clip-able formats: zipped/auth-gated archives…).
```

STAC config knobs (per product in `catalog.yml`): `cloudCover` (metadata), `cloudCoverAoi`
(actual cloud fraction over the AOI from SCL, slower/more accurate), `imageCoverageThreshold`,
`bandMapping` (map provider asset names to `red`/`nir`/... so `bands=[...]` is provider-agnostic).

## `catalog.yml` schema (essentials)

```yaml
provider_name:
    search:
        type: StacSearch        # StacSearch | WFS | WMS | WMTS | WCS | REST | OSMNX | XYZ | <plugin>.py
        api_endpoint: https://...
        need_auth: false        # true -> provider skipped when credentials missing
    auth:
        credentials:
            api_key: ${MY_API_KEY}      # ${VAR} / ${VAR:-default}
        # type: AwsAuth + s3_endpoint + aws_access_key_id/aws_secret_access_key   (S3-backed STAC)
        # no-sign-request: true                                                   (public S3)
    products:
        my_product:
            productType: <remote identifier>
            description: Human readable description
            static: true        # no time dimension -> datetime filter skipped
            # timeout: 120      # per-product; raise for slow GetCapabilities (some WFS are slow)
```

REST providers are config-driven (templated query params, pagination) — see `README.md` for the GBIF
example; use this before writing a plugin. Write a plugin (`type: my_plugin.py` next to `catalog.yml`
or in `plugin_search_dirs`) only when no standard protocol and no REST shape fits:

```python
def fetch(request, product_type, config):
    # return a GeoDataFrame, an xarray.DataArray/Dataset, or a list[pystac.Item]
```

## Caching

Every fetch is cached on disk (`diskcache`, ceiling `cache_size_limit` from the settings).
Key hashes the **layer configuration** (url, typename, legend, band_mapping…) plus the request
fields relevant to that layer (`bbox`, `crs`, `max_features`; `+ resolution/zoom` for rasters;
`+ datetime` for temporal layers). TTL = `cache_ttl` in `geodatacatalog.config.yml`.

```python
catalog = load_catalog()              # ~/.geodatacatalog/catalog.yml + settings defaults
catalog.fetch(request, no_cache=True)     # bypass for one call
catalog.clear_cache("<layer_id>")      # or clear_cache() for everything
```

## Bundled providers (highlights)

See the repo's `catalog.yml` for the curated layers and `SOURCES.md` for the explorer registry
(~160 services across all themes — imagery, elevation, boundaries, tabular APIs…).
