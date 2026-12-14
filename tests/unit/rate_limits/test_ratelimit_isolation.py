"""100 synthetic bots on one backend and one address coordinator: isolation, fairness, cleanup."""

from __future__ import annotations

import asyncio

import pytest

from AnarchyBots.config import RateLimitConfig
from AnarchyBots.exceptions import RateLimitWaitTimeoutError
from AnarchyBots.rate_limits import IPCoordinator, MemoryBackend, RateLimiter
from AnarchyBots.testing.clock import FakeClock

N = 100
SEND = "POST /threads/:threadId/messages"
ME = "GET /me"


def bot_id(i: int) -> str:
    return f"6f1c2b9e-3d4a-4e5f-8a7b-{i:012d}"


def fleet(
    clock: FakeClock,
    config: RateLimitConfig,
    *,
    backend: MemoryBackend | None = None,
    ip: IPCoordinator | None = None,
) -> list[RateLimiter]:
    return [
        RateLimiter(
            config,
            bot_key=bot_id(i),
            clock=clock,
            backend=backend,
            ip_coordinator=ip,
        )
        for i in range(N)
    ]


async def test_each_bot_has_its_own_buckets_on_a_shared_backend() -> None:
    clock = FakeClock(start=1000.0)
    backend = MemoryBackend()
    bots = fleet(clock, RateLimitConfig(include_ip_rule=False), backend=backend)
    for rl in bots:  # every bot spends its whole per-chat burst
        for _ in range(3):
            assert (await rl.acquire(SEND, thread_id="1")).waited == 0.0
    assert clock.sleeps == []  # nobody was slowed down by anybody else
    for (
        rl
    ) in bots:  # and every bot is throttled by its *own* spent burst (refusals do not move time)
        with pytest.raises(RateLimitWaitTimeoutError) as exc:
            await rl.acquire(SEND, thread_id="1", max_wait=0)
        assert exc.value.needed == 2.0
        assert exc.value.bot_id == rl.bot_key
    # buckets: per bot one bot-send + one bot-thread
    assert len(backend) == 2 * N


async def test_a_server_429_for_one_bot_does_not_touch_the_others() -> None:
    clock = FakeClock(start=1000.0)
    backend = MemoryBackend()
    bots = fleet(clock, RateLimitConfig(include_ip_rule=False), backend=backend)
    victim = bots[42]
    victim.note_response(SEND, status=429, rule="bot-send", retry_after=20, thread_id="1")
    with pytest.raises(RateLimitWaitTimeoutError):
        await victim.acquire(SEND, thread_id="1", max_wait=1)
    for i, rl in enumerate(bots):
        if i != 42:
            assert (await rl.acquire(SEND, thread_id="1", max_wait=0)).waited == 0.0


async def test_private_backends_and_coordinators_never_interact() -> None:
    clock = FakeClock(start=1000.0)
    bots = fleet(clock, RateLimitConfig())  # each limiter builds its own state
    for rl in bots:
        for _ in range(60):  # the full address burst of *each* bot
            await rl.acquire("GET /brand/new/route")
    assert clock.sleeps == []


async def test_shared_address_quota_is_served_first_come_first_served_across_bots() -> None:
    clock = FakeClock(start=1000.0)
    backend = MemoryBackend()
    ip = IPCoordinator()
    bots = fleet(clock, RateLimitConfig(), backend=backend, ip=ip)
    order: list[int] = []
    waited: dict[int, float] = {}

    async def one(index: int, bot: int) -> None:
        permit = await bots[bot].acquire(ME)
        order.append(index)
        waited[index] = permit.waited

    # round robin: every bot asks twice, interleaved (200 requests share bot-api-ip: burst 60, 10/s)
    arrivals = [(r * N + i, i) for r in range(2) for i in range(N)]
    await asyncio.gather(*(one(index, bot) for index, bot in arrivals))
    assert order == list(range(2 * N))  # nobody overtakes: no bot is starved by the others
    # the address bucket spaces the 140 requests beyond the burst exactly 0.1 s apart
    assert clock.sleeps == [pytest.approx(0.1)] * (2 * N - 60)
    assert clock.monotonic() == pytest.approx(1000.0 + (2 * N - 60) * 0.1)
    assert all(rl.stats().acquired == 2 for rl in bots)  # every bot got exactly its two slots


async def test_shared_address_quota_across_bots_under_concurrency_matches_the_rule() -> None:
    clock = FakeClock(start=1000.0)
    bots = fleet(clock, RateLimitConfig(), backend=MemoryBackend(), ip=IPCoordinator())
    permits = await asyncio.gather(*(bots[i].acquire(ME) for i in range(N)))
    assert len(permits) == N
    assert sum(1 for p in permits if p.waited == 0.0) == 60  # exactly the address burst
    assert clock.monotonic() == pytest.approx(1000.0 + (N - 60) * 0.1)


async def test_no_state_crosses_between_bots() -> None:
    clock = FakeClock(start=1000.0)
    backend = MemoryBackend()
    bots = fleet(clock, RateLimitConfig(include_ip_rule=False), backend=backend)
    for i, rl in enumerate(bots):
        await rl.acquire(SEND, thread_id=str(i))
    for i in range(N):
        mine = f"anarchy:rl:bot:{bot_id(i)}:bot-thread:t:{i}"
        snap = backend.inspect(mine)
        assert snap is not None
        assert len(snap["window"]) == 1
        # the same chat id under another bot is a different bucket
        assert backend.inspect(f"anarchy:rl:bot:{bot_id((i + 1) % N)}:bot-thread:t:{i}") is None
    # stats are per limiter
    assert all(rl.stats().acquired == 1 for rl in bots)


async def test_resources_are_released_on_shutdown() -> None:
    clock = FakeClock(start=1000.0)
    backend = MemoryBackend()
    bots = fleet(clock, RateLimitConfig(), backend=backend)
    await asyncio.gather(*(rl.acquire(ME) for rl in bots))
    assert len(backend) == N + 1  # one bot-read bucket per bot + the shared address bucket
    assert all(rl.stats().waiting_now == 0 for rl in bots)
    await backend.aclose()
    assert len(backend) == 0
