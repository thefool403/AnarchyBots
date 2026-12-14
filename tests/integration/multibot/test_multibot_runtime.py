"""Shared address quota, resource cleanup, webhook routing, cross-process standby, bounds and cancellation."""

# ruff: noqa: PT018
from __future__ import annotations

import asyncio
import gc
import json
import time
from types import SimpleNamespace
from typing import Any

import psutil
import pytest

from AnarchyBots import AsyncAnarchyClient
from AnarchyBots.config import ClientConfig, RateLimitConfig, RuleOverride
from AnarchyBots.exceptions import ClosedClientError, ConfigurationError
from AnarchyBots.multibot import ManagerConfig, ManagerFullError, MultiBotManager, WorkerState
from AnarchyBots.rate_limits import IPCoordinator
from AnarchyBots.storage import MemoryStorage
from AnarchyBots.testing import FakeClock
from AnarchyBots.testing.signing import sign_webhook
from AnarchyBots.utils.clock import SystemClock

pytestmark = pytest.mark.integration

N = 100


# ---------------------------------------------------------------------------- fair shared quota
def _fast_ip_quota() -> ClientConfig:
    """The upstream address quota (60 burst, 10/s) shrunk so the test needs milliseconds, not seconds."""
    rule = RuleOverride(burst=20, refill_interval=0.005)
    return ClientConfig(rate_limit=RateLimitConfig(rule_overrides={"bot-api-ip": rule}))


async def _all_me(clients: list[AsyncAnarchyClient]) -> tuple[float, list[float]]:
    latencies: list[float] = []

    async def one(client: AsyncAnarchyClient) -> None:
        began = time.perf_counter()
        await client.me()
        latencies.append(time.perf_counter() - began)

    start = time.perf_counter()
    await asyncio.gather(*(one(c) for c in clients))
    return time.perf_counter() - start, latencies


async def test_bots_behind_one_address_share_one_fairly_paced_quota(fleet: Any) -> None:
    manager = fleet.manager(clock=SystemClock())  # real time: the pacing is what is being measured
    cfg = _fast_ip_quota()
    clients = [
        fleet.add_bot(
            manager, i, handlers=False, commands=False, fake_clock=False, client_config=cfg
        )
        for i in range(N)
    ]
    shared_elapsed, latencies = await _all_me(clients)

    # 100 requests, 20 of them in the burst, the other 80 paced at 5 ms: ~0.4 s end to end
    assert shared_elapsed >= 80 * 0.005 * 0.7
    assert max(latencies) < 5.0  # bounded: nobody starved
    waits = sorted(
        c.rate_limit_stats().rules["bot-api-ip"].max_wait  # type: ignore[union-attr]
        for c in clients
    )
    assert waits[-1] < 3.0
    assert sum(1 for w in waits if w == 0.0) >= 15  # the burst really was immediate
    # and FIFO fairness: 100 callers share the pacing, no single caller waited for all the others
    assert waits[-1] <= shared_elapsed + 0.5

    # control: the same 100 bots WITHOUT a shared coordinator are not paced against each other
    lone = [
        AsyncAnarchyClient(
            token=fleet.bots[i].token,
            httpx_transport=fleet.server.async_transport(),
            config=cfg,
        )
        for i in range(N)
    ]
    try:
        unshared_elapsed, _ = await _all_me(lone)
    finally:
        await asyncio.gather(*(c.aclose() for c in lone))
    # Deterministic control (no wall-clock comparison, which flips under CPU contention): behind the shared
    # coordinator most of the 100 callers really had to wait for the address quota, whereas an unshared client
    # owns the whole burst, so its single request can never wait for it.
    assert sum(c.rate_limit_stats().rules["bot-api-ip"].waited for c in clients) >= 30  # type: ignore[union-attr]
    assert all(c.rate_limit_stats().rules["bot-api-ip"].waited == 0 for c in lone)  # type: ignore[union-attr]
    assert unshared_elapsed >= 0.0
    assert manager.stats().ip_coordinator == "manager"


async def test_created_clients_share_the_managers_ip_coordinator_and_keep_private_state(
    fleet: Any,
) -> None:
    manager = fleet.manager()
    a = fleet.add_bot(manager, 0)
    b = fleet.add_bot(manager, 1)
    assert a.rate_limiter.ip_coordinator is b.rate_limiter.ip_coordinator is manager.ip_coordinator  # type: ignore[union-attr]
    assert a.rate_limiter is not b.rate_limiter
    assert a.storage is not b.storage
    own = IPCoordinator(name="mine")
    custom = MultiBotManager(ip_coordinator=own)
    assert custom.ip_coordinator is own
    await custom.shutdown()


async def test_a_client_built_elsewhere_warns_or_is_refused(fleet: Any) -> None:
    outsider = AsyncAnarchyClient(
        token=fleet.bots[0].token, httpx_transport=fleet.server.async_transport()
    )
    relaxed = MultiBotManager()
    relaxed.add("outsider", outsider)  # allowed, with a warning (documented)
    strict = MultiBotManager(ManagerConfig(require_shared_ip=True))
    with pytest.raises(ConfigurationError, match="IPCoordinator"):
        strict.add("outsider", outsider)
    adopted = AsyncAnarchyClient(
        token=fleet.bots[1].token,
        httpx_transport=fleet.server.async_transport(),
        ip_coordinator=strict.ip_coordinator,
    )
    strict.add("adopted", adopted)
    await asyncio.gather(relaxed.shutdown(), strict.shutdown(), outsider.aclose(), adopted.aclose())


# ---------------------------------------------------------------------------- bounds
async def test_capacity_names_and_closed_manager_are_enforced(small_fleet: Any) -> None:
    manager = small_fleet.manager(config=ManagerConfig(max_bots=3, lease=False))
    for i in range(3):
        small_fleet.add_bot(manager, i, handlers=False, commands=False)
    with pytest.raises(ManagerFullError):
        manager.create_client("one-too-many", small_fleet.bots[3].token)
    with pytest.raises(ValueError, match="bot name"):
        manager.create_client("bad\nname", small_fleet.bots[3].token)
    with pytest.raises(Exception, match="already registered"):
        manager.create_client(small_fleet.name(0), small_fleet.bots[0].token)
    await manager.shutdown()
    await manager.shutdown()  # idempotent
    assert manager.closed
    with pytest.raises(ClosedClientError):
        manager.create_client("late", small_fleet.bots[4].token)
    with pytest.raises(ClosedClientError):
        manager.start(small_fleet.name(0))
    with pytest.raises(ClosedClientError):
        _ = manager.webhook_router


async def test_startup_verification_is_bounded_by_the_gate(fleet: Any) -> None:
    manager = fleet.manager(config=ManagerConfig(startup_concurrency=4, lease=False))
    fleet.populate(manager, handlers=False, commands=False)
    peak = 0
    running = 0
    real_me = AsyncAnarchyClient.me

    async def counting_me(self: AsyncAnarchyClient) -> Any:
        nonlocal peak, running
        running += 1
        peak = max(peak, running)
        try:
            await asyncio.sleep(0.01)
            return await real_me(self)
        finally:
            running -= 1

    AsyncAnarchyClient.me = counting_me  # type: ignore[method-assign]
    try:
        manager.start_all()
        await manager.wait_ready(timeout=30)
    finally:
        AsyncAnarchyClient.me = real_me  # type: ignore[method-assign]
    assert 1 <= peak <= 4
    assert all(s.state is WorkerState.RUNNING for s in manager.statuses())


# ---------------------------------------------------------------------------- cleanup
def _handles() -> int:
    proc = psutil.Process()
    return proc.num_handles() if hasattr(proc, "num_handles") else proc.num_fds()


async def _cycle(fleet: Any) -> None:
    manager = fleet.manager()
    fleet.populate(manager)
    manager.start_all()
    await manager.wait_ready(timeout=30)
    fleet.say_to_everybody("cycle")
    await fleet.until(lambda: all("cycle" in r for r in fleet.received))
    clients = [manager.get(fleet.name(i)) for i in range(N)]
    await manager.shutdown()
    assert all(c.closed for c in clients)  # every pool closed, every storage released
    assert all(c.pool_stats().closed for c in clients)
    assert all(not c.runtime.polling for c in clients)
    for received in fleet.received:
        received.clear()
    # drop every reference to this cycle (a closed manager still holds its closed clients, like any object)
    fleet.managers.remove(manager)
    fleet.server.clear_requests()


async def test_shutdown_leaves_no_tasks_connections_or_memory_behind(fleet: Any) -> None:
    await asyncio.sleep(0)
    baseline_tasks = {t for t in asyncio.all_tasks() if not t.done()}
    gc.collect()
    await _cycle(fleet)  # warm-up: imports, caches, the thread pool
    await asyncio.sleep(0.05)
    gc.collect()
    handles_before, rss_before = _handles(), psutil.Process().memory_info().rss

    await _cycle(fleet)
    await asyncio.sleep(0.05)
    gc.collect()
    handles_after, rss_after = _handles(), psutil.Process().memory_info().rss

    leaked = {t for t in asyncio.all_tasks() if not t.done()} - baseline_tasks
    assert not leaked, [t.get_name() for t in leaked][:5]
    assert handles_after <= handles_before + 60, (handles_before, handles_after)
    assert rss_after - rss_before < 40 * 1024 * 1024, (rss_before, rss_after)  # bounded growth


async def test_cancelling_the_whole_run_shuts_everything_down(small_fleet: Any) -> None:
    baseline = {t for t in asyncio.all_tasks() if not t.done()}
    holder: list[Any] = []
    parked = (
        asyncio.Event()
    )  # main is idle on its long sleep: the run is up and the cancel is unambiguous

    async def main() -> None:
        async with small_fleet.manager() as manager:
            holder.append(manager)
            small_fleet.populate(manager)
            manager.start_all()
            await manager.wait_ready(timeout=60)
            assert manager.stats().running == small_fleet.n
            parked.set()
            await asyncio.sleep(3600)

    task = asyncio.get_running_loop().create_task(main())
    await asyncio.wait_for(
        parked.wait(), 120
    )  # event-based: no polling race with wait_ready's completion
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(task, 120)
    manager = holder[0]
    assert manager.closed
    assert all(manager.get(n).closed for n in manager.names)

    def stragglers() -> set[asyncio.Task[Any]]:
        return (
            {t for t in asyncio.all_tasks() if not t.done()} - baseline - {asyncio.current_task()}
        )

    # a leak is a task that is STILL alive after a generous grace period (a task finishing its last step on a
    # loaded machine is not a leak)
    await small_fleet.until(lambda: not stragglers(), timeout=30)
    assert not stragglers()


async def test_a_cancelled_caller_of_wait_ready_really_stops(
    small_fleet: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``task.cancel()`` landing in the loop iteration where ``wait_ready`` completes must not be lost.

    Regression test for CPython gh-86296: on Python 3.11 ``asyncio.wait_for`` swallowed such a cancellation, so
    the cancelled caller carried on running (it showed up as a hung 'cancel the whole run' test). ``wait_ready``
    now waits through ``utils.aio.wait_within`` (``asyncio.timeout``), which has no such race."""
    manager = small_fleet.manager()
    small_fleet.add_bot(manager, 0, handlers=False, commands=False)
    name = small_fleet.name(0)
    loop = asyncio.get_running_loop()
    holder: dict[str, asyncio.Task[Any]] = {}
    polls = 0
    real_status = MultiBotManager.status

    def status(self: MultiBotManager, which: str) -> Any:
        nonlocal polls
        polls += 1
        if polls < 3 or "task" not in holder:
            return real_status(self, which)  # still CREATED: keep polling
        # the poll that observes "settled": queue the cancellation for the very loop iteration in which the
        # poller finishes, so completion and cancellation race exactly
        loop.call_soon(holder["task"].cancel)
        return SimpleNamespace(state=WorkerState.RUNNING)

    monkeypatch.setattr(MultiBotManager, "status", status)

    async def long_lived_caller() -> None:
        await manager.wait_ready([name], timeout=60)
        await asyncio.sleep(
            3600
        )  # a supervisor that idles after start-up: it must still be cancellable

    holder["task"] = loop.create_task(long_lived_caller())
    done, _ = await asyncio.wait({holder["task"]}, timeout=30)
    if not done:  # the cancellation was swallowed: clean up, then fail
        holder["task"].cancel()
        await asyncio.gather(holder["task"], return_exceptions=True)
        pytest.fail("task.cancel() was swallowed by wait_ready: the caller kept running")
    assert holder["task"].cancelled()


# ---------------------------------------------------------------------------- webhook routing
async def test_webhook_bots_are_routed_by_unique_routes_and_verified_identity(
    small_fleet: Any,
) -> None:
    fleet, server = small_fleet, small_fleet.server
    hooked = [0, 1, 2]
    secrets = {i: f"whsec_test_bot_{i}_0123456789" for i in hooked}
    for i in hooked:
        server.set_webhook(fleet.bots[i], f"https://hook.example.com/{i}", secret=secrets[i])
    clock = FakeClock()
    manager = fleet.manager(clock=clock)
    for i in range(6):
        fleet.add_bot(manager, i, commands=False)
    routes = {i: f"route-for-bot-{i}-abcdefghij" for i in hooked}
    for i in hooked:
        await manager.register_webhook(fleet.name(i), routes[i], [secrets[i]])
    manager.start_all()
    await manager.wait_ready(timeout=20)
    assert [manager.status(fleet.name(i)).mode for i in range(6)] == ["webhook"] * 3 + [
        "polling"
    ] * 3

    def delivery(target: int, text: str, *, secret: str) -> tuple[bytes, dict[str, str]]:
        wire = server.build_event(
            fleet.bots[target],
            "message",
            fleet.threads[target],
            message={
                "messageId": "7",
                "content": text,
                "createdTime": "2026-12-01T00:00:00.000Z",
                "mentions": [],
                "author": {"uid": fleet.user.uid, "nickname": "Ana", "role": 101, "level": 1},
            },
        )
        body = json.dumps(wire, separators=(",", ":")).encode()
        return body, sign_webhook(body, secret, timestamp=int(clock.time()))

    router = manager.webhook_router
    body, headers = delivery(0, "to zero", secret=secrets[0])
    assert (await router.handle(routes[0], body, headers)).action == "accepted"
    assert (await router.handle(routes[0], body, headers)).action == "duplicate"

    # a route is NOT identity: bot 1's route + bot 1's valid signature, but a body that names bot 0
    cross_body, cross_headers = delivery(0, "smuggled", secret=secrets[1])
    crossed = await router.handle(routes[1], cross_body, cross_headers)
    assert not crossed.ok and crossed.action == "rejected"
    assert not (await router.handle("no-such-route-at-all", body, headers)).ok

    # polling bots keep working next to them
    server.say(fleet.threads[4], fleet.user, "polling hello")
    await fleet.until(
        lambda: "to zero" in fleet.received[0] and "polling hello" in fleet.received[4]
    )
    await asyncio.sleep(0.2)
    assert fleet.received[0] == ["to zero"]
    assert fleet.received[1] == [] and fleet.received[2] == []
    assert all("smuggled" not in r for r in fleet.received)
    # webhook-mode bots never poll
    polled = {r.bot_id for r in server.requests if r.endpoint == "GET /events"}
    assert polled.isdisjoint({fleet.bots[i].bot_id for i in hooked})
    assert polled == {fleet.bots[i].bot_id for i in (3, 4, 5)}

    await manager.remove(fleet.name(0))  # its route disappears with it
    assert not (await router.handle(routes[0], body, headers)).ok


# ---------------------------------------------------------------------------- cross-process standby
async def test_two_managers_sharing_storage_never_poll_the_same_bot_at_once(
    small_fleet: Any,
) -> None:
    fleet, server = small_fleet, small_fleet.server
    shared = MemoryStorage()
    cfg = ManagerConfig(standby_retry=0.05, lease_ttl=30.0)
    seen_a: list[str] = []
    seen_b: list[str] = []

    def make(label: str, sink: list[str]) -> MultiBotManager:
        manager = MultiBotManager(
            cfg, storage=shared, httpx_transport=server.async_transport(), clock=None
        )
        fleet.managers.append(manager)
        client = manager.create_client("x", fleet.bots[0].token, clock=FakeClock())
        client.on("message")(lambda e, s=sink: s.append(e.message.content))
        del label
        return manager

    a, b = make("a", seen_a), make("b", seen_b)
    a.start("x")
    await a.wait_ready()
    assert a.status("x").state is WorkerState.RUNNING
    b.start("x")
    await fleet.until(lambda: b.status("x").state is WorkerState.STANDBY, timeout=10)

    for text in ("one", "two", "three"):
        server.say(fleet.threads[0], fleet.user, text)
    await fleet.until(lambda: len(seen_a) == 3)
    await asyncio.sleep(0.3)
    assert seen_a == ["one", "two", "three"] and seen_b == []  # the standby saw nothing
    assert b.status("x").state is WorkerState.STANDBY

    await a.stop("x")  # releases the lease: the standby takes over
    await fleet.until(lambda: b.status("x").state is WorkerState.RUNNING, timeout=10)
    for text in ("four", "five"):
        server.say(fleet.threads[0], fleet.user, text)
    await fleet.until(lambda: len(seen_b) == 2)
    assert seen_b == ["four", "five"]  # it continued from the shared cursor: nothing replayed
    assert seen_a == ["one", "two", "three"]
