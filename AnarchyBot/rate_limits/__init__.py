"""Client-side rate limiting driven by the upstream rules.

* :class:`RateLimiter` -- per-bot limiter: ``await limiter.acquire("POST
  /threads/:threadId/messages", thread_id=...)``
* :class:`RuleRegistry` / :data:`DEFAULT_RULES` -- the 11 upstream rules and the endpoint → rule
  mapping
* :class:`MemoryBackend` / :class:`RedisBackend` -- where bucket state lives (process-local /
  distributed)
* :class:`IPCoordinator` -- explicit holder of the shared per-address ``bot-api-ip`` quota

The server stays authoritative; see :mod:`AnarchyBot.rate_limits.limiter` for the full behaviour.
"""

from AnarchyBot.rate_limits.ip import IPCoordinator
from AnarchyBot.rate_limits.limiter import Permit, RateLimiter
from AnarchyBot.rate_limits.memory import MemoryBackend
from AnarchyBot.rate_limits.protocols import BucketRequest, Grant, RateLimitBackend, Reservation
from AnarchyBot.rate_limits.redis_backend import RedisBackend
from AnarchyBot.rate_limits.rules import (
    ALL_ROUTES,
    DEFAULT_RULES,
    IP_RULE_NAME,
    RateLimitRule,
    RuleRegistry,
    Scope,
    normalize_endpoint,
)
from AnarchyBot.rate_limits.stats import RateLimitStats, RuleStats

__all__ = [
    "ALL_ROUTES",
    "DEFAULT_RULES",
    "IP_RULE_NAME",
    "BucketRequest",
    "Grant",
    "IPCoordinator",
    "MemoryBackend",
    "Permit",
    "RateLimitBackend",
    "RateLimitRule",
    "RateLimitStats",
    "RateLimiter",
    "RedisBackend",
    "Reservation",
    "RuleRegistry",
    "RuleStats",
    "Scope",
    "normalize_endpoint",
]
