"""Polling lifecycle: cursor persistence, restarts, terminal errors, webhook-mode refusal, ack strategies."""

from __future__ import annotations

# ruff: noqa: PT018
import asyncio
from typing import Any

import pytest

from AnarchyBots.config import ClientConfig, EventConfig
from AnarchyBots.events import MissedEvents, PollerConflictError
from AnarchyBots.exceptions import AuthenticationError, WebhookModeError
from AnarchyBots.storage import MemoryStorage

pytestmark = pytest.mark.integration


def _says(harness: Any, *texts: str) -> None:
    for text in texts:
        harness.server.say(harness.thread, harness.ana, text)


async def test_the_cursor_survives_a_restart_and_nothing_is_replayed(harness: Any) -> None:
    storage = MemoryStorage()
    first: list[str] = []
    a = harness.client(storage=storage)
    a.add_handler(lambda e: first.append(e.message.content), "message")
    task = harness.spawn(a.run_polling(after="0"))
    _says(harness, "one", "two")
    await harness.until(lambda: len(first) == 2)
    await harness.until(lambda: a.runtime.poller.stats().committed_cursor)
    await harness.cancel(task)
    await a.aclose()
    stored = await storage.cursors.get(harness.bot.bot_id)
    assert stored is not None

    second: list[str] = []
    b = harness.client(storage=storage)  # a "restarted process": new client, same storage
    b.add_handler(lambda e: second.append(e.message.content), "message")
    task = harness.spawn(b.run_polling())
    _says(harness, "three")
    await harness.until(lambda: second)
    await harness.cancel(task)
    assert first == ["one", "two"]
    assert second == ["three"]  # "one" and "two" were not delivered again


async def _committed_cursor_after_a_poison_event(harness: Any, policy: str) -> str | None:
    storage = MemoryStorage()
    client = harness.client(storage=storage)
    client.configure_runtime(failure_policy=policy)
    errors: list[Any] = []

    @client.on("message")
    async def handle(event: Any) -> None:
        if event.message.content == "bad":
            raise RuntimeError("poison")

    client.on_error(errors.append)
    task = harness.spawn(client.run_polling(after="0"))
    _says(harness, "ok", "bad")
    await harness.until(lambda: errors)
    await harness.until(lambda: client.runtime.stats().dispatcher.handled >= 2)  # type: ignore[union-attr]
    await harness.cancel(task)
    return await storage.cursors.get(harness.bot.bot_id)


async def test_default_policy_acknowledges_a_failed_event_and_hold_does_not(harness: Any) -> None:
    assert await _committed_cursor_after_a_poison_event(harness, "ack_and_report") is not None
    assert await _committed_cursor_after_a_poison_event(harness, "hold") is None


async def test_polling_refuses_a_bot_that_reports_webhook_mode(harness: Any) -> None:
    hooked = harness.server.create_bot(
        name="Hooked", webhook_url="https://hook.example.com/anarchy"
    )
    harness.server.add_bot_to_thread(hooked, harness.thread)
    client = harness.client(hooked)
    with pytest.raises(WebhookModeError, match="webhook"):
        await client.start_polling()
    with pytest.raises(WebhookModeError):
        await client.run_polling()
    assert [r for r in harness.server.requests if r.endpoint == "GET /events"] == []
    # and the sync loop refuses too, without polling
    sync = harness.sync_client(hooked)
    with pytest.raises(WebhookModeError):
        sync.run_polling(lambda e: None)
    sync.close()
    assert [r for r in harness.server.requests if r.endpoint == "GET /events"] == []


async def test_an_invalid_token_stops_polling_without_retrying(harness: Any) -> None:
    client = harness.client()
    await client.start_polling(after="0")
    await harness.until(lambda: [r for r in harness.server.requests if r.endpoint == "GET /events"])
    harness.server.revoke(harness.bot)
    with pytest.raises(AuthenticationError):
        await asyncio.wait_for(client.wait_polling(), 5)
    polls_after = len([r for r in harness.server.requests if r.status == 401])
    assert polls_after == 1  # the 401 was not retried
    assert not client.runtime.polling


async def test_a_second_start_while_polling_is_a_conflict(harness: Any) -> None:
    client = harness.client()
    await client.start_polling(after="0")
    with pytest.raises(PollerConflictError):
        await client.start_polling()
    await client.stop_polling(2)
    assert not client.runtime.polling
    await client.start_polling()  # restart is allowed: new poller, same dispatcher
    assert client.runtime.polling
    await client.stop_polling(2)


async def test_stop_polling_is_idempotent_and_keeps_the_dispatcher_alive(harness: Any) -> None:
    client = harness.client()
    await client.stop_polling()  # never started: no-op
    got: list[str] = []
    client.add_handler(lambda e: got.append(e.message.content), "message")
    await client.start_polling(after="0")
    await client.stop_polling(2)
    await client.stop_polling(2)
    wire = harness.server.build_event(
        harness.bot,
        "message",
        harness.thread,
        message={
            "messageId": "9",
            "content": "pushed",
            "createdTime": "2026-12-01T00:00:00.000Z",
            "mentions": [],
            "author": {"uid": harness.ana.uid, "nickname": "Ana", "role": 101, "level": 1},
        },
    )
    assert await client.feed_event(wire) == "accepted"  # the dispatcher still works
    await client.runtime.dispatcher.wait_idle(2)
    assert got == ["pushed"]


async def test_an_invalid_stored_cursor_is_recovered_and_reported(harness: Any) -> None:
    storage = MemoryStorage()
    await storage.cursors.set(harness.bot.bot_id, "999999")
    client = harness.client(storage=storage)
    recovered: list[Any] = []
    client.runtime.on_invalid_cursor(recovered.append)
    got: list[str] = []
    client.add_handler(lambda e: got.append(e.message.content), "message")
    task = harness.spawn(client.run_polling())
    await harness.until(lambda: recovered)
    # "from the newest event" is the documented recovery: wait until that poll answered, then speak
    await harness.until(lambda: client.runtime.poller.stats().after not in (None, "999999"))
    _says(harness, "after recovery")
    await harness.until(lambda: got)
    await harness.cancel(task)
    assert recovered == ["999999"]
    assert got == ["after recovery"]


async def test_missed_and_poll_error_hooks_fan_out_and_are_isolated(harness: Any) -> None:
    client = harness.client()
    seen: list[Any] = []

    @client.on_missed
    def first(m: MissedEvents) -> None:
        seen.append(("first", m.new_cursor))
        raise RuntimeError("a hook that raises must not break the others")

    @client.on_missed
    async def second(m: MissedEvents) -> None:
        seen.append(("second", m.new_cursor))

    await client.runtime._fan_out_missed(MissedEvents("1", "9", 3))
    assert seen == [("first", "9"), ("second", "9")]


async def test_on_enqueue_ack_hands_events_over_a_durable_queue(harness: Any) -> None:
    config = ClientConfig(events=EventConfig(ack="on_enqueue"))
    client = harness.client(config=config)
    got: list[str] = []
    client.add_handler(lambda e: got.append(e.message.content), "message")
    task = harness.spawn(client.run_polling(after="0"))
    _says(harness, "via the queue")
    await harness.until(lambda: got)
    await harness.cancel(task)
    assert got == ["via the queue"]
    assert client.runtime.stats().worker is not None


async def test_cancelling_run_polling_shuts_down_gracefully(harness: Any) -> None:
    client = harness.client()
    got: list[str] = []
    client.add_handler(lambda e: got.append(e.message.content), "message")
    task = harness.spawn(client.run_polling(after="0"))
    _says(harness, "last words")
    await harness.until(lambda: got)
    before = {t for t in asyncio.all_tasks() if not t.done()}
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert not client.runtime.polling
    lingering = {t for t in asyncio.all_tasks() if not t.done()} - before
    assert not [t for t in lingering if "anarchy" in (t.get_name() or "")]


async def test_runtime_stats_are_counters_only(harness: Any) -> None:
    client = harness.client()
    client.add_handler(lambda e: None, "message")
    task = harness.spawn(client.run_polling(after="0"))
    _says(harness, "secret chat text")
    await harness.until(lambda: client.runtime.stats().dispatcher.handled >= 2)  # type: ignore[union-attr]
    await harness.cancel(task)
    stats = client.runtime_stats()
    assert stats is not None and stats.handlers == 1
    assert "secret chat text" not in repr(stats)
    assert "RuntimeStats" in repr(stats)
