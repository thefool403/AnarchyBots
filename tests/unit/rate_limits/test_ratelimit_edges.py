"""Edge and failure paths of the limiter and the backends (errors, refusals, bookkeeping)."""

from __future__ import annotations

import logging
from typing import Any

import pytest
from rl_helpers import make_rule, req

from AnarchyBots.config import RateLimitConfig
from AnarchyBots.exceptions import RateLimitWaitTimeoutError
from AnarchyBots.rate_limits import (
    IPCoordinator,
    MemoryBackend,
    RateLimiter,
    RedisBackend,
    Reservation,
)
from AnarchyBots.testing.clock import FakeClock

SEND = "POST /threads/:threadId/messages"
ICON = "PUT /me/icon"


def limiter(clock: FakeClock, config: RateLimitConfig | None = None, **kw: Any) -> RateLimiter:
    return RateLimiter(config or RateLimitConfig(), bot_key="bot-1", clock=clock, **kw)


class FailingReserve(MemoryBackend):
    """Backend whose reservation blows up (e.g. Redis outage)."""

    def reserve_sync(self, *a: Any, **k: Any) -> Reservation:
        raise RuntimeError("store down")

    async def reserve(self, *a: Any, **k: Any) -> Reservation:
        raise RuntimeError("store down")


class FailingRelease(MemoryBackend):
    def release_sync(self, grants: Any) -> None:
        raise RuntimeError("cannot release")

    async def release(self, grants: Any) -> None:
        raise RuntimeError("cannot release")


async def test_backend_failure_while_reserving_propagates_and_leaves_no_waiter(
    clock: FakeClock,
) -> None:
    rl = limiter(clock, backend=FailingReserve())
    with pytest.raises(RuntimeError, match="store down"):
        await rl.acquire(SEND, thread_id="1")
    assert rl.stats().waiting_now == 0


def test_sync_backend_failure_while_reserving_propagates(clock: FakeClock) -> None:
    rl = limiter(clock, backend=FailingReserve())
    with pytest.raises(RuntimeError, match="store down"):
        rl.acquire_sync(SEND, thread_id="1")


def test_sync_local_cooldown_longer_than_max_wait_fails_fast(clock: FakeClock) -> None:
    rl = limiter(clock)
    rl.note_response(SEND, status=429, rule="bot-send", retry_after=100, thread_id="1")
    with pytest.raises(RateLimitWaitTimeoutError) as exc:
        rl.acquire_sync(SEND, thread_id="1")
    assert exc.value.needed == 100.0
    assert clock.sleeps == []
    assert rl.stats().rejected_timeout == 1


async def test_failure_to_return_a_reservation_is_logged_not_raised(
    clock: FakeClock, caplog: pytest.LogCaptureFixture
) -> None:
    class Boom(FakeClock):
        async def sleep(self, delay: float) -> None:
            raise RuntimeError("sleep failed")

        def sleep_sync(self, delay: float) -> None:
            raise RuntimeError("sleep failed")

    caplog.set_level(logging.WARNING, logger="AnarchyBots.rate_limits")
    boom = Boom(start=1000.0)
    rl = RateLimiter(RateLimitConfig(), bot_key="bot-1", clock=boom, backend=FailingRelease())
    for _ in range(3):
        await rl.acquire(SEND, thread_id="1")
    with pytest.raises(RuntimeError, match="sleep failed"):  # the original error wins
        await rl.acquire(SEND, thread_id="1")
    assert "could not return an unused rate-limit reservation" in caplog.text
    caplog.clear()
    rl2 = RateLimiter(RateLimitConfig(), bot_key="bot-2", clock=boom, backend=FailingRelease())
    for _ in range(3):
        rl2.acquire_sync(SEND, thread_id="1")
    with pytest.raises(RuntimeError, match="sleep failed"):
        rl2.acquire_sync(SEND, thread_id="1")
    assert "could not return an unused rate-limit reservation" in caplog.text


async def test_first_phase_refusal_with_a_dedicated_address_backend(clock: FakeClock) -> None:
    ip = IPCoordinator(backend=MemoryBackend())
    rl = limiter(clock, ip_coordinator=ip)
    for _ in range(3):
        await rl.acquire(ICON)
    with pytest.raises(
        RateLimitWaitTimeoutError
    ) as exc:  # next upload: 60 s > 30 s, refused by the bot bucket
        await rl.acquire(ICON)
    assert exc.value.needed == 60.0
    rl2 = limiter(FakeClock(start=1000.0), ip_coordinator=IPCoordinator(backend=MemoryBackend()))
    for _ in range(3):
        rl2.acquire_sync(ICON)
    with pytest.raises(RateLimitWaitTimeoutError):
        rl2.acquire_sync(ICON)


async def test_a_shorter_second_429_never_shortens_the_cooldown(clock: FakeClock) -> None:
    rl = limiter(clock)
    rl.note_response(SEND, status=429, rule="bot-send", retry_after=20, thread_id="1")
    rl.note_response(SEND, status=429, rule="bot-send", retry_after=3, thread_id="1")
    assert (await rl.acquire(SEND, thread_id="1", max_wait=60)).waited == 20.0


async def test_async_note_response_variants(clock: FakeClock) -> None:
    disabled = limiter(clock, RateLimitConfig(enabled=False))
    await disabled.anote_response(SEND, status=429, rule="bot-send", retry_after=50)
    assert disabled.stats().server_429s == 1
    assert (await disabled.acquire(SEND, thread_id="1")).waited == 0.0

    rl = limiter(FakeClock(start=1000.0))
    # chat unknown for a per-chat rule: only the local (rule-wide) cool-down can be applied
    await rl.anote_response(SEND, status=429, rule="bot-thread", retry_after=4)
    assert (await rl.acquire(SEND, thread_id="9")).waited == 4.0


def test_releasing_grants_of_an_unknown_bucket_is_a_no_op() -> None:
    donor = MemoryBackend()
    rule = make_rule(burst=2)
    grants = donor.reserve_sync([req("k", rule)], now=0.0).grants
    other = MemoryBackend()
    other.release_sync(grants)  # nothing to give back, nothing breaks
    assert other.inspect("k") is None


async def test_redis_backend_without_a_closable_client() -> None:
    class Script:
        def __call__(self, **_: Any) -> Any:
            return [b"1", b"0.000"]

    class Client:
        async def execute_command(self, *a: Any, **k: Any) -> Any:  # looks like an asyncio client
            return None

        def register_script(self, _: str) -> Script:
            return Script()

    be = RedisBackend(Client(), owns_client=True)
    await be.aclose()  # no aclose/close on the client: nothing to do, no error


def test_ip_coordinator_exposes_its_name() -> None:
    assert IPCoordinator(name="egress-1").name == "egress-1"
    assert IPCoordinator(name="a b").bucket_key("ns") == "ns:rl:ip:a%20b:bot-api-ip"
