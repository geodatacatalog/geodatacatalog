"""User-tunable runtime settings, externalised in YAML — never hard-coded here.

``geodatacatalog.config.yml`` is the single source of truth for every default
value: the file at the project root is also shipped inside the package
(``geodatacatalog/geodatacatalog.config.yml`` in the wheel) and read as the
base defaults. Lookup order for the *effective* settings:

1. explicit ``path`` passed to :func:`load_settings` / ``config_path=``
2. ``$GEODATACATALOG_CONFIG`` environment variable — optional override to
   point at a file living somewhere else
3. ``./geodatacatalog.config.yml`` in the current directory (project root)
4. ``~/geodatacatalog.config.yml`` in the user's home — the global,
   always-visible place for a pip-installed user (``geodatacatalog config
   --init`` writes it there; no env var needed)
5. the packaged ``geodatacatalog.config.yml`` (built-in defaults)

A user file only needs to override the keys it changes — missing keys are
merged over the packaged defaults. See the repo-root
``geodatacatalog.config.yml`` for the documented list of keys.
"""
from __future__ import annotations

import importlib.resources
import logging
import os
from dataclasses import dataclass, fields
from functools import lru_cache
from pathlib import Path

import yaml

log = logging.getLogger(__name__)

#: Config file name looked up in the current working directory (project root).
DEFAULT_CONFIG_NAME = "geodatacatalog.config.yml"

#: Global user config, looked up in the home directory (~) from any cwd.
USER_CONFIG_PATH = "~/geodatacatalog.config.yml"

#: Environment variable pointing at the user's editable config file.
CONFIG_ENV_VAR = "GEODATACATALOG_CONFIG"

#: Name of the packaged default config file (shipped inside the wheel).
PACKAGED_CONFIG_NAME = "geodatacatalog.config.yml"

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


@lru_cache(maxsize=1)
def _packaged_defaults() -> dict:
    """The default settings, read from the packaged ``geodatacatalog.config.yml``.

    Single source of truth: no default value is hard-coded in Python. In a
    wheel the file is a package resource; in a source checkout it sits at the
    repository root (one level above this module).
    """
    try:
        ref = importlib.resources.files("geodatacatalog").joinpath(PACKAGED_CONFIG_NAME)
        if ref.is_file():
            return yaml.safe_load(ref.read_text(encoding="utf-8")) or {}
    except (OSError, ImportError, ValueError) as e:
        log.debug("packaged config resource unavailable (%s) — trying the repo root", e)
    root_copy = Path(__file__).resolve().parent.parent / PACKAGED_CONFIG_NAME
    if root_copy.is_file():
        return yaml.safe_load(root_copy.read_text(encoding="utf-8")) or {}
    raise FileNotFoundError(
        f"packaged default config '{PACKAGED_CONFIG_NAME}' not found — reinstall the package"
    )


def _normalise(data: dict) -> dict:
    """Normalise a raw settings mapping (parse human-readable sizes, expand ~)."""
    out = dict(data or {})
    if "cache_size_limit" in out:
        out["cache_size_limit"] = parse_size(out["cache_size_limit"])
    for path_key in ("catalog", "cache_dir"):
        if path_key in out:
            out[path_key] = os.path.expanduser(str(out[path_key]))
    return out


#: Default values for every Settings field, read once from the packaged YAML.
#: This is the single source of truth — no default is hard-coded below.
_DEFAULTS: dict = _normalise(_packaged_defaults())


@dataclass
class Settings:
    """Runtime knobs shared by the catalog and every layer.

    Field defaults come from the packaged ``geodatacatalog.config.yml``
    (``_DEFAULTS``) — they are not duplicated as literals here.

    Attributes:
        catalog: Default catalog file used by ``load_catalog()`` when no path
            is given (the ``catalog`` key of ``geodatacatalog.config.yml``).
        cache_dir: Default disk-cache directory (``~/.geodatacatalog/cache``).
        cache_ttl: Disk-cache time-to-live in seconds.
        cache_size_limit: Disk-cache ceiling in bytes; the cache is culled
            beyond this so it cannot fill the disk.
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
        log_level: Default logging verbosity when the library is imported in a
            plain Python script (``DEBUG``/``INFO``/``WARNING``/…). The CLI
            overrides it with ``-v``; the ``GEODATACATALOG_LOG_LEVEL``
            environment variable wins over this setting.
        progress: Live per-layer progress bars: ``auto`` (drawn only when
            stderr is a TTY), ``always`` or ``never``. The
            ``GEODATACATALOG_PROGRESS`` env var wins over this setting.
    """

    catalog: str = _DEFAULTS["catalog"]
    cache_dir: str = _DEFAULTS["cache_dir"]
    cache_ttl: int = _DEFAULTS["cache_ttl"]
    cache_size_limit: int = _DEFAULTS["cache_size_limit"]
    max_workers: int = _DEFAULTS["max_workers"]
    http_timeout: int = _DEFAULTS["http_timeout"]
    user_agent: str = _DEFAULTS["user_agent"]
    max_tiles: int = _DEFAULTS["max_tiles"]
    max_pixels: int = _DEFAULTS["max_pixels"]
    retry_attempts: int = _DEFAULTS["retry_attempts"]
    retry_delay: float = _DEFAULTS["retry_delay"]
    log_level: str = _DEFAULTS["log_level"]
    progress: str = _DEFAULTS["progress"]

    @classmethod
    def from_dict(cls, data: dict) -> Settings:
        """Build from a YAML mapping, merged over the packaged defaults.

        Unknown keys are ignored; sizes may be human-readable (``10GiB``);
        ``~`` in paths is expanded to the user's home.
        """
        known = {f.name for f in fields(cls)}
        merged = dict(_packaged_defaults())
        for key, value in (data or {}).items():
            if key in known:
                merged[key] = value
        return cls(**_normalise(merged))


def _candidate_paths(path: str | Path | None) -> list[Path]:
    """Config file candidates, in priority order (explicit path first)."""
    candidates: list[Path] = []
    if path is not None:
        candidates.append(Path(path))
    env = os.environ.get(CONFIG_ENV_VAR)
    if env:
        candidates.append(Path(env))
    candidates.append(Path.cwd() / DEFAULT_CONFIG_NAME)          # project root
    candidates.append(Path(os.path.expanduser(USER_CONFIG_PATH)))  # user home
    return candidates


def packaged_config_path() -> Path:
    """Filesystem path of the packaged default config (inside the wheel, or the
    repo root in a source checkout)."""
    try:
        ref = importlib.resources.files("geodatacatalog").joinpath(PACKAGED_CONFIG_NAME)
        p = Path(str(ref))
        if p.is_file():
            return p
    except (OSError, ImportError, ValueError):
        pass
    return Path(__file__).resolve().parent.parent / PACKAGED_CONFIG_NAME


def resolve_config_path(path: str | Path | None = None) -> Path:
    """The config file ``load_settings`` would actually read for this process.

    Order: explicit ``path`` → ``$GEODATACATALOG_CONFIG`` →
    ``./geodatacatalog.config.yml`` → ``~/geodatacatalog.config.yml`` → the
    packaged default. Tells the user exactly which file to edit.
    """
    for candidate in _candidate_paths(path):
        if candidate.is_file():
            return candidate
        if path is not None and candidate == Path(path):
            raise FileNotFoundError(f"config file not found: {path}")
    return packaged_config_path()


def materialize_config(dest: str | Path | None = None, force: bool = False) -> Path:
    """Write an editable copy of the packaged default config to ``dest``.

    ``dest`` defaults to ``~/geodatacatalog.config.yml`` — the global,
    home-visible file picked up from any working directory (pass e.g.
    ``./geodatacatalog.config.yml`` for a per-project config instead). No
    environment variable is needed; ``$GEODATACATALOG_CONFIG`` remains an
    optional override for files living elsewhere.
    """
    dest = Path(dest) if dest is not None else Path(os.path.expanduser(USER_CONFIG_PATH))
    if dest.exists() and not force:
        raise FileExistsError(f"{dest} already exists — pass force=True to overwrite")
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_text(packaged_config_path().read_text(encoding="utf-8"), encoding="utf-8")
    return dest


def load_settings(path: str | Path | None = None) -> Settings:
    """Load settings from a YAML file, merged over the packaged defaults.

    Resolution order: explicit ``path`` → ``$GEODATACATALOG_CONFIG`` →
    ``./geodatacatalog.config.yml`` → ``~/geodatacatalog.config.yml`` → the
    packaged ``geodatacatalog.config.yml``. A missing default file is not an
    error; a missing *explicit* file is.
    """
    for candidate in _candidate_paths(path):
        if not candidate.is_file():
            if path is not None and candidate == Path(path):
                raise FileNotFoundError(f"config file not found: {path}")
            continue
        with open(candidate, encoding="utf-8") as f:
            data = yaml.safe_load(f) or {}
        if not isinstance(data, dict):
            raise TypeError(f"{candidate}: expected a YAML mapping at the top level")
        return Settings.from_dict(data)
    # No user file anywhere: the packaged geodatacatalog.config.yml alone.
    return Settings.from_dict({})


@lru_cache(maxsize=1)
def default_settings() -> Settings:
    """Process-wide settings, resolved once from the default lookup chain."""
    return load_settings(None)
