"""Tiny server-side rate-limit emulation with the real upstream numbers.

A token bucket (burst + one token per refill interval) plus a sliding-window cap, per rule.
Independent from :mod:`AnarchyBots.rate_limits` on purpose (see :mod:`AnarchyBots.testing._spec`).
"""

from __future__ import annotations

import math
from collections import deque
from dataclasses import dataclass

from AnarchyBots.testing._spec import RATE_RULES, ROUTE_RULES, THREAD_SCOPED_RULES, RuleSpec

__all__ = ["RateEmulator", "RateRejection"]


@dataclass(frozen=True, slots=True)
class RateRejection:
    """The bucket that refused a request."""

    rule: str
    retry_after: float  # seconds (float); the HTTP header carries ``retry_after_header``

    @property
    def retry_after_header(self) -> int:
        return max(1, math.ceil(self.retry_after))


class _Bucket:
    __slots__ = ("_stamp", "_tokens", "_window", "spec")

    def __init__(self, spec: RuleSpec, now: float) -> None:
        self.spec = spec
        self._tokens = float(spec.burst)
        self._stamp = now
        self._window: deque[float] = deque()

    def charge(self, now: float) -> float:
        """Admit (returns 0.0, consumes) or refuse (returns seconds to wait, consumes nothing)."""
        spec = self.spec
        elapsed = max(0.0, now - self._stamp)
        self._tokens = min(float(spec.burst), self._tokens + elapsed / spec.refill_interval)
        self._stamp = now
        while self._window and now - self._window[0] >= spec.window:
            self._window.popleft()
        wait = 0.0
        if self._tokens < 1.0:
            wait = max(wait, (1.0 - self._tokens) * spec.refill_interval)
        if len(self._window) >= spec.cap:
            wait = max(wait, self._window[0] + spec.window - now)
        if wait > 0.0:
            return wait
        self._tokens -= 1.0
        self._window.append(now)
        return 0.0


class RateEmulator:
    """Charges each request against ``bot-api-ip`` and the route's per-bot rules, in that order."""

    def __init__(self, overrides: dict[str, RuleSpec] | None = None) -> None:
        self._rules = {**RATE_RULES, **(overrides or {})}
        self._buckets: dict[tuple[str, str], _Bucket] = {}

    def _bucket(self, rule: str, scope: str, now: float) -> _Bucket:
        key = (rule, scope)
        bucket = self._buckets.get(key)
        if bucket is None:
            bucket = self._buckets[key] = _Bucket(self._rules[rule], now)
        return bucket

    def charge_ip(self, address: str, now: float) -> RateRejection | None:
        wait = self._bucket("bot-api-ip", address, now).charge(now)
        return RateRejection("bot-api-ip", wait) if wait else None

    def charge_route(
        self, endpoint: str, bot_id: str, thread_id: str | None, now: float
    ) -> RateRejection | None:
        """Charge the per-bot rules of ``endpoint`` (charged even if the request fails later)."""
        for rule in ROUTE_RULES.get(endpoint, ()):
            scope = bot_id
            if rule in THREAD_SCOPED_RULES:
                scope = f"{bot_id}:{thread_id or '-'}"
            wait = self._bucket(rule, scope, now).charge(now)
            if wait:
                return RateRejection(rule, wait)
        return None
