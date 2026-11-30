"""Async plumbing shared by the catalog and the explorer CLI.

- :func:`run_sync` runs a coroutine to completion from synchronous code in any
  environment (plain script, Jupyter, or code that already has a running loop).
- :func:`new_request_id` + :class:`RequestIdFilter` give every ``fetch()`` a
  short id that is injected into log records, so interleaved parallel fetches
  can be told apart in the logs.
"""
from __future__ import annotations

import asyncio
import contextvars
import logging
import uuid
from concurrent.futures import ThreadPoolExecutor

log = logging.getLogger(__name__)

#: Request id of the fetch currently running in this context (async tasks
#: inherit it through contextvars). Empty outside a fetch.
REQUEST_ID: contextvars.ContextVar[str] = contextvars.ContextVar(
    "geodatacatalog_request_id", default=""
)


def new_request_id() -> str:
    """Short unique id for one ``catalog.fetch()`` call (log correlation)."""
    return uuid.uuid4().hex[:8]


class RequestIdFilter(logging.Filter):
    """Adds ``record.request_id`` so a formatter can show ``%(request_id)s``."""

    def filter(self, record: logging.LogRecord) -> bool:
        record.request_id = REQUEST_ID.get() or "-"
        return True


def install_request_id_filter() -> None:
    """Attach :class:`RequestIdFilter` where it actually sees records (idempotent).

    A logger's filters only run for records logged *directly* on that logger,
    not for records propagated from children — but handler filters do run on
    propagated records. So the filter goes on the ``geodatacatalog`` logger, its
    handlers, and the root handlers (a ``basicConfig``-style handler then also
    annotates our records with ``request_id``).
    """
    for lg in (logging.getLogger("geodatacatalog"), logging.getLogger()):
        if not any(isinstance(f, RequestIdFilter) for f in lg.filters):
            lg.addFilter(RequestIdFilter())
        for h in lg.handlers:
            if not any(isinstance(f, RequestIdFilter) for f in h.filters):
                h.addFilter(RequestIdFilter())


def _in_jupyter() -> bool:
    try:
        from IPython import get_ipython
    except ImportError:
        return False
    return get_ipython() is not None


def _apply_nest_asyncio() -> bool:
    """Patch the running loop for re-entrant ``run_until_complete`` (Jupyter).

    Returns False when nest_asyncio is not installed (it is only pulled in by
    the ``jupyter`` extra).
    """
    try:
        import nest_asyncio
    except ImportError:
        return False
    nest_asyncio.apply()
    return True


def run_sync(coro):
    """Run ``coro`` to completion from synchronous code, in any environment.

    - No loop running in this thread → plain ``asyncio.run``.
    - A loop is already running (Jupyter notebook, or ``fetch()`` called from
      async user code) → re-entrant ``run_until_complete`` via ``nest_asyncio``
      when available; otherwise the coroutine is awaited in a dedicated thread
      with its own loop (a coroutine is not bound to a loop until awaited, so
      this is safe) and a warning explains why.
    """
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return asyncio.run(coro)
    # A loop is already running in this thread.
    if _apply_nest_asyncio():
        return asyncio.get_running_loop().run_until_complete(coro)
    where = "Jupyter" if _in_jupyter() else "an already-running event loop"
    log.warning(
        f"nest_asyncio is not installed: running the fetch in a dedicated thread "
        f"because it was called from {where}. "
        f"Install geodatacatalog[jupyter] for the in-place path."
    )
    with ThreadPoolExecutor(max_workers=1) as pool:
        return pool.submit(asyncio.run, coro).result()
