"""100 synthetic bots on one server: no credential, cursor, event or command-registry crossover."""

# ruff: noqa: PT018
from __future__ import annotations

import asyncio
from collections import Counter
from typing import Any

import pytest

from AnarchyBots.multibot import WorkerState

pytestmark = pytest.mark.integration

N = 100


async def _up(fleet: Any) -> Any:
    manager = fleet.manager()
    fleet.populate(manager)
    manager.start_all()
    ready = await manager.wait_ready(timeout=30)
    assert {s.state for s in ready.values()} == {WorkerState.RUNNING}
    return manager


async def test_one_hundred_bots_are_fully_isolated(fleet: Any) -> None:
    manager = await _up(fleet)
    server = fleet.server
    assert len(manager) == N

    # the registry knows each bot by the id the *server* reported for its token
    for i, bot in enumerate(fleet.bots):
        assert manager.get_by_bot_id(bot.bot_id) is manager.get(fleet.name(i))

    # every bot gets: a line in its own chat, one broadcast to the shared chat, its own command and a
    # command that belongs to the NEXT bot (which this bot never registered)
    for i in range(N):
        server.say(fleet.threads[i], fleet.user, f"hello-{i}")
    fleet.say_to_everybody("to-all")
    for i in range(N):
        server.say(fleet.threads[i], fleet.user, f"!cmd{i:03d}")
        server.say(fleet.threads[i], fleet.user, f"!cmd{(i + 1) % N:03d}")

    await fleet.until(lambda: all(len(r) == 4 for r in fleet.received))
    await fleet.until(lambda: len(fleet.sent()) >= N)
    await asyncio.sleep(0.2)  # a wrong extra reply would show up now

    # -- event crossover: each bot saw exactly its own four messages
    for i in range(N):
        assert Counter(fleet.received[i]) == Counter(
            [f"hello-{i}", "to-all", f"!cmd{i:03d}", f"!cmd{(i + 1) % N:03d}"]
        ), i

    # -- command-registry crossover: bot i answered only its own command, with its own token, in its own chat
    replies = fleet.sent()
    assert len(replies) == N
    by_content = {r.json()["content"]: r for r in replies}
    assert set(by_content) == {f"pong-{i}" for i in range(N)}
    for i, bot in enumerate(fleet.bots):
        request = by_content[f"pong-{i}"]
        assert request.bot_id == bot.bot_id
        assert request.headers["authorization"] == f"Bot {bot.token}"
        assert request.path.endswith(f"/threads/{fleet.threads[i].thread_id}/messages")
    for i in range(N):
        mine = manager.get(fleet.name(i)).commands
        for j in range(N):
            assert (mine.get_command(f"cmd{j:03d}") is not None) is (i == j)

    # -- the dispatchers, command apps and storages are distinct objects
    clients = [manager.get(fleet.name(i)) for i in range(N)]
    assert len({id(c.dispatcher) for c in clients}) == N
    assert len({id(c.commands) for c in clients}) == N
    assert len({id(c.storage) for c in clients}) == N

    await manager.stop_all()

    # -- credential crossover: the requests the server authenticated as bot i are exactly the attempts of
    #    client i (a swapped token would make some bot's count exceed its own client's attempts)
    per_bot = Counter(r.bot_id for r in server.requests if r.status != 0)
    for i, bot in enumerate(fleet.bots):
        attempts = clients[i].pool_stats().attempts_total
        assert per_bot[bot.bot_id] <= attempts <= per_bot[bot.bot_id] + 2, i
    tokens_on_the_wire = {r.headers["authorization"] for r in server.requests}
    assert tokens_on_the_wire == {f"Bot {b.token}" for b in fleet.bots}

    # -- cursor crossover: each bot's cursor lives only in its own storage, under its own id
    for i in range(0, N, 7):
        storage = clients[i].storage
        assert await storage.cursors.get(fleet.bots[i].bot_id) is not None
        for j in (0, 1, 33, 99):
            if j != i:
                assert await storage.cursors.get(fleet.bots[j].bot_id) is None


async def test_an_event_for_one_bot_never_reaches_another_dispatcher(fleet: Any) -> None:
    manager = await _up(fleet)
    target = 41
    client = manager.get(fleet.name(target))
    wire = fleet.server.build_event(
        fleet.bots[target],
        "message",
        fleet.threads[target],
        message={
            "messageId": "1",
            "content": "meant for 41 only",
            "createdTime": "2026-12-01T00:00:00.000Z",
            "mentions": [],
            "author": {"uid": fleet.user.uid, "nickname": "Ana", "role": 101, "level": 1},
        },
    )
    results = [await manager.get(fleet.name(i)).feed_event(wire) for i in (0, 40, 41, 42, 99)]
    assert results == ["foreign", "foreign", "accepted", "foreign", "foreign"]
    await fleet.until(lambda: "meant for 41 only" in fleet.received[target])
    assert all("meant for 41 only" not in r for i, r in enumerate(fleet.received) if i != target)
    assert client.dispatcher.stats().foreign == 0
    assert manager.get(fleet.name(0)).dispatcher.stats().foreign == 1


async def test_one_failing_subset_does_not_disturb_the_rest(fleet: Any, monkeypatch: Any) -> None:
    revoked, poisoned, crashing = range(10), range(10, 20), range(20, 30)
    manager = fleet.manager()
    reports: list[tuple[str, str | None, str]] = []
    manager.on_error(lambda name, bot_id, exc: reports.append((name, bot_id, type(exc).__name__)))

    for i in range(N):
        client = fleet.add_bot(manager, i, commands=False)
        if i in poisoned:
            fleet.errors[i].clear()

            @client.on("message")
            async def boom(event: Any) -> None:
                raise RuntimeError("handler exploded")

        if i in crashing:
            real = client.runtime.start_polling
            calls = {"n": 0}

            async def flaky(*, _real: Any = real, _calls: dict[str, int] = calls, **kw: Any) -> Any:
                _calls["n"] += 1
                if _calls["n"] == 1:
                    raise RuntimeError("simulated worker crash")
                return await _real(**kw)

            monkeypatch.setattr(client.runtime, "start_polling", flaky)

    manager.start_all()
    await fleet.until(
        lambda: all(manager.status(fleet.name(i)).state is WorkerState.RUNNING for i in range(N))
    )
    for i in revoked:
        fleet.server.revoke(fleet.bots[i])
    await fleet.until(
        lambda: all(manager.status(fleet.name(i)).state is WorkerState.FAILED for i in revoked)
    )

    fleet.say_to_everybody("to-all")
    healthy = [i for i in range(N) if i not in revoked]
    await fleet.until(lambda: all("to-all" in fleet.received[i] for i in healthy))

    for (
        i
    ) in revoked:  # terminal: only these bots ended, with the stable cause, and were not restarted
        status = manager.status(fleet.name(i))
        assert status.state is WorkerState.FAILED
        assert status.last_error_cause == "invalid_token"
        assert status.restarts == 0
        assert "anb_" not in (status.last_error or "")
    for i in crashing:  # a crash is restarted with back-off and then runs normally
        status = manager.status(fleet.name(i))
        assert status.state is WorkerState.RUNNING and status.restarts == 1, i
        assert status.last_error and "simulated worker crash" in status.last_error
    for i in (
        poisoned
    ):  # a failing handler is reported by that bot's own hook and never stops its worker
        assert manager.status(fleet.name(i)).state is WorkerState.RUNNING
        await fleet.until(lambda i=i: fleet.errors[i])
    others = list(range(30, N))
    assert all(manager.status(fleet.name(i)).restarts == 0 for i in others)
    assert all(manager.status(fleet.name(i)).state is WorkerState.RUNNING for i in others)
    assert all(not fleet.errors[i] for i in others)
    assert all("to-all" not in fleet.received[i] for i in revoked)

    expected = {(fleet.name(i), "InvalidTokenError") for i in revoked} | {
        (fleet.name(i), "RuntimeError") for i in crashing
    }
    assert {(n, t) for n, _bid, t in reports} == expected  # exactly the failing bots were reported
    assert manager.stats().by_state == {"running": 90, "failed": 10}


async def test_stopping_or_removing_one_bot_leaves_the_others_running(fleet: Any) -> None:
    manager = await _up(fleet)
    victim, removed = fleet.name(5), fleet.name(6)
    status = await manager.stop(victim)
    assert status.state is WorkerState.STOPPED
    assert not manager.get(victim).closed  # stopping keeps the client usable for REST calls
    removed_client = manager.get(removed)
    await manager.remove(removed)
    assert removed_client.closed and removed not in manager

    fleet.say_to_everybody("after the stop")
    alive = [i for i in range(N) if i not in (5, 6)]
    await fleet.until(lambda: all("after the stop" in fleet.received[i] for i in alive))
    await asyncio.sleep(0.2)
    assert "after the stop" not in fleet.received[5]
    assert "after the stop" not in fleet.received[6]
    assert manager.stats().by_state == {"running": 98, "stopped": 1}

    await manager.restart(victim)  # a stopped worker can be restarted on its own
    await manager.wait_ready([victim])
    assert manager.status(victim).state is WorkerState.RUNNING


async def test_two_names_for_one_token_are_refused(fleet: Any) -> None:
    manager = fleet.manager()
    fleet.add_bot(manager, 0, handlers=False, commands=False)
    manager.create_client("alias", fleet.bots[0].token)
    await manager.verify(fleet.name(0))
    from AnarchyBots.multibot import DuplicateBotError

    with pytest.raises(DuplicateBotError, match="same bot"):
        await manager.verify("alias")
    manager.start("alias")
    await manager.wait_ready(["alias"])
    status = manager.status("alias")
    assert (
        status.state is WorkerState.FAILED
    )  # a duplicate identity is terminal for that entry only
    assert "same bot" in (status.last_error or "")
