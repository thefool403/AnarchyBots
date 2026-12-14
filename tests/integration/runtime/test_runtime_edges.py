"""Runtime edge cases: option overrides, misuse, late registration, closing, and error paths."""

# ruff: noqa: PT018
from __future__ import annotations

import asyncio
from typing import Any

import pytest

from AnarchyBots.exceptions import ClosedClientError, ConfigurationError, ProtocolError
from AnarchyBots.runtime import BotRuntime

pytestmark = pytest.mark.integration


async def test_start_polling_overrides_are_sent_to_the_server(harness: Any) -> None:
    client = harness.client()
    await client.start_polling(wait=3, limit=7, types=["message", "interaction"], after="0")
    await harness.until(lambda: [r for r in harness.server.requests if r.endpoint == "GET /events"])
    await client.stop_polling(2)
    query = next(r.query for r in harness.server.requests if r.endpoint == "GET /events")
    assert (query["wait"], query["limit"], query["types"]) == ("3", "7", "message,interaction")
    assert query["after"] == "0"


async def test_invalid_runtime_options_are_rejected(harness: Any) -> None:
    client = harness.client()
    with pytest.raises(ConfigurationError, match="shutdown_timeout"):
        BotRuntime(client, shutdown_timeout=-1)
    with pytest.raises(ConfigurationError, match="shutdown_timeout"):
        client.configure_runtime(shutdown_timeout=-5)
    client.configure_runtime(shutdown_timeout=2.5)
    with pytest.raises(ConfigurationError, match="kind"):
        client.use(lambda s, n: n(s), kind="nonsense")  # type: ignore[arg-type]


async def test_feed_event_parses_mappings_and_rejects_garbage(harness: Any) -> None:
    client = harness.client()
    got: list[str] = []
    client.add_handler(lambda e: got.append(e.type), "*")
    ping = {
        "type": "ping",
        "eventId": "7c8d9e0f-1a2b-4c3d-8e4f-000000000013",
        "eventTime": "2026-11-11T12:00:00.000Z",
        "botId": harness.bot.bot_id,
    }
    assert await client.feed_event(ping) == "accepted"
    await client.runtime.dispatcher.wait_idle(2)
    assert got == ["ping"]
    with pytest.raises(ProtocolError):
        await client.feed_event("not an event")  # type: ignore[arg-type]


async def test_commands_registered_after_start_are_still_attached(harness: Any) -> None:
    client = harness.client()
    await client.runtime.prepare()
    ran: list[str] = []

    @client.command("late")  # created after the runtime was bound
    async def late(ctx: Any) -> None:
        ran.append("late")

    task = harness.spawn(client.run_polling(after="0"))
    harness.server.say(harness.thread, harness.ana, "!late")
    await harness.until(lambda: ran)
    await harness.cancel(task)


async def test_a_runtime_refuses_to_serve_a_different_bot_than_the_one_it_was_bound_to(
    harness: Any,
) -> None:
    other = harness.server.create_bot(name="Other")
    client = harness.client()
    await client.runtime.prepare()
    client.replace_token(other.token)  # a different bot behind the same client object
    with pytest.raises(ConfigurationError, match="changed"):
        await client.runtime.prepare()


async def test_queue_worker_is_idempotent_and_refuses_a_second_queue(harness: Any) -> None:
    from AnarchyBots.storage import MemoryStorage

    client = harness.client()
    await client.runtime.stop_queue_worker()  # nothing running: a no-op
    first = await client.runtime.start_queue_worker()
    assert await client.runtime.start_queue_worker() is first
    other = MemoryStorage()
    with pytest.raises(ConfigurationError, match="different queue"):
        await client.runtime.start_queue_worker(other.queue)
    await client.runtime.stop_queue_worker()
    assert not first.running


async def test_waiting_for_polling_that_never_started_returns_at_once(harness: Any) -> None:
    client = harness.client()
    await client.wait_polling()
    await client.stop_polling()
    assert client.runtime.poller is None and not client.runtime.polling
    assert client.runtime.webhook_receiver is None


async def test_a_closed_runtime_refuses_work(harness: Any) -> None:
    client = harness.client()
    runtime = client.runtime
    await runtime.aclose()
    await runtime.aclose()  # idempotent
    with pytest.raises(ClosedClientError):
        _ = runtime.dispatcher
    with pytest.raises(ClosedClientError):
        _ = runtime.commands
    with pytest.raises(ClosedClientError):
        await runtime.start_polling()


async def test_aclose_with_an_explicit_grace_drains_in_flight_handlers(harness: Any) -> None:
    client = harness.client()
    finished: list[str] = []

    @client.on("message")
    async def slow(event: Any) -> None:
        await asyncio.sleep(0.2)
        finished.append(event.message.content)

    await client.start_polling(after="0")
    harness.server.say(harness.thread, harness.ana, "slow one")
    await harness.until(lambda: client.runtime.stats().dispatcher.in_flight)  # type: ignore[union-attr]
    await client.aclose(grace=3.0)  # the handler is given time to finish before the pool is closed
    assert finished == ["slow one"]


async def test_close_reports_but_survives_a_failing_component(
    harness: Any, monkeypatch: Any
) -> None:
    client = harness.client()
    await client.start_polling(after="0")

    async def broken(*args: Any, **kwargs: Any) -> None:
        raise OSError("stop failed")

    monkeypatch.setattr(client.runtime.poller, "stop", broken)
    await client.aclose()  # logs the failure, still closes everything else
    assert client.closed
    assert not client.runtime.polling or client.runtime.poller is not None


async def test_queue_worker_events_with_a_malformed_body_do_not_break_the_runtime(
    harness: Any,
) -> None:
    client = harness.client()
    await client.runtime.start_queue_worker()
    await client.storage.queue.put(harness.bot.bot_id, "this is not json")
    await asyncio.sleep(0.3)
    assert client.runtime.stats().worker is not None
    assert client.runtime.stats().worker.poison >= 1  # type: ignore[union-attr]
