"""Thread-safe in-memory rate-limit backend (the reference implementation of the algorithm).

Algorithm
---------
Every bucket combines

* a **token bucket** (``burst`` tokens, one token regained every ``refill_interval`` seconds), and
* a **sliding window log** (at most ``window_cap`` charges inside any ``window_seconds`` span), plus
* an optional **server cool-down** (``pen``) taken from ``Retry-After`` on a 429.

``reserve`` computes, per bucket, the earliest instant ``t`` at which the charge is allowed, takes
the maximum ``t*`` over all buckets of the request and commits the charge to *every* bucket *as of*
``t*`` (the balance may therefore be "in the future": later reservations queue behind it). All of
that happens under one lock, so a multi-bucket reservation is atomic and first-come-first-served.
The state of a bucket is ``(tokens, ts)``: the balance as of time ``ts``; refilling is applied
lazily and never beyond ``burst``.

The same algorithm is implemented in Lua by
:class:`~AnarchyBots.rate_limits.redis_backend.RedisBackend`; the shared conformance tests run
against both.

Memory is bounded: buckets that are back at rest (full, empty window, no cool-down) are
indistinguishable from fresh ones and are swept periodically; each window log is bounded by
``window_cap``.

Thread-safety: all public methods take one :class:`threading.Lock` for a few microseconds, so the
backend can be shared by synchronous threads and by any number of event loops.
"""

from __future__ import annotations

import threading
from bisect import bisect_left, bisect_right
from typing import TYPE_CHECKING, Any

from AnarchyBots.rate_limits.protocols import BucketRequest, Grant, Reservation

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence

    from AnarchyBots.rate_limits.rules import RateLimitRule

__all__ = ["MemoryBackend"]

_EPS = 1e-9
"""Tolerance for float comparisons (a fraction of a nanosecond-token never causes a wait)."""


class _Bucket:
    __slots__ = ("head", "log", "pen", "rule", "tokens", "ts")

    def __init__(self, rule: RateLimitRule, now: float) -> None:
        self.rule = rule
        self.tokens = float(rule.burst)  # balance as of ``ts``
        self.ts = now
        self.pen = 0.0  # cool-down: nothing is available before this instant
        self.log: list[
            float
        ] = []  # sorted charge times (may lie in the future); live part is log[head:]
        self.head = 0


def _prune(b: _Bucket, t: float) -> None:
    """Drop window entries that no longer count at time ``t`` (``e + window <= t``)."""
    log = b.log
    h = b.head
    window = b.rule.window_seconds
    if h < len(log) and log[h] + window <= t:
        h = bisect_right(log, t, h, key=lambda e: e + window)
    if h >= 256 and h * 2 >= len(log):
        del log[:h]
        h = 0
    b.head = h


def _earliest(b: _Bucket, rule: RateLimitRule, cost: int, now: float, lower: float) -> float:
    """Earliest instant ``>= lower`` at which ``cost`` units can be charged (prunes the window
    log)."""
    base = max(now, b.ts)
    base = max(base, b.pen)
    _prune(b, base)
    lo = max(base, lower)
    interval = rule.refill_interval
    tokens = b.tokens + (lo - b.ts) / interval
    if tokens > rule.burst:
        tokens = float(rule.burst)
    t = lo
    if tokens + _EPS < cost:
        t = lo + (cost - tokens) * interval
    log = b.log
    need = rule.window_cap - cost + 1  # entries whose expiry frees room for ``cost`` more
    if len(log) - b.head >= need:
        tw = log[len(log) - need] + rule.window_seconds
        t = max(t, tw)
    return t


def _commit(b: _Bucket, rule: RateLimitRule, cost: int, t: float) -> None:
    tokens = b.tokens + (t - b.ts) / rule.refill_interval
    if tokens > rule.burst:
        tokens = float(rule.burst)
    tokens -= cost
    b.tokens = max(0.0, tokens)
    b.ts = t
    b.rule = rule
    _prune(b, t)
    if cost == 1:
        b.log.append(t)
    else:
        b.log.extend([t] * cost)


class MemoryBackend:
    """In-process :class:`~AnarchyBots.rate_limits.protocols.RateLimitBackend`.

    Args:
        max_buckets: Soft bound on live buckets; above it a sweep of idle buckets runs on the next
            call.
        sweep_interval: Seconds between periodic sweeps of idle buckets.
    """

    def __init__(self, *, max_buckets: int = 50_000, sweep_interval: float = 60.0) -> None:
        self._buckets: dict[str, _Bucket] = {}
        self._lock = threading.Lock()
        self._max_buckets = max_buckets
        self._sweep_interval = sweep_interval
        self._next_sweep = float("-inf")

    # -- protocol -------------------------------------------------------------------------------

    @property
    def supports_sync(self) -> bool:
        return True

    def reserve_sync(
        self,
        requests: Sequence[BucketRequest],
        *,
        now: float,
        min_wait: float = 0.0,
        max_wait: float | None = None,
    ) -> Reservation:
        """Atomically reserve all ``requests`` (see :meth:`RateLimitBackend.reserve`)."""
        n = len(requests)
        if n > 1 and len({r.key for r in requests}) != n:
            raise ValueError("duplicate bucket keys in one reservation")
        lower = now + (max(0.0, min_wait))
        with self._lock:
            self._maybe_sweep(now)
            buckets = self._buckets
            states: list[_Bucket] = []
            tstar = lower
            for req in requests:
                rule = req.rule
                cost = req.cost
                if cost < 1 or cost > rule.burst or cost > rule.window_cap:
                    raise ValueError(f"invalid cost {cost} for rule {rule.name!r}")
                b = buckets.get(req.key)
                if b is None:
                    b = _Bucket(rule, now)
                else:
                    b.rule = rule
                states.append(b)
                t = _earliest(b, rule, cost, now, lower)
                tstar = max(tstar, t)
            wait = tstar - now
            if wait < _EPS:
                wait = 0.0
            if max_wait is not None and wait > max_wait + _EPS:
                return Reservation(granted=False, wait=wait)
            grants: list[Grant] = []
            for req, b in zip(requests, states, strict=True):
                _commit(b, req.rule, req.cost, tstar)
                buckets[req.key] = b
                grants.append(Grant(req.key, req.rule, req.cost, tstar))
            return Reservation(granted=True, wait=wait, grants=tuple(grants))

    def release_sync(self, grants: Sequence[Grant]) -> None:
        """Give back unused charges (entries that already left the window are not refunded)."""
        with self._lock:
            for g in grants:
                b = self._buckets.get(g.key)
                if b is None:
                    continue
                log = b.log
                i = bisect_left(log, g.scheduled_at, b.head)
                removed = 0
                while removed < g.cost and i < len(log) and log[i] == g.scheduled_at:
                    del log[i]
                    removed += 1
                if removed:
                    b.tokens = min(float(b.rule.burst), b.tokens + removed)

    def penalize_sync(self, key: str, rule: RateLimitRule, *, duration: float, now: float) -> None:
        """Apply a server cool-down: nothing before ``now + duration`` and at most one token
        afterwards."""
        until = now + max(0.0, duration)
        with self._lock:
            b = self._buckets.get(key)
            if b is None:
                b = _Bucket(rule, now)
                self._buckets[key] = b
            b.rule = rule
            b.pen = max(b.pen, until)
            b.ts = max(b.ts, until)
            b.tokens = min(b.tokens, 1.0)

    def stats_sync(self) -> Mapping[str, Any]:
        with self._lock:
            return {"backend": "memory", "buckets": len(self._buckets)}

    async def reserve(
        self,
        requests: Sequence[BucketRequest],
        *,
        now: float,
        min_wait: float = 0.0,
        max_wait: float | None = None,
    ) -> Reservation:
        # No await inside: the whole operation is atomic with respect to the event loop
        # and cannot be
        # half-cancelled.
        return self.reserve_sync(requests, now=now, min_wait=min_wait, max_wait=max_wait)

    async def release(self, grants: Sequence[Grant]) -> None:
        self.release_sync(grants)

    async def penalize(self, key: str, rule: RateLimitRule, *, duration: float, now: float) -> None:
        self.penalize_sync(key, rule, duration=duration, now=now)

    async def stats(self) -> Mapping[str, Any]:
        return self.stats_sync()

    async def aclose(self) -> None:
        with self._lock:
            self._buckets.clear()

    # -- diagnostics (also used by tests) -------------------------------------------------------

    def inspect(self, key: str) -> Mapping[str, Any] | None:
        """Snapshot of one bucket (``tokens`` as of ``ts``, live window entries) or ``None`` if
        untouched."""
        with self._lock:
            b = self._buckets.get(key)
            if b is None:
                return None
            return {
                "tokens": b.tokens,
                "ts": b.ts,
                "penalty_until": b.pen,
                "window": tuple(b.log[b.head :]),
            }

    def __len__(self) -> int:
        with self._lock:
            return len(self._buckets)

    # -- housekeeping ---------------------------------------------------------------------------

    def _maybe_sweep(self, now: float) -> None:
        if now < self._next_sweep and len(self._buckets) <= self._max_buckets:
            return
        self._next_sweep = now + self._sweep_interval
        dead: list[str] = []
        for key, b in self._buckets.items():
            if b.pen > now or b.ts > now:
                continue
            _prune(b, now)
            if len(b.log) != b.head:
                continue
            if b.tokens + (now - b.ts) / b.rule.refill_interval >= b.rule.burst - _EPS:
                dead.append(key)
        for key in dead:
            del self._buckets[key]
