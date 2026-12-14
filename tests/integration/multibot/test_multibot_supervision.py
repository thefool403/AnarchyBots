"""Supervisor branches: restart budget, healthy reset, listeners, hung stops, removal and verification."""

# ruff: noqa: PT018
from __future__ import annotations

import asyncio
from typing import Any

import pytest

from AnarchyBots.exceptions import ConfigurationError
from AnarchyBots.multibot import (
    ManagerConfig,
    UnknownBotError,
    WorkerState,
)
from AnarchyBots.testing import FakeClock

pytestmark = pytest.mark.integration


def _cfg(**kw: Any) -> ManagerConfig:
    kw.setdefault("lease", False)
    kw.setdefault("max_restarts", 2)
    return ManagerConfig(**kw)


async def _wait_state(fleet: Any, manager: Any, name: str, state: WorkerState) -> None:
    await fleet.until(lambda: manager.status(name).state is state, timeout=10)


async def test_the_restart_budget_is_bounded_and_a_manual_restart_revives_the_bot(
    small_fleet: Any,
) -> None:
    fleet = small_fleet
    manager = fleet.manager(config=_cfg())
    client = fleet.add_bot(manager, 0, commands=False)
    real = client.runtime.start_polling
    broken = {"on": True}

    async def start_polling(**kw: Any) -> Any:
        if broken["on"]:
            raise RuntimeError("cannot start")
        return await real(**kw)

    client.runtime.start_polling = start_polling  # type: ignore[method-assign]
    manager.start(fleet.name(0))
    await _wait_state(fleet, manager, fleet.name(0), WorkerState.FAILED)
    status = manager.status(fleet.name(0))
    assert status.restarts == 2  # exactly max_restarts attempts, then the circuit opens
    assert "restart budget exhausted" in (status.last_error or "")

    broken["on"] = False
    await manager.restart(fleet.name(0))  # a fresh budget
    await manager.wait_ready([fleet.name(0)])
    assert manager.status(fleet.name(0)).state is WorkerState.RUNNING
    assert manager.status(fleet.name(0)).restarts == 0


async def test_a_worker_that_stayed_healthy_starts_over_instead_of_exhausting_the_budget(
    small_fleet: Any,
) -> None:
    fleet = small_fleet
    clock = fleet.clock
    manager = fleet.manager(config=_cfg(healthy_after=60.0))
    client = fleet.add_bot(manager, 0, commands=False)
    real_wait = client.runtime.wait_polling
    crashes = {"n": 0}

    async def wait_polling() -> None:
        if crashes["n"] < 6:  # six crashes in a row, each after a long healthy stretch
            crashes["n"] += 1
            clock.advance(120.0)
            await client.runtime.stop_polling(2)  # a real crash leaves no poller behind
            raise RuntimeError("late crash")
        await real_wait()

    client.runtime.wait_polling = wait_polling  # type: ignore[method-assign]
    manager.start(fleet.name(0))
    await fleet.until(
        lambda: (
            manager.status(fleet.name(0)).restarts == 6
            and manager.status(fleet.name(0)).state is WorkerState.RUNNING
        ),
        timeout=10,
    )
    status = manager.status(fleet.name(0))
    assert status.restarts == 6 and status.consecutive_failures == 1  # never exhausted (limit is 2)


async def test_a_polling_worker_that_ends_by_itself_is_restarted(small_fleet: Any) -> None:
    fleet = small_fleet
    manager = fleet.manager(config=_cfg())
    client = fleet.add_bot(manager, 0, commands=False)
    real_wait = client.runtime.wait_polling
    calls = {"n": 0}

    async def wait_polling() -> None:
        calls["n"] += 1
        if calls["n"] == 1:
            await client.runtime.stop_polling(2)
            return  # "ended cleanly" although nobody asked it to stop
        await real_wait()

    client.runtime.wait_polling = wait_polling  # type: ignore[method-assign]
    manager.start(fleet.name(0))
    await fleet.until(lambda: calls["n"] >= 2, timeout=10)
    status = manager.status(fleet.name(0))
    assert status.restarts == 1 and "without being asked to stop" in (status.last_error or "")


async def test_error_listeners_run_in_the_worker_and_cannot_break_it(small_fleet: Any) -> None:
    fleet = small_fleet
    manager = fleet.manager(config=_cfg(max_restarts=0))
    seen: list[str] = []

    @manager.on_error
    def sync_listener(name: str, bot_id: str | None, exc: BaseException) -> None:
        seen.append(f"sync:{name}:{type(exc).__name__}")
        raise ValueError("a listener that raises is ignored")

    @manager.on_error
    async def async_listener(name: str, bot_id: str | None, exc: BaseException) -> None:
        seen.append(f"async:{name}")

    client = fleet.add_bot(manager, 0, commands=False)

    async def start_polling(**kw: Any) -> Any:
        raise RuntimeError("boom")

    client.runtime.start_polling = start_polling  # type: ignore[method-assign]
    manager.start(fleet.name(0))
    await _wait_state(fleet, manager, fleet.name(0), WorkerState.FAILED)
    assert seen == ["sync:bot-000:RuntimeError", "async:bot-000"]


async def test_stopping_never_started_stopped_and_restarting_workers_is_safe(
    small_fleet: Any,
) -> None:
    fleet = small_fleet
    manager = fleet.manager(config=_cfg())
    fleet.add_bot(manager, 0, commands=False)
    name = fleet.name(0)
    assert manager.status(name).state is WorkerState.CREATED
    assert (await manager.stop(name)).state is WorkerState.CREATED  # nothing to stop
    manager.start(name)
    manager.start(name)  # starting twice is a no-op
    await manager.wait_ready([name])
    await manager.stop(name)
    assert (await manager.stop(name)).state is WorkerState.STOPPED  # idempotent
    await manager.restart(name)
    await manager.wait_ready([name])
    assert manager.status(name).state is WorkerState.RUNNING
    await manager.stop_all()
    assert manager.status(name).state is WorkerState.STOPPED


async def test_a_stop_that_hangs_is_cut_off_at_the_deadline(
    small_fleet: Any, monkeypatch: Any
) -> None:
    fleet = small_fleet
    manager = fleet.manager(config=_cfg())
    client = fleet.add_bot(manager, 0, commands=False)
    name = fleet.name(0)
    manager.start(name)
    await manager.wait_ready([name])

    async def never_returns(*args: Any, **kwargs: Any) -> None:
        await asyncio.sleep(3600)

    monkeypatch.setattr(client.runtime, "stop_polling", never_returns)
    monkeypatch.setattr("AnarchyBots.multibot.worker._STOP_GRACE", 0.05)
    began = asyncio.get_running_loop().time()
    await asyncio.wait_for(manager.stop(name, timeout=0.05), 5)
    assert asyncio.get_running_loop().time() - began < 3
    assert manager.status(name).state is WorkerState.STOPPED
    assert not manager.entry(name).worker.running  # type: ignore[union-attr]


async def test_cancelling_a_stop_is_not_swallowed(small_fleet: Any, monkeypatch: Any) -> None:
    fleet = small_fleet
    manager = fleet.manager(config=_cfg())
    client = fleet.add_bot(manager, 0, commands=False)
    name = fleet.name(0)
    manager.start(name)
    await manager.wait_ready([name])

    async def slow(*args: Any, **kwargs: Any) -> None:
        await asyncio.sleep(3600)

    monkeypatch.setattr(client.runtime, "stop_polling", slow)
    task = asyncio.get_running_loop().create_task(manager.stop(name, timeout=30))
    await asyncio.sleep(0.05)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    worker = manager.entry(name).worker
    assert worker is not None and not worker.running  # the supervisor was cancelled and awaited too


async def test_stopping_a_standby_or_backing_off_worker_is_prompt(small_fleet: Any) -> None:
    fleet = small_fleet
    # A manual (non auto-advancing) clock: the 3600 s back-off then BLOCKS until the clock is advanced, which is
    # what makes RESTARTING a stable, observable state. With the fleet's auto-advancing clock the back-off
    # returns at once and the worker burns through its restart budget before the test can look.
    backoff_clock = FakeClock(auto_advance=False)
    manager = fleet.manager(
        config=_cfg(max_restarts=10, restart_initial_delay=3600.0, restart_max_delay=3600.0),
        clock=backoff_clock,
    )
    client = fleet.add_bot(manager, 0, commands=False)
    name = fleet.name(0)

    async def start_polling(**kw: Any) -> Any:
        raise RuntimeError("down")

    client.runtime.start_polling = start_polling  # type: ignore[method-assign]
    manager.start(name)
    await _wait_state(fleet, manager, name, WorkerState.RESTARTING)
    assert backoff_clock.pending_sleepers >= 1  # it really is parked in the (virtual) back-off
    began = asyncio.get_running_loop().time()
    # stop() must interrupt the 3600 s sleep (it would otherwise never return); any real bound far below the
    # virtual hour proves that, so it is generous enough for a starved machine
    await asyncio.wait_for(manager.stop(name), 60)
    assert asyncio.get_running_loop().time() - began < 55
    assert manager.status(name).state is WorkerState.STOPPED


async def test_remove_variants_and_unknown_names(small_fleet: Any) -> None:
    fleet = small_fleet
    manager = fleet.manager(config=_cfg())
    kept = fleet.add_bot(manager, 0, commands=False)
    dropped = fleet.add_bot(manager, 1, commands=False)
    await manager.remove(fleet.name(0), close=False)  # the caller keeps the client
    assert not kept.closed and fleet.name(0) not in manager
    await manager.remove(fleet.name(1))  # owned: closed with it
    assert dropped.closed
    with pytest.raises(UnknownBotError):
        await manager.remove("ghost")
    with pytest.raises(UnknownBotError):
        manager.status("ghost")
    with pytest.raises(UnknownBotError):
        manager.start("ghost")
    await kept.aclose()


async def test_verify_all_reports_per_bot_failures(small_fleet: Any) -> None:
    fleet = small_fleet
    manager = fleet.manager(config=_cfg())
    for i in range(3):
        fleet.add_bot(manager, i, handlers=False, commands=False)
    manager.create_client("alias-of-0", fleet.bots[0].token)
    fleet.server.revoke(fleet.bots[2])
    results = await manager.verify_all(return_exceptions=True)
    assert results[fleet.name(1)].bot.bot_id == fleet.bots[1].bot_id  # type: ignore[union-attr]
    assert type(results[fleet.name(2)]).__name__ == "InvalidTokenError"
    outcomes = {results[fleet.name(0)].__class__.__name__, results["alias-of-0"].__class__.__name__}  # type: ignore[union-attr]
    assert "DuplicateBotError" in outcomes  # one of the two names lost the race, the other won
    with pytest.raises(Exception):  # noqa: B017 - the first failure is raised
        await manager.verify_all()
    assert manager.get_by_bot_id(fleet.bots[1].bot_id) is manager.get(fleet.name(1))


async def test_webhook_registration_requires_a_verified_bot_and_a_valid_route(
    small_fleet: Any,
) -> None:
    fleet = small_fleet
    manager = fleet.manager(config=_cfg())
    fleet.add_bot(manager, 0, handlers=False, commands=False)
    with pytest.raises(ConfigurationError, match="route"):
        await manager.register_webhook(fleet.name(0), "short", ["whsec_test_secret_0123456789"])
    with pytest.raises(UnknownBotError):
        await manager.register_webhook(
            "ghost", "route-of-a-ghost-0123", ["whsec_test_secret_0123456789"]
        )
    route = await manager.register_webhook(
        fleet.name(0), "route-0123456789-ok", ["whsec_test_secret_0123456789"]
    )
    assert route == "route-0123456789-ok"
    assert manager.entry(fleet.name(0)).routes == [route]
    assert manager.get_by_bot_id(fleet.bots[0].bot_id) is manager.get(fleet.name(0))


async def test_shutdown_survives_a_client_that_fails_to_close(
    small_fleet: Any, monkeypatch: Any
) -> None:
    fleet = small_fleet
    manager = fleet.manager(config=_cfg())
    bad = fleet.add_bot(manager, 0, commands=False)
    good = fleet.add_bot(manager, 1, commands=False)
    manager.start_all()
    await manager.wait_ready()

    async def fails(*args: Any, **kwargs: Any) -> None:
        raise OSError("cannot close")

    monkeypatch.setattr(bad, "aclose", fails)
    await manager.shutdown()
    assert good.closed  # the other bot was still closed
