"""GeoDataCatalog — fetch heterogeneous geospatial sources through one catalog.

Aggregate WFS, WMS, WMTS, WCS, STAC, OSM, REST APIs and custom Python plugins
behind a single YAML configuration, with disk caching, parallel download and
normalised outputs (GeoDataFrame, xarray, pystac items).

Quickstart::

    from geodatacatalog import load_catalog, GeoRequest

    catalog = load_catalog()   # the `catalog` setting
    request = GeoRequest(bbox=(1.42, 43.56, 1.46, 43.59),
                         datetime="2024-06-01/2024-08-31")
    results = catalog.fetch(request, layers=["ign__communes"])
"""
import logging
import os

from .aoi import geocode_aoi
from .base import BaseLayer, LayerConfigError, LayerError, LayerKind, LayerResult, LayerStatus
from .catalog import GeoDataCatalog, LayerSelection
from .config import load_catalog
from .request import GeoRequest
from .results import CatalogResults
from .settings import Settings, load_settings, materialize_config, resolve_config_path

__version__ = "0.1.0"


def _configure_default_logging() -> None:
    """Show the library's progress logs in a plain Python script.

    The CLI already calls ``logging.basicConfig`` (with ``-v`` for INFO), and
    applications that configure their own logging must keep full control — so
    a handler is installed only when *neither* the ``geodatacatalog`` logger
    *nor* the root logger has any handler (the default ``logging.lastResort``
    does not count). Level resolution: ``$GEODATACATALOG_LOG_LEVEL`` env var →
    ``log_level`` setting in geodatacatalog.config.yml → ``INFO``.
    """
    pkg_logger = logging.getLogger("geodatacatalog")
    if pkg_logger.handlers or logging.getLogger().handlers:
        return
    level_name = os.environ.get("GEODATACATALOG_LOG_LEVEL")
    if not level_name:
        try:
            from .settings import default_settings
            level_name = default_settings().log_level
        except Exception:  # settings must never break the import
            level_name = "INFO"
    level = getattr(logging, str(level_name).upper(), logging.INFO)
    from .progress import make_handler
    pkg_logger.addHandler(make_handler(level=level))
    pkg_logger.setLevel(level)
    pkg_logger.propagate = False  # avoid duplicates if the root gets handlers later


_configure_default_logging()

__all__ = [
    "BaseLayer",
    "CatalogResults",
    "GeoDataCatalog",
    "GeoRequest",
    "LayerConfigError",
    "LayerError",
    "LayerKind",
    "LayerResult",
    "LayerSelection",
    "LayerStatus",
    "Settings",
    "__version__",
    "geocode_aoi",
    "load_catalog",
    "load_settings",
    "materialize_config",
    "resolve_config_path",
]
