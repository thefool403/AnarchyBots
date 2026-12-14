"""Optional circuit breaker (per transport, i.e. per bot).

The breaker is deliberately *transparent*: it never hides a persistent failure. While open it raises
:class:`~AnarchyBots.exceptions.CircuitOpenError` chained (``__cause__``) to the failure that opened it, with
``retry_in`` telling when a probe will be allowed.

Only *service health* failures count (network errors, timeouts, 5xx). 4xx answers and 429 rate limits are the
caller's problem or flow control, not an outage, and never trip the breaker.

States: ``closed`` (normal) -> ``open`` after ``failure_threshold`` consecutive failures -> ``half_open`` after
``recovery_timeout`` (up to ``half_open_max_calls`` concurrent probes) -> ``closed`` on a probe success, back to
``open`` on a probe failure. Thread-safe; usable from both sync and async code (critical sections never block).
"""

from __future__ import annotations

import threading
from dataclasses import dataclass
from typing import TYPE_CHECKING, Literal

from AnarchyBots.exceptions import CircuitOpenError

if TYPE_CHECKING:
    from AnarchyBots.config import CircuitBreakerConfig
    from AnarchyBots.utils.clock import Clock

__all__ = ["BreakerSnapshot", "BreakerState", "CircuitBreaker"]

BreakerState = Literal["closed", "open", "half_open"]


@dataclass(frozen=True, slots=True)
class BreakerSnapshot:
    """Point-in-time view for metrics and diagnostics."""

    state: BreakerState
    consecutive_failures: int
    opened_for: float | None
    times_opened: int
    rejected: int


class CircuitBreaker:
    """Consecutive-failure circuit breaker."""

    def __init__(
        self,
        *,
        failure_threshold: int = 5,
        recovery_timeout: float = 30.0,
        half_open_max_calls: int = 1,
        clock: Clock | None = None,
    ) -> None:
        if failure_threshold < 1 or half_open_max_calls < 1 or recovery_timeout <= 0:
            msg = "failure_threshold >= 1, half_open_max_calls >= 1 and recovery_timeout > 0 are required"
            raise ValueError(msg)
        if clock is None:
            from AnarchyBots.utils.clock import SystemClock

            clock = SystemClock()
        self._threshold = failure_threshold
        self._recovery = recovery_timeout
        self._half_open_max = half_open_max_calls
        self._clock = clock
        self._lock = threading.Lock()
        self._state: BreakerState = "closed"
        self._failures = 0
        self._opened_at: float | None = None
        self._probes = 0
        self._times_opened = 0
        self._rejected = 0
        self._last_failure: BaseException | None = None

    @classmethod
    def from_config(
        cls, config: CircuitBreakerConfig, *, clock: Clock | None = None
    ) -> CircuitBreaker:
        """Build from :class:`AnarchyBots.config.CircuitBreakerConfig`."""
        return cls(
            failure_threshold=config.failure_threshold,
            recovery_timeout=config.recovery_timeout,
            half_open_max_calls=config.half_open_max_calls,
            clock=clock,
        )

    # ------------------------------------------------------------------ introspection
    @property
    def state(self) -> BreakerState:
        """Current state (an elapsed recovery timeout is reported as ``half_open``)."""
        with self._lock:
            self._maybe_half_open()
            return self._state

    def snapshot(self) -> BreakerSnapshot:
        with self._lock:
            self._maybe_half_open()
            opened_for = (
                None if self._opened_at is None else self._clock.monotonic() - self._opened_at
            )
            return BreakerSnapshot(
                self._state, self._failures, opened_for, self._times_opened, self._rejected
            )

    # ------------------------------------------------------------------ protocol used by the executor
    def before_call(
        self,
        *,
        method: str | None = None,
        endpoint: str | None = None,
        bot_id: str | None = None,
    ) -> None:
        """Admit a call or raise :class:`CircuitOpenError`. A permitted half-open probe must be settled with
        :meth:`record_success`, :meth:`record_failure` or :meth:`abandon`."""
        with self._lock:
            self._maybe_half_open()
            if self._state == "closed":
                return
            if self._state == "half_open" and self._probes < self._half_open_max:
                self._probes += 1
                return
            self._rejected += 1
            now = self._clock.monotonic()
            opened_at = self._opened_at if self._opened_at is not None else now
            retry_in = max(0.0, self._recovery - (now - opened_at))
            last = self._last_failure
        err = CircuitOpenError(
            f"circuit breaker is {self._state}: {self._failures} consecutive failures; retry in {retry_in:.1f}s",
            retry_in=retry_in,
            method=method,
            endpoint=endpoint,
            bot_id=bot_id,
        )
        if last is not None:
            raise err from last
        raise err

    def record_success(self) -> None:
        with self._lock:
            self._failures = 0
            if self._state != "closed":
                self._state = "closed"
                self._opened_at = None
            self._probes = 0
            self._last_failure = None

    def record_failure(self, exc: BaseException | None = None) -> None:
        with self._lock:
            if exc is not None:
                self._last_failure = exc.with_traceback(None)
            self._failures += 1
            if self._state == "half_open" or self._failures >= self._threshold:
                if self._state != "open":
                    self._times_opened += 1
                self._state = "open"
                self._opened_at = self._clock.monotonic()
                self._probes = 0

    def abandon(self) -> None:
        """Release a half-open probe slot without recording an outcome (e.g. the caller was cancelled)."""
        with self._lock:
            if self._state == "half_open" and self._probes > 0:
                self._probes -= 1

    def reset(self) -> None:
        """Force the breaker closed (administrative action)."""
        with self._lock:
            self._state = "closed"
            self._failures = 0
            self._opened_at = None
            self._probes = 0
            self._last_failure = None

    # ------------------------------------------------------------------ internals (lock held)
    def _maybe_half_open(self) -> None:
        if (
            self._state == "open"
            and self._opened_at is not None
            and self._clock.monotonic() - self._opened_at >= self._recovery
        ):
            self._state = "half_open"
            self._probes = 0
