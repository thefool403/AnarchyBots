"""Transport counters and connection-pool statistics."""

from __future__ import annotations

import threading
from dataclasses import dataclass
from typing import Any

__all__ = ["PoolStats", "TransportCounters", "inspect_pool"]


@dataclass(frozen=True, slots=True)
class PoolStats:
    """Snapshot of a transport's activity and (where httpx exposes it) its connection pool.

    ``connections_*`` are ``None`` when the underlying httpx transport does not expose a pool
    (e.g. an injected ``MockTransport``).
    """

    in_flight: int
    max_concurrency: int
    max_connections: int
    max_keepalive_connections: int
    requests_total: int
    attempts_total: int
    retries_total: int
    errors_total: int
    closed: bool
    connections_open: int | None = None
    connections_active: int | None = None
    connections_idle: int | None = None


class TransportCounters:
    """Thread-safe monotonically increasing counters (cheap; used by both transports)."""

    __slots__ = ("_lock", "attempts", "errors", "in_flight", "requests", "retries")

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self.requests = 0
        self.attempts = 0
        self.retries = 0
        self.errors = 0
        self.in_flight = 0

    def request_started(self) -> None:
        with self._lock:
            self.requests += 1
            self.in_flight += 1

    def request_finished(self) -> int:
        with self._lock:
            self.in_flight -= 1
            return self.in_flight

    def attempt(self) -> None:
        with self._lock:
            self.attempts += 1

    def retry(self) -> None:
        with self._lock:
            self.retries += 1

    def error(self) -> None:
        with self._lock:
            self.errors += 1


def inspect_pool(client: Any) -> tuple[int | None, int | None, int | None]:
    """Best-effort ``(open, active, idle)`` connection counts from an httpx client (private API, guarded)."""
    try:
        pool = client._transport._pool
        connections = list(pool.connections)
        idle = sum(1 for conn in connections if conn.is_idle())
    except Exception:
        return None, None, None
    return len(connections), len(connections) - idle, idle
