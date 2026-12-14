"""Usage statistics of a :class:`~AnarchyBots.rate_limits.limiter.RateLimiter`."""

from __future__ import annotations

import threading
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Mapping

__all__ = ["RateLimitStats", "RuleStats", "StatsRecorder"]


@dataclass(frozen=True, slots=True)
class RuleStats:
    """Per-rule counters (cardinality is bounded by the number of upstream rules)."""

    acquired: int = 0
    """Charges made against the rule (every attempt, retries included)."""
    waited: int = 0
    """Acquisitions that had to wait."""
    waited_seconds: float = 0.0
    """Total time spent waiting."""
    max_wait: float = 0.0
    """Longest single wait."""
    server_429s: int = 0
    """Times the server reported this rule as exceeded."""


@dataclass(frozen=True, slots=True)
class RateLimitStats:
    """Snapshot of limiter usage."""

    acquired: int = 0
    waited: int = 0
    waited_seconds: float = 0.0
    waiting_now: int = 0
    rejected_queue_full: int = 0
    rejected_timeout: int = 0
    server_429s: int = 0
    rules: Mapping[str, RuleStats] = field(default_factory=lambda: MappingProxyType({}))


class StatsRecorder:
    """Thread-safe mutable counters behind :class:`RateLimitStats`."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._acquired = 0
        self._waited = 0
        self._waited_seconds = 0.0
        self._waiting = 0
        self._queue_full = 0
        self._timeouts = 0
        self._server_429s = 0
        self._rules: dict[str, list[float]] = {}  # name -> [acquired, waited, seconds, max, 429s]

    def _rule(self, name: str) -> list[float]:
        r = self._rules.get(name)
        if r is None:
            r = self._rules[name] = [0, 0, 0.0, 0.0, 0]
        return r

    def try_enter_queue(self, limit: int) -> bool:
        with self._lock:
            if self._waiting >= limit:
                self._queue_full += 1
                return False
            self._waiting += 1
            return True

    def leave_queue(self) -> None:
        with self._lock:
            self._waiting -= 1

    def acquired(self, rule_names: tuple[str, ...], waited: float) -> None:
        with self._lock:
            self._acquired += 1
            if waited > 0:
                self._waited += 1
                self._waited_seconds += waited
            for name in rule_names:
                r = self._rule(name)
                r[0] += 1
                if waited > 0:
                    r[1] += 1
                    r[2] += waited
                    r[3] = max(r[3], waited)

    def timeout(self) -> None:
        with self._lock:
            self._timeouts += 1

    def server_429(self, rule_names: tuple[str, ...]) -> None:
        with self._lock:
            self._server_429s += 1
            for name in rule_names:
                self._rule(name)[4] += 1

    def snapshot(self) -> RateLimitStats:
        with self._lock:
            rules = {
                name: RuleStats(int(v[0]), int(v[1]), v[2], v[3], int(v[4]))
                for name, v in self._rules.items()
            }
            return RateLimitStats(
                acquired=self._acquired,
                waited=self._waited,
                waited_seconds=self._waited_seconds,
                waiting_now=self._waiting,
                rejected_queue_full=self._queue_full,
                rejected_timeout=self._timeouts,
                server_429s=self._server_429s,
                rules=MappingProxyType(rules),
            )
