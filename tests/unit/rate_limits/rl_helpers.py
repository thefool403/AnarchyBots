"""Helpers shared by the rate-limit tests (imported as ``rl_helpers``; see the conftest)."""

from __future__ import annotations

from typing import TYPE_CHECKING

from AnarchyBots.rate_limits import BucketRequest, RateLimitRule

if TYPE_CHECKING:
    from AnarchyBots.rate_limits.rules import Scope


def make_rule(
    name: str = "r",
    *,
    burst: int = 3,
    interval: float = 1.0,
    cap: int = 1000,
    window: float = 1000.0,
    scope: Scope = "bot",
) -> RateLimitRule:
    """A small synthetic rule with exact binary-fraction friendly numbers."""
    return RateLimitRule(
        name,
        burst=burst,
        refill_interval=interval,
        window_cap=cap,
        window_seconds=window,
        routes=(),
        scope=scope,
    )


def req(key: str, rule: RateLimitRule, cost: int = 1) -> BucketRequest:
    """Shorthand for a one-unit bucket request."""
    return BucketRequest(key, rule, cost)
