"""AsyncTransport must await ``anote_response`` so a 429 cooldown reaches async-only shared backends.

Before the fix the async transport only called the *synchronous* ``note_response``; with a Redis-backed
limiter the cooldown stayed in the local process, so other workers kept hammering a frozen rule.
"""

from __future__ import annotations

from typing import Any

import httpx
import pytest

from AnarchyBots.auth import StaticCredentialProvider
from AnarchyBots.config import ClientConfig, RateLimitConfig, RetryConfig
from AnarchyBots.testing.clock import FakeClock
from AnarchyBots.transport import (
    AsyncRateLimitGate,
    AsyncTransport,
    RateLimitGate,
    RequestSpec,
    Transport,
)

READ_ME = RequestSpec(method="GET", endpoint="GET /me", path="/me", safety="read")
CREDS = StaticCredentialProvider("anb_test_0123456789abcdef0123456789abcdef")
TOO_MANY = {
    "anarchy:statuscode": 2105,
    "anarchy:error": "rate_limited",
    "anarchy:message": "Too many requests",
}
OK = {"anarchy:statuscode": 0, "anarchy:timestamp": "2026-11-11T12:00:00.123Z", "bot": {}}


class SyncOnlyLimiter:
    """Satisfies :class:`RateLimitGate` only (no ``anote_response``)."""

    def __init__(self) -> None:
        self.notes: list[dict[str, Any]] = []

    async def acquire(
        self, endpoint: str, *, thread_id: str | None = None, max_wait: float | None = None
    ) -> object:
        return object()

    def acquire_sync(
        self, endpoint: str, *, thread_id: str | None = None, max_wait: float | None = None
    ) -> object:
        return object()

    def note_response(
        self,
        endpoint: str,
        *,
        status: int,
        rule: str | None,
        retry_after: float | None,
        thread_id: str | None = None,
    ) -> None:
        self.notes.append(
            {"via": "sync", "status": status, "rule": rule, "retry_after": retry_after}
        )


class AsyncAwareLimiter(SyncOnlyLimiter):
    """Also offers the awaitable twin; the async transport must prefer it."""

    async def anote_response(
        self,
        endpoint: str,
        *,
        status: int,
        rule: str | None,
        retry_after: float | None,
        thread_id: str | None = None,
    ) -> None:
        self.notes.append(
            {"via": "async", "status": status, "rule": rule, "retry_after": retry_after}
        )


def _transport(limiter: Any, statuses: list[int], clock: FakeClock | None = None) -> AsyncTransport:
    queue = list(statuses)

    def handler(request: httpx.Request) -> httpx.Response:
        status = queue.pop(0)
        if status == 429:
            return httpx.Response(
                429, headers={"Retry-After": "2", "X-RateLimit-Rule": "bot-read"}, json=TOO_MANY
            )
        return httpx.Response(200, json=OK)

    return AsyncTransport(
        ClientConfig(retry=RetryConfig(max_attempts=3, jitter="none")),
        CREDS,
        limiter=limiter,
        httpx_transport=httpx.MockTransport(handler),
        clock=clock or FakeClock(),
    )


@pytest.mark.security
def test_protocols_describe_the_two_capabilities() -> None:
    assert isinstance(SyncOnlyLimiter(), RateLimitGate)
    assert not isinstance(SyncOnlyLimiter(), AsyncRateLimitGate)
    assert isinstance(AsyncAwareLimiter(), AsyncRateLimitGate)


@pytest.mark.security
async def test_async_transport_awaits_anote_response_when_available() -> None:
    limiter = AsyncAwareLimiter()
    transport = _transport(limiter, [429, 200])
    response = await transport.request(READ_ME)
    await transport.aclose()
    assert response.attempts == 2
    assert [n["via"] for n in limiter.notes] == ["async", "async"]  # every answer is reported
    assert limiter.notes[0] == {
        "via": "async",
        "status": 429,
        "rule": "bot-read",
        "retry_after": 2.0,
    }


@pytest.mark.security
async def test_async_transport_falls_back_to_sync_note_response() -> None:
    limiter = SyncOnlyLimiter()
    transport = _transport(limiter, [429, 200])
    await transport.request(READ_ME)
    await transport.aclose()
    assert [n["via"] for n in limiter.notes] == ["sync", "sync"]


@pytest.mark.security
async def test_a_failing_anote_response_never_breaks_the_request() -> None:
    class Exploding(AsyncAwareLimiter):
        async def anote_response(self, *args: Any, **kwargs: Any) -> None:
            raise RuntimeError("redis is down")

    transport = _transport(Exploding(), [200])
    response = await transport.request(READ_ME)
    await transport.aclose()
    assert response.http_status == 200


@pytest.mark.security
def test_sync_transport_keeps_using_the_blocking_note_response() -> None:
    limiter = AsyncAwareLimiter()
    queue = [429, 200]

    def handler(request: httpx.Request) -> httpx.Response:
        if queue.pop(0) == 429:
            return httpx.Response(429, headers={"Retry-After": "1"}, json=TOO_MANY)
        return httpx.Response(200, json=OK)

    transport = Transport(
        ClientConfig(retry=RetryConfig(max_attempts=3, jitter="none")),
        CREDS,
        limiter=limiter,
        httpx_transport=httpx.MockTransport(handler),
        clock=FakeClock(),
    )
    transport.request(READ_ME)
    transport.close()
    assert {n["via"] for n in limiter.notes} == {"sync"}


# ------------------------------------------------------------------ end to end with a real async-only backend
@pytest.mark.security
async def test_429_cooldown_reaches_an_async_only_redis_backend() -> None:
    """The scenario behind the bug: worker A sees a 429; worker B (same Redis) must be frozen too."""
    fakeredis = pytest.importorskip("fakeredis")
    pytest.importorskip("lupa")
    from fakeredis import FakeAsyncRedis

    from AnarchyBots.rate_limits import RateLimiter
    from AnarchyBots.rate_limits.redis_backend import RedisBackend

    server = fakeredis.FakeServer()
    clock = FakeClock()

    def limiter() -> RateLimiter:
        backend = RedisBackend(FakeAsyncRedis(server=server), server_time=False)
        assert not backend.supports_sync
        return RateLimiter(
            RateLimitConfig(max_wait=0.0), bot_key="bot-1", backend=backend, clock=clock
        )

    worker_a, worker_b = limiter(), limiter()
    transport = _transport(worker_a, [429, 429, 429], clock=clock)
    with pytest.raises(Exception):  # noqa: B017 - rate limited out after the retries
        await transport.request(READ_ME)
    await transport.aclose()

    # worker B never saw the 429, but the shared bucket is frozen: it must refuse to send right away
    from AnarchyBots.exceptions import RateLimitWaitTimeoutError

    with pytest.raises(RateLimitWaitTimeoutError):
        await worker_b.acquire("GET /me", max_wait=0.0)
