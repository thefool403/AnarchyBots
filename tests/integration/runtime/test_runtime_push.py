"""Push intake (``feed_webhook``) and the blocking synchronous ``run_polling``."""

# ruff: noqa: PT018

from __future__ import annotations

import asyncio
import json
import threading
from dataclasses import replace
from typing import Any

import pytest
from pydantic import SecretStr

from AnarchyBots.config import ClientConfig, WebhookConfig
from AnarchyBots.exceptions import ConfigurationError, WebhookModeError
from AnarchyBots.testing.signing import sign_webhook

pytestmark = pytest.mark.integration

SECRET = "whsec_test_0123456789abcdef"


def _message_wire(harness: Any, text: str = "hi", *, bot: Any = None) -> dict[str, Any]:
    return harness.server.build_event(
        bot or harness.bot,
        "message",
        harness.thread,
        message={
            "messageId": "90210",
            "content": text,
            "createdTime": "2026-12-01T00:00:00.000Z",
            "mentions": [],
            "author": {"uid": harness.ana.uid, "nickname": "Ana", "role": 101, "level": 1},
        },
    )


def _signed(
    client: Any, wire: dict[str, Any], *, age: int = 0, secret: str = SECRET
) -> tuple[bytes, dict[str, str]]:
    body = json.dumps(wire, separators=(",", ":")).encode()
    return body, sign_webhook(body, secret, timestamp=int(client.clock.time()) - age)


def _webhook_client(harness: Any, **kwargs: Any) -> Any:
    config = ClientConfig(webhook=WebhookConfig(secrets=(SecretStr(SECRET),)))
    return harness.client(config=config, **kwargs)


async def test_a_signed_delivery_is_queued_and_handled_out_of_band(harness: Any) -> None:
    client = _webhook_client(harness)
    got: list[str] = []
    client.add_handler(lambda e: got.append(e.message.content), "message")
    body, headers = _signed(client, _message_wire(harness, "from the webhook"))
    result = await client.feed_webhook(body, headers)
    assert result.ok and result.action == "accepted"
    await harness.until(lambda: got)
    assert got == ["from the webhook"]


async def test_a_redelivery_is_acknowledged_but_handled_once(harness: Any) -> None:
    client = _webhook_client(harness)
    got: list[str] = []
    client.add_handler(lambda e: got.append(e.event_id), "message")
    body, headers = _signed(client, _message_wire(harness))
    first = await client.feed_webhook(body, headers)
    second = await client.feed_webhook(body, headers)
    third = await asyncio.gather(*(client.feed_webhook(body, headers) for _ in range(5)))
    assert first.action == "accepted"
    assert second.action == "duplicate" and second.ok
    assert all(r.action == "duplicate" for r in third)
    await harness.until(lambda: got)
    await client.runtime.dispatcher.wait_idle(2)
    assert len(got) == 1


async def test_bad_signatures_stale_timestamps_and_other_bots_are_rejected(harness: Any) -> None:
    client = _webhook_client(harness)
    got: list[Any] = []
    client.add_handler(got.append, "*")
    wire = _message_wire(harness)

    body, headers = _signed(client, wire, secret="not-the-secret")
    assert (await client.feed_webhook(body, headers)).status == 401

    body, headers = _signed(client, wire, age=3600)
    assert (await client.feed_webhook(body, headers)).status == 401

    body, headers = _signed(client, wire)
    assert (await client.feed_webhook(body + b" ", headers)).status == 401  # tampered body

    other = harness.server.create_bot(name="Other")
    foreign = _message_wire(harness, bot=other)  # correctly signed, but for another bot
    body, headers = _signed(client, foreign)
    result = await client.feed_webhook(body, headers)
    assert not result.ok and result.action == "rejected"

    await asyncio.sleep(0.05)
    assert got == []  # nothing reached a handler


async def test_a_failed_durable_enqueue_is_not_acknowledged_and_can_be_retried(
    harness: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    client = _webhook_client(harness)
    got: list[str] = []
    client.add_handler(lambda e: got.append(e.event_id), "message")
    body, headers = _signed(client, _message_wire(harness))
    queue = client.storage.queue
    real_put = queue.put

    async def broken(*args: Any, **kwargs: Any) -> Any:
        raise OSError("disk full")

    monkeypatch.setattr(queue, "put", broken)
    failed = await client.feed_webhook(body, headers)
    assert failed.status >= 500 and failed.action == "failed"

    monkeypatch.setattr(queue, "put", real_put)
    retried = await client.feed_webhook(body, headers)  # the same delivery, retried by Anarchy
    assert retried.action == "accepted"
    await harness.until(lambda: got)


async def test_feed_webhook_needs_a_secret(harness: Any) -> None:
    client = harness.client()
    body, headers = _signed(client, _message_wire(harness))
    with pytest.raises(ConfigurationError, match="secret"):
        await client.feed_webhook(body, headers)
    # an explicit secret works, and can be rotated on the receiver afterwards
    result = await client.feed_webhook(body, headers, secrets=[SECRET])
    assert result.action == "accepted"
    receiver = client.runtime.webhook_receiver
    assert receiver is not None
    receiver.verifier.replace_secrets(["new-secret", SECRET])  # overlap during rotation


# ---------------------------------------------------------------------------- synchronous client
async def _run_sync(
    harness: Any, client: Any, handler: Any, **kwargs: Any
) -> tuple[threading.Event, Any]:
    stop = threading.Event()
    task = asyncio.get_running_loop().run_in_executor(
        None, lambda: client.run_polling(handler, should_stop=stop.is_set, **kwargs)
    )
    return stop, task


async def test_sync_run_polling_delivers_events_to_a_plain_function(harness: Any) -> None:
    client = harness.sync_client()
    got: list[str] = []
    stop, task = await _run_sync(
        harness,
        client,
        lambda e: got.append(e.message.content) if e.type == "message" else None,
        after="0",
    )
    harness.server.say(harness.thread, harness.ana, "sync hello")
    await harness.until(lambda: got)
    stop.set()
    await asyncio.wait_for(task, 10)
    assert got == ["sync hello"]
    assert client.storage.cursors.get_sync(harness.bot.bot_id) is not None
    client.close()


async def test_sync_run_polling_ignores_duplicate_event_ids(harness: Any) -> None:
    client = harness.sync_client()
    got: list[str] = []
    stop, task = await _run_sync(
        harness, client, lambda e: got.append(e.event_id), types=["message"], after="0"
    )
    wire = _message_wire(harness)
    harness.server.push_event(harness.bot, dict(wire))
    harness.server.push_event(harness.bot, dict(wire))
    await harness.until(lambda: got)
    await asyncio.sleep(0.4)
    stop.set()
    await asyncio.wait_for(task, 10)
    assert got == [wire["eventId"]]
    client.close()


async def test_sync_run_polling_reports_handler_errors_and_continues(harness: Any) -> None:
    client = harness.sync_client()
    ok: list[str] = []
    failures: list[tuple[str, str]] = []

    def handler(event: Any) -> None:
        if event.type != "message":
            return
        if event.message.content == "bad":
            raise ValueError("nope")
        ok.append(event.message.content)

    stop, task = await _run_sync(
        harness,
        client,
        handler,
        after="0",
        on_error=lambda e, exc: failures.append((e.type, type(exc).__name__)),
    )
    harness.server.say(harness.thread, harness.ana, "bad")
    harness.server.say(harness.thread, harness.ana, "good")
    await harness.until(lambda: ok)
    stop.set()
    await asyncio.wait_for(task, 10)
    assert failures == [("message", "ValueError")]
    assert ok == ["good"]
    client.close()


async def test_sync_run_polling_can_stop_on_the_first_error_and_keep_the_page_unacked(
    harness: Any,
) -> None:
    client = harness.sync_client()

    def handler(event: Any) -> None:
        if event.type == "message":
            raise ValueError("fatal")

    harness.server.say(harness.thread, harness.ana, "boom")
    task = asyncio.get_running_loop().run_in_executor(
        None, lambda: client.run_polling(handler, after="0", raise_errors=True)
    )
    with pytest.raises(ValueError, match="fatal"):
        await asyncio.wait_for(task, 10)
    assert (
        client.storage.cursors.get_sync(harness.bot.bot_id) is None
    )  # re-delivered after a restart
    client.close()


async def test_sync_client_request_middleware(harness: Any) -> None:
    def trace(spec: Any, call_next: Any) -> Any:
        return call_next(replace(spec, headers={**spec.headers, "X-Trace-Id": "s-1"}))

    client = harness.sync_client(middleware=[trace])
    await asyncio.get_running_loop().run_in_executor(None, client.me)
    assert harness.server.requests[-1].headers["x-trace-id"] == "s-1"
    client.close()


async def test_sync_run_polling_refuses_webhook_mode(harness: Any) -> None:
    hooked = harness.server.create_bot(
        name="Hooked", webhook_url="https://hook.example.com/anarchy"
    )
    client = harness.sync_client(hooked)
    with pytest.raises(WebhookModeError):
        await asyncio.get_running_loop().run_in_executor(
            None, lambda: client.run_polling(lambda e: None)
        )
    client.close()


async def test_sync_run_polling_ignores_other_bots_events_and_a_raising_error_callback(
    harness: Any,
) -> None:
    client = harness.sync_client()
    ok: list[str] = []

    def handler(event: Any) -> None:
        if event.type != "message":
            return
        if event.message.content == "bad":
            raise ValueError("handler bug")
        ok.append(event.message.content)

    def broken_callback(event: Any, exc: Exception) -> None:
        raise RuntimeError("callback bug")  # must be logged and ignored, never stop the loop

    stop, task = await _run_sync(harness, client, handler, after="0", on_error=broken_callback)
    foreign = _message_wire(harness, "not for me")
    foreign["botId"] = "00000000-0000-4000-8000-00000000dead"
    harness.server.push_event(harness.bot, foreign)
    harness.server.say(harness.thread, harness.ana, "bad")
    harness.server.say(harness.thread, harness.ana, "good")
    await harness.until(lambda: ok)
    stop.set()
    await asyncio.wait_for(task, 10)
    assert ok == ["good"]  # the foreign event was ignored, the failures did not stop the loop
    client.close()
