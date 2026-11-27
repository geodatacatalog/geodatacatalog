"""Live progress display for parallel fetches — one self-refreshing bar per layer.

In an interactive terminal (stderr is a TTY), every layer being fetched gets
its own line with a bar and a growing feature count, refreshed **in place**
(ANSI cursor moves) instead of printing a new line per download chunk — so N
layers fetched in parallel stay readable. Log records emitted while bars are
displayed are routed through :class:`BarAwareHandler`, which erases the bars,
writes the log line, then repaints the bars — so logs never corrupt the frame
(no duplicated bars).

In a non-interactive context (pipe, background process, CI log) nothing is
drawn per chunk; use the regular INFO milestone logs instead (see
:mod:`geodatacatalog.layers.wfs`).

The absolute counter and a smoothed rate (items/s) are **always** shown; the
total (and hence the %) appears only when the server advertises it — many WFS
servers omit ``numberMatched``, and it may only show up mid-download.

Mode resolution (first hit wins):
    1. ``$GEODATACATALOG_PROGRESS`` env var — ``always``/``1``/``true`` forces
       the bars on (even piped), ``never``/``0``/``false`` forces them off;
    2. the ``progress`` setting in ``geodatacatalog.config.yml``
       (``auto`` = bars only when stderr is a TTY).
"""
from __future__ import annotations

import logging
import os
import sys
import threading
import time

_LOCK = threading.Lock()
_MODE: str | None = None          # resolved once per process: "tty" | "off"
_BARS: dict[str, "_Bar"] = {}     # layer_id -> bar state
_ORDER: list[str] = []            # stable display order
_EXPECTED: set[str] = set()       # layer_ids announced by the catalog for this fetch
_PREV_LINES = 0                   # lines occupied by the current frame
_LAST_RENDER = 0.0                # monotonic time of the last frame
_MIN_INTERVAL = 0.08              # throttle frames to ~12 Hz


def expect(layer_ids) -> None:
    """Announce the layers of the upcoming fetch (called by the catalog).

    Lets a provider with its *own* progress bar (e.g. DuckDB inside the Overture
    plugin) decide whether showing it would collide with our per-layer bars:
    with a single expected layer, the native bar is the better display.
    """
    with _LOCK:
        _EXPECTED.update(layer_ids)


def expected_count() -> int:
    """Number of layers announced for the current fetch."""
    return len(_EXPECTED)


_SPINNER = "⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏"


class _Bar:
    __slots__ = ("desc", "fetched", "total", "t0", "rate", "last_fetched", "last_t",
                 "spin", "unit")

    def __init__(self, desc: str, unit: str = "feat"):
        self.desc = desc
        self.unit = unit
        self.fetched = 0
        self.total: int | None = None
        self.t0 = time.monotonic()
        self.rate = 0.0          # smoothed items/s (EMA)
        self.last_fetched = 0
        self.last_t = self.t0
        self.spin = 0            # animated spinner while total/fetched unknown


def _resolve_mode() -> str:
    global _MODE
    if _MODE is None:
        pref = os.environ.get("GEODATACATALOG_PROGRESS")
        if pref is None:
            try:
                from .settings import default_settings
                pref = getattr(default_settings(), "progress", "auto")
            except Exception:  # settings must never break progress display
                pref = "auto"
        pref = str(pref).strip().lower()
        if pref in ("0", "false", "never", "off", "no", "none"):
            _MODE = "off"
        elif pref in ("1", "true", "always", "yes", "on", "tty"):
            _MODE = "tty"
        else:  # auto
            _MODE = "tty" if sys.stderr.isatty() else "off"
    return _MODE


def enabled() -> bool:
    """True when the live bars will actually be drawn in this process."""
    return _resolve_mode() == "tty"


def _render(b: _Bar, width: int = 24) -> str:
    head = f"{b.desc} "
    # smoothed rate (EMA); fall back to the global average, and show no rate at
    # all during the first 0.5 s so a slow first page never yields a huge /s
    elapsed = time.monotonic() - b.t0
    if b.rate > 0:
        rate = f"({b.rate:,.0f}/s)"
    elif elapsed >= 0.5:
        rate = f"({b.fetched / elapsed:,.0f}/s)"
    else:
        rate = ""
    if b.total:
        frac = min(1.0, b.fetched / b.total)
        filled = int(width * frac)
        bar = "█" * filled + "░" * (width - filled)
        return f"{head}|{bar}| {100 * frac:5.1f}% {b.fetched:,}/{b.total:,} {b.unit} {rate}".rstrip()
    if b.fetched == 0:
        # indeterminate work (e.g. a long S3/DuckDB query): animated spinner
        return f"{head}{_SPINNER[b.spin]} working…"
    bar = "░" * width
    return f"{head}|{bar}| {b.fetched:,} {b.unit} {rate}".rstrip()


def _erase() -> None:
    """Move the cursor back to the first bar line and clear the frame."""
    if _PREV_LINES:
        sys.stderr.write(f"\x1b[{_PREV_LINES}A")
        for _ in range(_PREV_LINES):
            sys.stderr.write("\r\x1b[K\n")
        sys.stderr.write(f"\x1b[{_PREV_LINES}A")


def _paint() -> None:
    global _PREV_LINES
    for k in _ORDER:  # advance the spinner of indeterminate bars each frame
        b = _BARS[k]
        if b.total is None and b.fetched == 0:
            b.spin = (b.spin + 1) % len(_SPINNER)
    lines = [_render(_BARS[k]) for k in _ORDER]
    for line in lines:
        sys.stderr.write("\r\x1b[K" + line + "\n")
    sys.stderr.flush()
    _PREV_LINES = len(lines)


def _draw() -> None:
    _erase()
    _paint()


def update(layer_id: str, fetched: int, total: int | None = None,
           unit: str | None = None) -> None:
    """Refresh the live bar of ``layer_id`` with the number of items fetched so far.

    No-op when progress display is off (non-TTY by default). Safe to call from
    several threads (one per layer/tile): rendering is serialised and throttled.
    ``unit`` labels the counter (``feat`` for vector features, ``item`` for
    granules/files, ``step`` for multi-phase providers).
    """
    if _resolve_mode() != "tty":
        return
    global _LAST_RENDER
    now = time.monotonic()
    with _LOCK:
        if layer_id not in _BARS:
            _BARS[layer_id] = _Bar(
                layer_id if len(layer_id) <= 70 else layer_id[:67] + "…",
                unit=unit or "feat",
            )
            _ORDER.append(layer_id)
        elif unit is not None:
            _BARS[layer_id].unit = unit
        b = _BARS[layer_id]
        # smoothed rate (EMA over the last chunk) — avoids absurd spikes when
        # several updates land within the same millisecond at t0
        dt = now - b.last_t
        if dt > 1e-3 and fetched >= b.last_fetched:
            inst = (fetched - b.last_fetched) / dt
            b.rate = inst if b.rate == 0.0 else 0.7 * b.rate + 0.3 * inst
        elif b.rate == 0.0 and now - b.t0 > 0.25:
            b.rate = fetched / (now - b.t0)  # first chunk arrived after a slow page
        b.last_fetched, b.last_t = fetched, now
        b.fetched = fetched
        if total is not None:
            b.total = total
        if now - _LAST_RENDER >= _MIN_INTERVAL:
            _LAST_RENDER = now
            _draw()


def close(layer_id: str, fetched: int | None = None, total: int | None = None,
          unit: str | None = None) -> None:
    """Mark the bar of ``layer_id`` as finished (renders it one last time)."""
    if _resolve_mode() != "tty":
        return
    with _LOCK:
        if layer_id in _BARS:
            b = _BARS[layer_id]
            if fetched is not None:
                b.fetched = fetched
            if total is not None:
                b.total = total
            if unit is not None:
                b.unit = unit
            _draw()


def close_all() -> None:
    """Final frame + clean state, so the shell prompt is not glued to a bar."""
    global _PREV_LINES
    if _resolve_mode() != "tty" or not _ORDER:
        return
    with _LOCK:
        _erase()
        sys.stderr.write("\r\x1b[K")
        sys.stderr.flush()
        _BARS.clear()
        _ORDER.clear()
        _EXPECTED.clear()
        _PREV_LINES = 0


class BarAwareHandler(logging.Handler):
    """StreamHandler that never corrupts the live bars.

    When bars are displayed (TTY mode + active bars), each log record is
    written *around* the frame: erase bars → write the record → repaint bars,
    all under the same lock as :func:`update`. Otherwise it behaves exactly
    like a plain ``logging.StreamHandler`` on the given stream.
    """

    def __init__(self, stream=None, level: int = logging.NOTSET):
        super().__init__(level)
        self.stream = stream if stream is not None else sys.stderr

    def emit(self, record: logging.LogRecord) -> None:
        try:
            msg = self.format(record)
            with _LOCK:
                if _resolve_mode() == "tty" and _ORDER:
                    _erase()
                    self.stream.write(msg + "\n")
                    self.stream.flush()
                    _paint()
                else:
                    self.stream.write(msg + "\n")
                    self.stream.flush()
        except Exception:  # logging must never raise
            self.handleError(record)


def make_handler(level: int = logging.INFO, fmt: str | None = None, stream=None) -> BarAwareHandler:
    """Build the library's default log handler (bar-aware when bars are on)."""
    h = BarAwareHandler(stream=stream, level=level)
    h.setFormatter(logging.Formatter(
        fmt or "%(asctime)s %(levelname)s %(name)s — %(message)s", datefmt="%H:%M:%S"
    ))
    return h
