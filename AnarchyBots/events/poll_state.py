"""Sans-IO state machine of ``GET /events`` long polling.

Upstream rules this encodes (https://api.anarchyapps.org/developers/bots#eventos):

* Without ``after`` you start at the newest event; ``after=<cursor>`` continues; ``after=0`` is
  "everything kept".
* ``after`` ahead of the queue → 400 ``invalid_cursor``: call again **without** ``after``.
* ``missed: true`` → events were lost between your cursor and the page; go on from the new cursor
  (but tell
  the application: never silent).
* If a call (even with ``wait``) returns **empty in under a second**, the server is full of waiters:
  sleep one or two seconds before calling again. **Never poll in a tight loop.**
* 401 ``invalid_token`` and 409 ``webhook_mode`` are not fixed by waiting: stop.
  429/5xx/network errors: back off.

The async :class:`~AnarchyBots.events.poller.EventPoller` and the synchronous
:func:`~AnarchyBots.events.poller.iter_events_sync` both drive this one class, so the rules exist
exactly once.
It performs no I/O and never sleeps: it only *decides* (and takes an injectable random source).
"""

from __future__ import annotations

import random
from dataclasses import dataclass
from typing import TYPE_CHECKING, Final, Literal

from AnarchyBots.exceptions import AnarchyError, APIError, TransportError
from AnarchyBots.utils.clock import Clock, SystemClock

if TYPE_CHECKING:
    from AnarchyBots.config import EventConfig
    from AnarchyBots.events.types import EventPage

__all__ = [
    "MAX_RETRY_AFTER",
    "TERMINAL_CAUSES",
    "ErrorDecision",
    "PageDecision",
    "PollRequest",
    "PollState",
]

TERMINAL_CAUSES: Final = frozenset({"invalid_token", "webhook_mode"})
"""Causes that waiting cannot fix: the poller must stop and report instead of retrying."""

MAX_RETRY_AFTER: Final = 3600.0
FAST_EMPTY_SECONDS: Final = 1.0


@dataclass(frozen=True, slots=True)
class PollRequest:
    """The arguments of the next ``GET /events``."""

    after: str | None
    wait: int
    limit: int
    types: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class PageDecision:
    """What to do after a successful page."""

    idle_delay: float
    """Seconds to sleep before the next call (``0`` if the page had events or the wait was real)."""
    missed: bool


@dataclass(frozen=True, slots=True)
class ErrorDecision:
    """What to do after a failed poll."""

    kind: Literal["terminal", "reset_cursor", "retry"]
    delay: float = 0.0
    reason: str = ""


class PollState:
    """Cursor + back-off bookkeeping for one bot's poll loop.

    Args:
        config: ``EventConfig`` (``wait``, ``limit``, ``types``, pauses, back-off bounds).
        initial_after: Starting cursor (``None`` = newest, ``"0"`` = everything kept).
        rng: ``random.Random``-like source (tests inject a seeded one).
    """

    def __init__(
        self,
        config: EventConfig,
        *,
        initial_after: str | None = None,
        rng: random.Random | None = None,
        clock: Clock | None = None,
    ) -> None:
        self._config = config
        self._rng = rng if rng is not None else random.Random()  # noqa: S311 - retry jitter, not a security decision  # nosec B311
        self._clock = clock if clock is not None else SystemClock()
        self.after: str | None = initial_after
        self.consecutive_errors = 0
        self.resets = 0

    # ------------------------------------------------------------------ requests
    def request(self) -> PollRequest:
        """The next call's parameters."""
        c = self._config
        return PollRequest(self.after, c.wait, c.limit, tuple(c.types))

    def now(self) -> float:
        """Monotonic time (used to measure how long a call took)."""
        return self._clock.monotonic()

    # ------------------------------------------------------------------ outcomes
    def advance(self, cursor: str) -> None:
        """Move the in-memory cursor to ``cursor`` (only after the page's events were accepted)."""
        self.after = cursor

    def on_page(self, page: EventPage, elapsed: float) -> PageDecision:
        """Register a successful call and compute the idle pause."""
        self.consecutive_errors = 0
        delay = 0.0
        if not page.events and elapsed < FAST_EMPTY_SECONDS:
            c = self._config
            delay = c.idle_pause_min + self._rng.random() * (c.idle_pause_max - c.idle_pause_min)
        return PageDecision(idle_delay=delay, missed=page.missed)

    def on_error(self, exc: BaseException) -> ErrorDecision:  # noqa: PLR0911
        """Classify a failed call (see the module docstring)."""
        if isinstance(exc, APIError):
            cause = exc.cause
            if cause == "invalid_cursor" and self.after is not None:
                self.after = None
                self.resets += 1
                return ErrorDecision("reset_cursor", 0.0, "invalid_cursor")
            if cause in TERMINAL_CAUSES:
                return ErrorDecision("terminal", 0.0, cause or "")
            status = exc.http_status
            transient = status is None or status == 429 or status >= 500
            if not transient:
                return ErrorDecision("terminal", 0.0, cause or f"http_{status}")
            return self._retry(exc.retry_after, cause or f"http_{status}")
        if isinstance(exc, (TransportError, AnarchyError)):
            # network, timeout, protocol, circuit-open, client-side rate limit... : wait and try
            # again
            retry_after = getattr(exc, "retry_after", None)
            return self._retry(
                retry_after if isinstance(retry_after, (int, float)) else None, type(exc).__name__
            )
        if isinstance(exc, (OSError, TimeoutError)):
            return self._retry(None, type(exc).__name__)
        return ErrorDecision("terminal", 0.0, type(exc).__name__)

    def retry_delay(self, retry_after: float | None = None) -> float:
        """Back-off delay for a non-poll failure (e.g. the sink refused an event)."""
        return self._retry(retry_after, "submit").delay

    def _retry(self, retry_after: float | None, reason: str) -> ErrorDecision:
        c = self._config
        exponent = min(self.consecutive_errors, 30)
        ceiling = min(c.error_backoff_max, c.error_backoff_initial * (2**exponent))
        self.consecutive_errors += 1
        delay = ceiling * (0.5 + self._rng.random() * 0.5)  # "equal jitter"
        if retry_after is not None and retry_after > 0:
            delay = max(delay, min(float(retry_after), MAX_RETRY_AFTER))
        return ErrorDecision("retry", delay, reason)
