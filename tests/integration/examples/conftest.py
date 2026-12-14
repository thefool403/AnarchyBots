"""Isolation for the example tests (SB-12).

Examples are real programs: some of them configure *process-global* state when they run in-process
(``logging.basicConfig`` in the Docker worker, signal handlers in the graceful-shutdown demo). Left alone,
that state leaks into whatever test runs next in the same pytest-xdist worker (for example it once turned
the root logger to INFO and let httpx's own request log into an unrelated telemetry assertion).

This autouse fixture snapshots the process-global state before every example test and restores it
afterwards, so an example can never change the behaviour of a later, unrelated test.
"""

from __future__ import annotations

import logging
import signal
from typing import TYPE_CHECKING, Any

import pytest

if TYPE_CHECKING:
    from collections.abc import Iterator

_SIGNALS = [
    getattr(signal, name)
    for name in ("SIGINT", "SIGTERM", "SIGBREAK", "SIGHUP")
    if hasattr(signal, name)
]


@pytest.fixture(autouse=True)
def _restore_process_global_state() -> Iterator[None]:
    root = logging.getLogger()
    level = root.level
    handlers = list(root.handlers)
    filters = list(root.filters)
    disabled = logging.root.manager.disable
    raise_exceptions = logging.raiseExceptions
    logger_levels: dict[str, tuple[int, bool]] = {
        name: (lg.level, lg.propagate)
        for name, lg in logging.root.manager.loggerDict.items()
        if isinstance(lg, logging.Logger)
    }
    previous_signals: dict[Any, Any] = {}
    for sig in _SIGNALS:
        try:
            previous_signals[sig] = signal.getsignal(sig)
        except (ValueError, OSError):  # pragma: no cover - exotic platforms
            continue
    try:
        yield
    finally:
        for handler in list(root.handlers):
            if handler not in handlers:
                root.removeHandler(handler)
        for handler in handlers:
            if handler not in root.handlers:
                root.addHandler(handler)
        root.setLevel(level)
        root.filters[:] = filters
        logging.disable(disabled)
        logging.raiseExceptions = raise_exceptions
        for name, (lvl, propagate) in logger_levels.items():
            lg = logging.getLogger(name)
            lg.setLevel(lvl)
            lg.propagate = propagate
        for sig, handler in previous_signals.items():
            try:
                if signal.getsignal(sig) is not handler and handler is not None:
                    signal.signal(sig, handler)
            except (ValueError, OSError):  # pragma: no cover - not the main thread
                continue
