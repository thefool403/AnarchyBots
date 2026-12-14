"""RedisBackend (Lua) against fakeredis, plus conformance with the MemoryBackend reference."""

from __future__ import annotations

import asyncio
import os
import sys
import threading
from typing import TYPE_CHECKING, Any

import pytest
from rl_helpers import make_rule, req

from AnarchyBot.config import RateLimitConfig
from AnarchyBot.exceptions import ConfigurationError, MissingDependencyError
from AnarchyBot.rate_limits import (
    DEFAULT_RULES,
    IPCoordinator,
    MemoryBackend,
    RateLimitBackend,
    RateLimiter,
    RedisBackend,
)
from AnarchyBot.testing.clock import FakeClock

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

fakeredis = pytest.importorskip("fakeredis")
pytest.importorskip("lupa")  # fakeredis needs it to run Lua

NOW = 100.0
SEND = "POST /threads/:threadId/messages"
UNKNOWN = "GET /brand/new/route"


class Driver:
    """Uniform async/sync access so one scenario runs against every backend flavour."""

    def __init__(self, backend: RateLimitBackend, *, use_sync: bool) -> None:
        self.backend = backend
        self.use_sync = use_sync

    async def reserve(self, requests: Any, **kw: Any) -> Any:
        if self.use_sync:
            return self.backend.reserve_sync(requests, now=kw.pop("now", NOW), **kw)
        return await self.backend.reserve(requests, now=kw.pop("now", NOW), **kw)

    async def release(self, grants: Any) -> None:
        if self.use_sync:
            self.backend.release_sync(grants)
        else:
            await self.backend.release(grants)

    async def penalize(self, key: str, rule: Any, duration: float) -> None:
        if self.use_sync:
            self.backend.penalize_sync(key, rule, duration=duration, now=NOW)
        else:
            await self.backend.penalize(key, rule, duration=duration, now=NOW)

    async def waits(self, rule: Any, n: int, *, key: str = "k", **kw: Any) -> list[float]:
        return [(await self.reserve([req(key, rule)], **kw)).wait for _ in range(n)]


REAL_REDIS_URL = os.environ.get(
    "ANARCHY_TEST_REDIS_URL"
)  # a throw-away real server: the same scenarios run on it
REAL_KINDS = (
    ["real-redis-sync", "real-redis-async", "real-redis-sync-via-thread"] if REAL_REDIS_URL else []
)


@pytest.fixture(
    params=["memory", "redis-sync", "redis-async", "redis-sync-via-thread", *REAL_KINDS]
)
async def driver(request: pytest.FixtureRequest) -> AsyncIterator[Driver]:
    kind = request.param
    server = fakeredis.FakeServer()
    if kind.startswith("real-redis"):
        import redis
        import redis.asyncio

        assert REAL_REDIS_URL
        flush = redis.Redis.from_url(REAL_REDIS_URL)
        flush.flushdb()  # each scenario starts from an empty database (the scenarios reuse the key "k")
        flush.close()
        if kind == "real-redis-async":
            aclient = redis.asyncio.Redis.from_url(REAL_REDIS_URL)
            yield Driver(RedisBackend(aclient, server_time=False), use_sync=False)
            await aclient.aclose()
        else:
            sclient = redis.Redis.from_url(REAL_REDIS_URL)
            yield Driver(
                RedisBackend(sclient, server_time=False), use_sync=kind == "real-redis-sync"
            )
            sclient.close()
    elif kind == "memory":
        yield Driver(MemoryBackend(), use_sync=True)
    elif kind == "redis-sync":
        yield Driver(
            RedisBackend(fakeredis.FakeRedis(server=server), server_time=False), use_sync=True
        )
    elif kind == "redis-sync-via-thread":  # sync client driven from async code (to_thread)
        yield Driver(
            RedisBackend(fakeredis.FakeRedis(server=server), server_time=False), use_sync=False
        )
    else:
        from fakeredis import aioredis

        yield Driver(
            RedisBackend(aioredis.FakeRedis(server=server), server_time=False), use_sync=False
        )


def approx(x: float) -> Any:
    return pytest.approx(x, abs=2e-3)


# --------------------------------------------------------------------------- conformance


async def test_burst_then_refill(driver: Driver) -> None:
    got = await driver.waits(make_rule(burst=3, interval=1.0), 6)
    assert got == [approx(w) for w in (0, 0, 0, 1, 2, 3)]


async def test_refill_and_cap_at_burst(driver: Driver) -> None:
    rule = make_rule(burst=3, interval=1.0)
    assert await driver.waits(rule, 3) == [approx(0)] * 3
    assert await driver.waits(rule, 3, now=NOW + 2) == [approx(0), approx(0), approx(1)]
    assert await driver.waits(rule, 4, now=NOW + 10_000) == [approx(w) for w in (0, 0, 0, 1)]


async def test_window_cap(driver: Driver) -> None:
    rule = make_rule(burst=100, interval=0.001, cap=3, window=10.0)
    assert await driver.waits(rule, 7) == [approx(w) for w in (0, 0, 0, 10, 10, 10, 20)]


async def test_sliding_window(driver: Driver) -> None:
    rule = make_rule(burst=100, interval=0.001, cap=3, window=10.0)
    for t in (0.0, 5.0, 6.0):
        assert (await driver.reserve([req("k", rule)], now=t)).wait == approx(0)
    assert (await driver.reserve([req("k", rule)], now=6.0)).wait == approx(4.0)
    assert (await driver.reserve([req("k", rule)], now=6.0)).wait == approx(9.0)


async def test_penalty(driver: Driver) -> None:
    rule = make_rule(burst=3, interval=1.0)
    await driver.penalize("k", rule, 5.0)
    assert await driver.waits(rule, 3) == [approx(w) for w in (5, 6, 7)]


async def test_min_wait_is_a_lower_bound_and_queues(driver: Driver) -> None:
    rule = make_rule(burst=3)
    assert (await driver.reserve([req("k", rule)], min_wait=7.0)).wait == approx(7.0)
    assert (await driver.reserve([req("k", rule)])).wait == approx(7.0)


async def test_multi_bucket_is_atomic_and_refusal_commits_nothing(driver: Driver) -> None:
    a = make_rule("a", burst=1, interval=10.0)
    b = make_rule("b", burst=5, interval=1.0)
    first = await driver.reserve([req("A", a), req("B", b)])
    second = await driver.reserve([req("A", a), req("B", b)])
    assert (first.wait, second.wait) == (approx(0), approx(10))
    refused = await driver.reserve([req("A", a), req("B", b), req("C", b)], max_wait=5.0)
    assert refused.granted is False
    assert refused.wait == approx(20.0)
    assert refused.grants == ()
    # the refusal left no trace: the same caller now gets exactly the next slot
    assert (await driver.reserve([req("A", a), req("B", b)])).wait == approx(20.0)
    # a brand-new bucket in a refused request was not charged either: C is still full
    assert await driver.waits(b, 5, key="C") == [approx(0)] * 5


async def test_release_gives_the_slot_back_and_is_idempotent(driver: Driver) -> None:
    rule = make_rule(burst=1, interval=10.0)
    await driver.reserve([req("k", rule)])
    second = await driver.reserve([req("k", rule)])
    assert second.wait == approx(10.0)
    await driver.release(second.grants)
    await driver.release(second.grants)  # second release must not credit again
    assert (await driver.reserve([req("k", rule)])).wait == approx(10.0)
    assert (await driver.reserve([req("k", rule)])).wait == approx(20.0)


async def test_release_multi_bucket(driver: Driver) -> None:
    a = make_rule("a", burst=1, interval=10.0)
    b = make_rule("b", burst=1, interval=10.0)
    r = await driver.reserve([req("A", a), req("B", b)])
    await driver.release(r.grants)
    assert (await driver.reserve([req("A", a), req("B", b)])).wait == approx(0.0)
    await driver.release(())  # empty release is a no-op


async def test_cost_greater_than_one(driver: Driver) -> None:
    rule = make_rule(burst=3, interval=1.0)
    assert (await driver.reserve([req("k", rule, 2)])).wait == approx(0)
    assert (await driver.reserve([req("k", rule, 2)])).wait == approx(1.0)


async def test_invalid_requests_are_rejected_before_any_state_change(driver: Driver) -> None:
    rule = make_rule(burst=3)
    with pytest.raises(ValueError, match="duplicate"):
        await driver.reserve([req("k", rule), req("k", rule)])
    with pytest.raises(ValueError, match="cost"):
        await driver.reserve([req("k", rule, 99)])


# --------------------------------------------------------------------------- redis specifics


@pytest.fixture
def server() -> Any:
    return fakeredis.FakeServer()


async def test_concurrent_async_reservations_are_atomic(server: Any) -> None:
    from fakeredis import aioredis

    be = RedisBackend(aioredis.FakeRedis(server=server), server_time=False)
    rule = make_rule(burst=10, interval=1e6, cap=1000, window=1e9)
    results = await asyncio.gather(*(be.reserve([req("k", rule)], now=NOW) for _ in range(30)))
    ws = sorted(r.wait for r in results)
    assert ws[:10] == [approx(0)] * 10
    assert ws[10:] == [approx(1e6 * k) for k in range(1, 21)]


def test_concurrent_threads_share_one_quota(server: Any) -> None:
    rule = make_rule(burst=20, interval=1e6, cap=1000, window=1e9)
    out: list[float] = []
    lock = threading.Lock()
    barrier = threading.Barrier(4)

    def worker() -> None:
        # each worker has its own client/backend object, as separate processes would
        be = RedisBackend(fakeredis.FakeRedis(server=server), server_time=False)
        barrier.wait()
        mine = [be.reserve_sync([req("k", rule)], now=NOW).wait for _ in range(10)]
        with lock:
            out.extend(mine)

    threads = [threading.Thread(target=worker) for _ in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    out.sort()
    assert out[:20] == [approx(0)] * 20
    assert out[20:] == [approx(1e6 * k) for k in range(1, 21)]


def test_server_clock_is_used_by_default(server: Any) -> None:
    be = RedisBackend(fakeredis.FakeRedis(server=server))
    rule = make_rule(burst=2, interval=1000.0)
    # `now` is ignored: even a nonsense value gives the same result because Redis TIME decides
    waits = [be.reserve_sync([req("k", rule)], now=v).wait for v in (0.0, 5e9, -3.0, 123.0)]
    assert waits[0] == approx(0)
    assert waits[1] == approx(0)
    assert waits[2] == pytest.approx(1000.0, abs=1.0)
    assert waits[3] == pytest.approx(2000.0, abs=1.0)


def test_keys_are_namespaced_per_bucket_and_expire(server: Any) -> None:
    client = fakeredis.FakeRedis(server=server)
    be = RedisBackend(client, server_time=False)
    rule = make_rule(burst=2, interval=1.0, window=30.0)
    be.reserve_sync([req("anarchy:rl:bot:bot-1:bot-send", rule)], now=NOW)
    be.reserve_sync([req("anarchy:rl:bot:bot-2:bot-send", rule)], now=NOW)
    keys = sorted(k.decode() for k in client.keys("*"))
    assert keys == [
        "anarchy:rl:bot:bot-1:bot-send",
        "anarchy:rl:bot:bot-1:bot-send:log",
        "anarchy:rl:bot:bot-2:bot-send",
        "anarchy:rl:bot:bot-2:bot-send:log",
    ]
    assert 0 < client.pttl("anarchy:rl:bot:bot-1:bot-send") <= 30_000 + 60_000 + 2_000
    # bot-2 untouched by bot-1's traffic
    for _ in range(2):
        be.reserve_sync([req("anarchy:rl:bot:bot-1:bot-send", rule)], now=NOW)
    assert be.reserve_sync([req("anarchy:rl:bot:bot-2:bot-send", rule)], now=NOW).wait == approx(0)


async def test_stats_and_repr(server: Any) -> None:
    be = RedisBackend(fakeredis.FakeRedis(server=server))
    assert (await be.stats()) == {"backend": "redis", "asyncio": False, "server_time": True}
    assert "RedisBackend" in repr(be)
    assert be.supports_sync is True
    await be.aclose()  # does not close a client it does not own


async def test_async_client_refuses_blocking_use(server: Any) -> None:
    from fakeredis import aioredis

    be = RedisBackend(aioredis.FakeRedis(server=server))
    assert be.supports_sync is False
    rule = make_rule()
    with pytest.raises(ConfigurationError, match="asyncio"):
        be.reserve_sync([req("k", rule)], now=NOW)
    with pytest.raises(ConfigurationError):
        be.release_sync(())
    with pytest.raises(ConfigurationError):
        be.penalize_sync("k", rule, duration=1.0, now=NOW)


async def test_aclose_closes_only_owned_clients(server: Any) -> None:
    from fakeredis import aioredis

    closed: list[bool] = []

    class Spy(aioredis.FakeRedis):  # type: ignore[misc]
        async def aclose(self, *args: Any, **kw: Any) -> None:
            closed.append(True)
            await super().aclose(*args, **kw)

    not_owned = RedisBackend(Spy(server=server))
    await not_owned.aclose()
    assert closed == []
    owned = RedisBackend(Spy(server=server), owns_client=True)
    await owned.aclose()
    assert closed == [True]


def test_from_url_requires_the_redis_extra(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setitem(sys.modules, "redis", None)
    with pytest.raises(MissingDependencyError) as exc:
        RedisBackend.from_url("redis://localhost:6379/0")
    assert exc.value.extra == "redis"
    assert 'pip install "anarchy-bot-sdk[redis]"' in str(exc.value)


async def test_from_url_builds_lazy_clients_without_leaking_the_url() -> None:
    be = RedisBackend.from_url("redis://:s3cret@localhost:6399/0")
    assert "s3cret" not in repr(be)
    assert be.supports_sync is False
    await be.aclose()
    sync = RedisBackend.from_url("redis://localhost:6399/0", use_asyncio=False)
    assert sync.supports_sync is True
    await sync.aclose()


# --------------------------------------------------------------------------- with the limiter


def _limiter(backend: RedisBackend, clock: FakeClock, **kw: Any) -> RateLimiter:
    return RateLimiter(RateLimitConfig(), bot_key="bot-1", backend=backend, clock=clock, **kw)


async def test_workers_of_one_bot_share_the_quota_through_redis(server: Any) -> None:
    from fakeredis import aioredis

    clock = FakeClock(start=1000.0)
    one = _limiter(RedisBackend(aioredis.FakeRedis(server=server), server_time=False), clock)
    two = _limiter(RedisBackend(aioredis.FakeRedis(server=server), server_time=False), clock)
    for _ in range(3):
        await one.acquire(SEND, thread_id="1")
    permit = await two.acquire(
        SEND, thread_id="1"
    )  # another process, same bot: bot-thread is spent
    assert permit.waited == approx(2.0)
    assert clock.sleeps[0] == approx(2.0)


async def test_different_bots_do_not_share_buckets_in_redis(server: Any) -> None:
    from fakeredis import aioredis

    clock = FakeClock(start=1000.0)
    client = aioredis.FakeRedis(server=server)
    a = RateLimiter(
        RateLimitConfig(include_ip_rule=False),
        bot_key="bot-a",
        clock=clock,
        backend=RedisBackend(client, server_time=False),
    )
    b = RateLimiter(
        RateLimitConfig(include_ip_rule=False),
        bot_key="bot-b",
        clock=clock,
        backend=RedisBackend(client, server_time=False),
    )
    for _ in range(3):
        await a.acquire(SEND, thread_id="1")
    assert (await b.acquire(SEND, thread_id="1")).waited == 0.0
    assert clock.sleeps == []


async def test_server_429_reaches_other_workers_through_redis(server: Any) -> None:
    from fakeredis import aioredis

    clock = FakeClock(start=1000.0)
    one = _limiter(RedisBackend(aioredis.FakeRedis(server=server), server_time=False), clock)
    two = _limiter(RedisBackend(aioredis.FakeRedis(server=server), server_time=False), clock)
    await one.anote_response(SEND, status=429, rule="bot-send", retry_after=30.0, thread_id="1")
    permit = await two.acquire(SEND, thread_id="1", max_wait=60)  # never saw the 429 itself
    assert permit.waited == approx(30.0)


async def test_address_quota_is_shared_by_processes_behind_one_address(server: Any) -> None:
    from fakeredis import aioredis

    clock = FakeClock(start=1000.0)
    ip_backend = RedisBackend(aioredis.FakeRedis(server=server), server_time=False)
    ip = IPCoordinator(backend=ip_backend)
    one = RateLimiter(RateLimitConfig(), bot_key="bot-1", clock=clock, ip_coordinator=ip)
    two = RateLimiter(RateLimitConfig(), bot_key="bot-2", clock=clock, ip_coordinator=ip)
    for _ in range(30):
        await one.acquire(UNKNOWN)
        await two.acquire(UNKNOWN)
    assert clock.sleeps == []
    await one.acquire(UNKNOWN)
    assert clock.sleeps[0] == approx(0.1)


def test_sync_limiter_over_a_sync_redis_client(server: Any) -> None:
    clock = FakeClock(start=1000.0)
    rl = _limiter(RedisBackend(fakeredis.FakeRedis(server=server), server_time=False), clock)
    for _ in range(3):
        rl.acquire_sync(SEND, thread_id="1")
    rl.note_response(SEND, status=429, rule="bot-send", retry_after=5.0, thread_id="1")
    assert rl.acquire_sync(SEND, thread_id="1", max_wait=10).waited == approx(5.0)


async def test_sync_limiter_call_over_an_asyncio_client_is_a_configuration_error(
    server: Any,
) -> None:
    from fakeredis import aioredis

    rl = _limiter(
        RedisBackend(aioredis.FakeRedis(server=server), server_time=False), FakeClock(start=1000.0)
    )
    with pytest.raises(ConfigurationError, match="async"):
        rl.acquire_sync(SEND, thread_id="1")


async def test_cancelled_waiter_returns_its_redis_reservation(server: Any) -> None:
    from fakeredis import aioredis

    clock = FakeClock(start=1000.0, auto_advance=False)
    rl = _limiter(RedisBackend(aioredis.FakeRedis(server=server), server_time=False), clock)
    for _ in range(3):
        await rl.acquire(SEND, thread_id="1")
    victim = asyncio.create_task(rl.acquire(SEND, thread_id="1"))
    for _ in range(200):
        if clock.pending_sleepers == 1:
            break
        await asyncio.sleep(0)
    assert clock.pending_sleepers == 1
    victim.cancel()
    with pytest.raises(asyncio.CancelledError):
        await victim
    client = aioredis.FakeRedis(server=server)
    log = await client.zcard("anarchy:rl:bot:bot-1:bot-thread:t:1:log")
    assert log == 3  # the cancelled waiter's window entry was removed


def test_default_rules_are_what_the_script_receives() -> None:
    # sanity: every default rule round-trips through the argument builder without error
    be = RedisBackend(fakeredis.FakeRedis(), server_time=False)
    for name, rule in DEFAULT_RULES.items():
        res = be.reserve_sync([req(f"x:{name}", rule)], now=NOW)
        assert res.granted
        assert res.wait == 0.0
