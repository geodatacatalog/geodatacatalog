"""User-tunable runtime settings, optionally externalised in a YAML file.

By default GeoDataCatalog looks for ``geodatacatalog.config.yml`` in the
current working directory (i.e. the project root when running a script or
notebook from there); the ``GEODATACATALOG_CONFIG`` environment variable can
point at another file, and an explicit path can be passed to
:func:`load_settings`. Every key is optional — missing keys fall back to the
defaults below.

Example ``geodatacatalog.config.yml``::

    catalog: ~/catalog.yml                   # default catalog for load_catalog()
    cache_dir: ~/.geodatacatalog/cache       # default disk-cache directory
    cache_ttl: 604800        # disk-cache TTL in seconds (default: 7 days)
    cache_size_limit: 10GiB  # disk-cache ceiling; entries are culled beyond it
    max_workers: 4           # max concurrent layers / HTTP connections
    http_timeout: 60         # per-request HTTP timeout, seconds
    max_tiles: 4096          # WMTS/XYZ mosaic ceiling in tiles (zoom auto-reduced beyond)
    max_pixels: 50000000     # WMS GetMap ceiling in pixels (image capped beyond)
    retry_attempts: 4        # network retries on timeout/429/5xx, exponential backoff
    retry_delay: 2.0         # delay before the first retry, seconds
"""
from __future__ import annotations

import os
from dataclasses import dataclass, fields
from functools import lru_cache
from pathlib import Path

#: Default config file name, looked up in the current working directory.
DEFAULT_CONFIG_NAME = "geodatacatalog.config.yml"

#: Previous config file name, still honoured as a fallback.
LEGACY_CONFIG_NAME = "geodatacatalog.yml"

#: Environment variable pointing at an alternative config file.
CONFIG_ENV_VAR = "GEODATACATALOG_CONFIG"

#: Default locations. The catalog lives directly in the home directory so the
#: user sees and edits it; the cache stays in a dot-directory (it is bulky).
DEFAULT_CATALOG = "~/catalog.yml"
DEFAULT_CACHE_DIR = "~/.geodatacatalog/cache"

_SIZE_SUFFIXES = {
    "kib": 1024, "mib": 1024**2, "gib": 1024**3, "tib": 1024**4,
    "kb": 1000, "mb": 1000**2, "gb": 1000**3, "tb": 1000**4,
    "b": 1,
}


def parse_size(value) -> int:
    """Parse a byte size: a number passes through, ``"10GiB"``/``"512MiB"``/``"1GB"`` are expanded."""
    if isinstance(value, bool):
        raise TypeError(f"not a size: {value!r}")
    if isinstance(value, (int, float)):
        return int(value)
    s = str(value).strip().lower().replace("_", "").replace(" ", "")
    for suffix in sorted(_SIZE_SUFFIXES, key=len, reverse=True):
        if s.endswith(suffix):
            return int(float(s[: -len(suffix)]) * _SIZE_SUFFIXES[suffix])
    return int(float(s))


@dataclass
class Settings:
    """Runtime knobs shared by the catalog and every layer.

    Attributes:
        catalog: Default catalog file used by ``load_catalog()`` when no path
            is given (default: ``~/catalog.yml``, directly visible in the home).
        cache_dir: Default disk-cache directory (default:
            ``~/.geodatacatalog/cache``). ``~`` is expanded to the user home.
        cache_ttl: Disk-cache time-to-live in seconds (default 7 days).
        cache_size_limit: Disk-cache ceiling in bytes (default 10 GiB); the
            cache is culled beyond this so it cannot fill the disk.
        max_workers: Max concurrent layers / HTTP connections.
        http_timeout: Per-request HTTP timeout in seconds (async session).
        user_agent: User-Agent header sent to data servers.
        max_tiles: Max tiles in a WMTS/XYZ mosaic; the zoom is automatically
            reduced beyond this so a big bbox cannot exhaust memory.
        max_pixels: Max pixels of a single WMS GetMap image; the requested
            size is capped beyond this (coarser resolution, same extent).
        retry_attempts: Network retries on timeout/connection errors and
            HTTP 429/5xx, with exponential backoff.
        retry_delay: Delay before the first retry, in seconds.
    """

    catalog: str = DEFAULT_CATALOG
    cache_dir: str = DEFAULT_CACHE_DIR
    cache_ttl: int = 7 * 86400
    cache_size_limit: int = 10 * 1024**3
    max_workers: int = 4
    http_timeout: int = 60
    user_agent: str = "geodatacatalog (https://pypi.org/project/geodatacatalog/)"
    max_tiles: int = 4096
    max_pixels: int = 50_000_000
    retry_attempts: int = 4
    retry_delay: float = 2.0

    def __post_init__(self):
        # Paths may carry a leading ~ — expand it to the user's home.
        self.catalog = os.path.expanduser(self.catalog)
        self.cache_dir = os.path.expanduser(self.cache_dir)

    @classmethod
    def from_dict(cls, data: dict) -> Settings:
        """Build from a YAML mapping; unknown keys are ignored, sizes may be human-readable."""
        known = {f.name for f in fields(cls)}
        kwargs = {}
        for key, value in (data or {}).items():
            if key not in known:
                continue
            if key == "cache_size_limit":
                value = parse_size(value)
            kwargs[key] = value
        return cls(**kwargs)


def load_settings(path: str | Path | None = None) -> Settings:
    """Load settings from a YAML file, falling back to defaults when absent.

    Resolution order: explicit ``path`` → ``$GEODATACATALOG_CONFIG`` →
    ``./geodatacatalog.config.yml`` (then the legacy ``./geodatacatalog.yml``)
    in the current directory → built-in defaults. A missing default file is
    not an error; a missing *explicit* file is.
    """
    import yaml

    candidates: list[Path] = []
    if path is not None:
        candidates.append(Path(path))
    env = os.environ.get(CONFIG_ENV_VAR)
    if env:
        candidates.append(Path(env))
    candidates.append(Path.cwd() / DEFAULT_CONFIG_NAME)
    candidates.append(Path.cwd() / LEGACY_CONFIG_NAME)

    for candidate in candidates:
        if not candidate.is_file():
            if path is not None and candidate == Path(path):
                raise FileNotFoundError(f"settings file not found: {path}")
            continue
        with open(candidate, encoding="utf-8") as f:
            data = yaml.safe_load(f) or {}
        if not isinstance(data, dict):
            raise TypeError(f"{candidate}: expected a YAML mapping at the top level")
        return Settings.from_dict(data)
    return Settings()


@lru_cache(maxsize=1)
def default_settings() -> Settings:
    """Process-wide settings, resolved once from the default lookup chain."""
    return load_settings(None)
