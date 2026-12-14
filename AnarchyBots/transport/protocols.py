"""Minimal protocols the transport depends on (so it can be tested with stubs and driven by any limiter)."""

from __future__ import annotations

from typing import Protocol, runtime_checkable

__all__ = ["AsyncRateLimitGate", "RateLimitGate"]


@runtime_checkable
class RateLimitGate(Protocol):
    """What the transport needs from a client-side rate limiter.

    :class:`AnarchyBots.rate_limits.RateLimiter` satisfies this protocol. The transport calls
    :meth:`acquire` / :meth:`acquire_sync` before **every** attempt (retries included: upstream charges limits
    before any work, also on refused and replayed requests) and :meth:`note_response` after every HTTP answer
    so a ``429`` cooldown (``Retry-After`` / ``X-RateLimit-Rule``) is applied to the right bucket.

    ``acquire*`` may raise :class:`~AnarchyBots.exceptions.LocalRateLimitError`; the transport lets it propagate
    (it is never retried).
    """

    async def acquire(
        self, endpoint: str, *, thread_id: str | None = None, max_wait: float | None = None
    ) -> object:
        """Wait (fairly, boundedly) for quota for ``endpoint`` and reserve it."""
        ...

    def acquire_sync(
        self, endpoint: str, *, thread_id: str | None = None, max_wait: float | None = None
    ) -> object:
        """Blocking variant of :meth:`acquire`."""
        ...

    def note_response(
        self,
        endpoint: str,
        *,
        status: int,
        rule: str | None,
        retry_after: float | None,
        thread_id: str | None = None,
    ) -> None:
        """Record an HTTP answer; on ``429`` apply the server-reported cooldown."""
        ...


@runtime_checkable
class AsyncRateLimitGate(RateLimitGate, Protocol):
    """A :class:`RateLimitGate` that can also record an answer *asynchronously*.

    ``note_response`` is synchronous, so it can only reach state that lives in this process. A limiter
    whose buckets sit in a shared async-only store (Redis) must also ``await`` the cooldown into that
    store, otherwise a ``429`` seen by one worker never reaches the others and they keep hammering a
    frozen rule. :class:`AnarchyBots.rate_limits.RateLimiter` provides :meth:`anote_response`;
    :class:`~AnarchyBots.transport.AsyncTransport` awaits it when it exists and falls back to the
    synchronous :meth:`note_response` otherwise. (The sync :class:`~AnarchyBots.transport.Transport`
    always uses ``note_response``: a blocking caller can only use blocking backends.)
    """

    async def anote_response(
        self,
        endpoint: str,
        *,
        status: int,
        rule: str | None,
        retry_after: float | None,
        thread_id: str | None = None,
    ) -> None:
        """Record an HTTP answer and apply a ``429`` cooldown to every backend, awaiting async ones."""
        ...
