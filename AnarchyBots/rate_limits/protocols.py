"""Storage-agnostic contract for rate-limit state (in-memory, Redis, or anything the application
supplies).

A backend owns the *state* of token buckets and sliding windows. It must be able to reserve capacity
in several buckets **atomically** (a request charged to ``bot-send`` *and* ``bot-thread`` gets both
or neither) and **reserve into the future**: instead of asking "may I go now?" the caller is told
"you may go in ``wait`` seconds" and the capacity is committed as of that moment. Reservations made
later therefore queue behind earlier ones, which gives first-come-first-served fairness without a
waiter queue inside the backend, and makes the operation a single atomic step (one lock, one Lua
script).

Time domains: the in-memory backend works in the caller's *monotonic* seconds (``now`` argument).
Distributed backends must not rely on a process-local clock, so
:class:`~AnarchyBots.rate_limits.redis_backend.RedisBackend` uses the Redis server clock and ignores
``now`` (unless explicitly configured otherwise for tests). Waits are always returned *relative*
(seconds from now), so callers never compare timestamps across domains.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Protocol, runtime_checkable

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence

    from AnarchyBots.rate_limits.rules import RateLimitRule

__all__ = ["BucketRequest", "Grant", "RateLimitBackend", "Reservation"]


@dataclass(frozen=True, slots=True)
class BucketRequest:
    """Ask for ``cost`` units from one bucket.

    Attributes:
        key: Namespaced bucket key, ``"<ns>:rl:bot:<bot_id>:<rule>[:t:<thread>]"`` or
            ``"<ns>:rl:ip:<ip>:<rule>"``. Keys inside one reservation must be unique.
        rule: The rule that defines burst, refill and window cap for this bucket.
        cost: Units to take (always 1 for HTTP requests).
    """

    key: str
    rule: RateLimitRule
    cost: int = 1


@dataclass(frozen=True, slots=True)
class Grant:
    """One committed charge, kept so that an unused reservation can be given back.

    ``scheduled_at`` and ``token`` are opaque to callers: the in-memory backend stores the scheduled
    time, the Redis backend the unique member id of the window-log entry. Release each grant at most
    once.
    """

    key: str
    rule: RateLimitRule
    cost: int
    scheduled_at: float
    token: str | None = None


@dataclass(frozen=True, slots=True)
class Reservation:
    """Outcome of :meth:`RateLimitBackend.reserve`.

    Attributes:
        granted: ``False`` when the needed wait exceeded ``max_wait``; nothing was committed in that
            case.
        wait: Seconds from now until the request may be sent (0.0 = immediately). When ``granted``
            is false this is the wait that *would* have been needed.
        grants: What was committed (empty when refused).
    """

    granted: bool
    wait: float
    grants: tuple[Grant, ...] = ()


@runtime_checkable
class RateLimitBackend(Protocol):
    """Atomic multi-bucket reservation store. Implementations must be safe for concurrent use."""

    @property
    def supports_sync(self) -> bool:
        """Whether the ``*_sync`` methods can be used (false for an ``redis.asyncio`` client)."""
        ...

    async def reserve(
        self,
        requests: Sequence[BucketRequest],
        *,
        now: float,
        min_wait: float = 0.0,
        max_wait: float | None = None,
    ) -> Reservation:
        """Atomically reserve every request or none.

        Args:
            requests: Buckets to charge (unique keys).
            now: Caller's monotonic time (ignored by backends with their own clock).
            min_wait: Lower bound for the returned wait (server cool-downs, two-phase reservations).
            max_wait: If the needed wait would exceed this, commit nothing and return
                ``granted=False``.
        """
        ...

    def reserve_sync(
        self,
        requests: Sequence[BucketRequest],
        *,
        now: float,
        min_wait: float = 0.0,
        max_wait: float | None = None,
    ) -> Reservation:
        """Blocking twin of :meth:`reserve`."""
        ...

    async def release(self, grants: Sequence[Grant]) -> None:
        """Give back reservations that were never used (cancelled waiters, requests that were never
        sent)."""
        ...

    def release_sync(self, grants: Sequence[Grant]) -> None:
        """Blocking twin of :meth:`release`."""
        ...

    async def penalize(self, key: str, rule: RateLimitRule, *, duration: float, now: float) -> None:
        """Server-reported cool-down: nothing is available from ``key`` for ``duration`` seconds.

        The bucket restarts nearly empty so the end of the cool-down is not followed by a burst.
        """
        ...

    def penalize_sync(self, key: str, rule: RateLimitRule, *, duration: float, now: float) -> None:
        """Blocking twin of :meth:`penalize`."""
        ...

    async def stats(self) -> Mapping[str, Any]:
        """Backend-level diagnostics (bucket counts…). Never contains secrets."""
        ...

    async def aclose(self) -> None:
        """Release backend resources it owns (not clients it was handed)."""
        ...
