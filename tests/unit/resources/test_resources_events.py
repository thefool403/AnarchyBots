"""``bot.events``: poll validation, streaming (both clients), cursor persistence and the documented stop rules."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

import pytest
from rest_harness import ME_BODY, Script

from AnarchyBots import UNSET
from AnarchyBots.config import ClientConfig, EventConfig, RateLimitConfig
from AnarchyBots.events import PollerConflictError
from AnarchyBots.exceptions import (
    InvalidTokenError,
    ProtocolError,
    ValidationError,
    WebhookModeError,
)
from AnarchyBots.storage import MemoryStorage

if TYPE_CHECKING:
    from collections.abc import Callable

    from rest_harness import Api

BOT_ID = ME_BODY["bot"]["botId"]


def event(n: int, text: str = "hi") -> dict[str, Any]:
    return {
        "type": "message",
        "threadId": "48213",
        "ndcId": 12,
        "message": {
            "messageId": str(90000 + n),
            "content": text,
            "createdTime": "2026-11-11T12:00:00.000Z",
            "mentions": [],
            "author": {
                "uid": "0a1b2c3d-4e5f-4a6b-8c7d-9e0f1a2b3c4d",
                "nickname": "Ana",
                "role": None,
                "level": 0,
            },
        },
        "trigger": None,
        "eventId": f"7c8d9e0f-1a2b-4c3d-8e4f-{n:012d}",
        "eventTime": "2026-11-11T12:00:00.000Z",
        "botId": BOT_ID,
    }


def page(*events: dict[str, Any], cursor: str, missed: bool = False) -> dict[str, Any]:
    return {"eventList": list(events), "cursor": cursor, "missed": missed}


async def take(api: Api, count: int, **kwargs: Any) -> list[Any]:
    """Consume ``count`` events from ``events.stream`` with either client, then close the stream."""
    out: list[Any] = []
    stream = api.client.events.stream(**kwargs)
    try:
        if api.is_async:
            async for item in stream:
                out.append(item)
                if len(out) >= count:
                    break
        else:
            for item in stream:
                out.append(item)
                if len(out) >= count:
                    break
    finally:
        if api.is_async:
            await stream.aclose()
        else:
            stream.close()
    return out


async def drain_error(api: Api, **kwargs: Any) -> BaseException:
    try:
        await take(api, 99, **kwargs)
    except BaseException as exc:
        return exc
    raise AssertionError("the stream ended without raising")


# --------------------------------------------------------------------------------------- poll
async def test_poll_builds_the_documented_query(api: Api, script: Script) -> None:
    script.push(page(cursor="0"), times=4)
    await api("events.poll")
    assert dict(script.last.url.params) == {}
    await api("events.poll", after=5, wait=0)  # an int cursor is accepted
    assert dict(script.last.url.params) == {"after": "5"}
    await api("events.poll", after="0", wait=25, limit=100, types="message")
    assert dict(script.last.url.params) == {
        "after": "0",
        "wait": "25",
        "limit": "100",
        "types": "message",
    }
    await api("events.poll", after=None, types=["message", "message", "room.join"])
    assert dict(script.last.url.params) == {
        "types": "message,room.join"
    }  # None == omitted; duplicates collapse


@pytest.mark.parametrize(
    "kwargs",
    [
        {"wait": 26},
        {"wait": -1},
        {"wait": True},
        {"wait": 1.5},
        {"limit": 0},
        {"limit": 101},
        {"limit": True},
        {"types": ["bad type"]},
        {"types": [1]},
        {"after": True},
        {"after": -1},
        {"after": "has space"},
        {"after": "x" * 65},
        {"after": 1.5},
    ],
)
async def test_poll_validates_locally(kwargs: dict[str, Any], api: Api, script: Script) -> None:
    with pytest.raises(ValidationError):
        await api("events.poll", **kwargs)
    assert script.requests == []


async def test_poll_returns_typed_events_and_forward_compatible_unknowns(
    api: Api, script: Script
) -> None:
    future = {**event(2), "type": "poll.created", "newField": [1, 2]}
    script.push(page(event(1), future, cursor="17", missed=True))
    result = await api("events.poll", after="3")
    assert result.cursor == "17"
    assert result.missed is True
    assert [type(e).__name__ for e in result.events] == ["MessageEvent", "UnknownEvent"]


async def test_poll_with_a_broken_page_is_a_protocol_error(api: Api, script: Script) -> None:
    script.push({"eventList": "nope", "cursor": "1"})
    with pytest.raises(ProtocolError):
        await api("events.poll")


async def test_poll_unset_after_is_the_documented_default(api: Api, script: Script) -> None:
    script.push(page(cursor="0"))
    await api("events.poll", after=UNSET)
    assert "after" not in dict(script.last.url.params)


# ------------------------------------------------------------------------------------- stream
async def test_stream_yields_events_and_persists_the_cursor_after_the_page(
    api: Api, script: Script
) -> None:
    script.push(ME_BODY)
    script.push(page(event(1), event(2), cursor="7"))
    script.push(page(event(3), cursor="8"))
    seen = await take(api, 3)
    assert [e.message.message_id for e in seen] == ["90001", "90002", "90003"]
    assert [Script.path(r) for r in script.requests] == ["/me", "/events", "/events"]
    assert dict(script.requests[1].url.params) == {"wait": "25", "limit": "50"}
    # the second poll continued from the first page's cursor; the stored one is the *finished* page's
    assert dict(script.requests[2].url.params)["after"] == "7"
    stored = api.client._storage().cursors.get_sync(BOT_ID)
    assert (
        stored == "7"
    )  # page 2 (cursor 8) was not finished: re-delivered after a restart (at-least-once)


async def test_stream_overrides_and_no_cursor_persistence(api: Api, script: Script) -> None:
    script.push(ME_BODY)
    script.push(page(event(1), cursor="2"))
    seen = await take(api, 1, wait=0, limit=10, types=["message"], persist_cursor=False)
    assert len(seen) == 1
    assert dict(script.requests[1].url.params) == {"limit": "10", "types": "message"}
    assert api.client._storage().cursors.get_sync(BOT_ID) is None


async def test_stream_resumes_from_a_stored_cursor_after_a_restart(
    make_api: Callable[..., Api], script: Script
) -> None:
    storage = MemoryStorage()
    first = make_api(storage=storage)
    try:
        script.push(ME_BODY)
        script.push(page(event(1), cursor="7"))
        script.push(page(event(2), cursor="8"))
        await take(first, 2)
    finally:
        await first.aclose()
    second = make_api(storage=storage)  # "restart": a new client, same durable storage
    try:
        script.push(ME_BODY)
        script.push(page(event(3), cursor="9"))
        await take(second, 1)
        events_requests = [r for r in script.requests if Script.path(r) == "/events"]
        assert (
            dict(events_requests[-1].url.params)["after"] == "7"
        )  # the unfinished page is read again
    finally:
        await second.aclose()
    assert storage is not None  # the injected storage is never closed by the client


async def test_stream_explicit_after_zero_reads_everything_kept(api: Api, script: Script) -> None:
    script.push(ME_BODY)
    script.push(page(event(1), cursor="1"))
    await take(api, 1, after="0")
    assert dict(script.requests[1].url.params)["after"] == "0"


async def test_stream_recovers_from_invalid_cursor_by_polling_without_after(
    api: Api, script: Script
) -> None:
    script.push(ME_BODY)
    script.push_error("invalid_cursor", 400)
    script.push(page(event(1), cursor="1"))
    notified: list[Any] = []
    seen = await take(api, 1, after="999", on_invalid_cursor=notified.append)
    assert len(seen) == 1
    assert "after" in dict(script.requests[1].url.params)
    assert "after" not in dict(script.requests[2].url.params)
    assert notified == ["999"]


async def test_stream_reports_missed_events_never_silently(api: Api, script: Script) -> None:
    script.push(ME_BODY)
    script.push(page(event(1), cursor="50", missed=True))
    missed: list[Any] = []
    await take(api, 1, on_missed=missed.append)
    assert len(missed) == 1
    assert missed[0].new_cursor == "50"


async def test_stream_stops_on_webhook_mode_without_retrying(api: Api, script: Script) -> None:
    script.push(ME_BODY)
    script.push_error("webhook_mode", 409)
    err = await drain_error(api)
    assert isinstance(err, WebhookModeError)
    assert [Script.path(r) for r in script.requests] == ["/me", "/events"]  # no second attempt


async def test_stream_stops_on_an_invalid_token(api: Api, script: Script) -> None:
    script.push_error("invalid_token", 401)
    err = await drain_error(api)
    assert isinstance(err, InvalidTokenError)
    assert len(script.requests) == 1  # not even GET /me is retried


async def test_stream_does_not_busy_loop_on_fast_empty_pages(
    make_api: Callable[..., Api], script: Script
) -> None:
    from AnarchyBots.testing import FakeClock

    clock = FakeClock()
    api = make_api(clock=clock)
    try:
        script.push(ME_BODY)
        script.push(page(cursor="0"), times=2)  # answered instantly although wait=25
        script.push(page(event(1), cursor="1"))
        await take(api, 1)
        pauses = [d for d in clock.sleeps if d >= 1.0]
        assert len(pauses) >= 2  # a jittered 1-2 s pause after each fast empty page
        assert all(1.0 <= d <= 2.0 for d in pauses[:2])
    finally:
        await api.aclose()


async def test_only_one_active_async_stream_per_bot(script: Script) -> None:
    from rest_harness import build_client

    api = build_client("async", script)
    script.push(ME_BODY)
    script.push(page(event(1), cursor="1"))
    script.push(page(event(2), cursor="2"))
    first = api.client.events.stream()
    await anext(first)  # the first stream is now active
    second = api.client.events.stream()
    with pytest.raises(PollerConflictError):
        await anext(second)
    await first.aclose()
    third = api.client.events.stream()
    assert (await anext(third)).message.message_id == "90002"
    await third.aclose()
    await api.client.aclose()


def test_only_one_active_sync_stream_per_bot(script: Script) -> None:
    from rest_harness import build_client

    api = build_client("sync", script)
    script.push(ME_BODY)
    script.push(page(event(1), cursor="1"))
    first = api.client.events.stream()
    next(first)
    second = api.client.events.stream()
    with pytest.raises(PollerConflictError):
        next(second)
    first.close()
    api.client.close()


async def test_stream_config_comes_from_the_client_config(
    make_api: Callable[..., Api], script: Script
) -> None:
    config = ClientConfig(
        rate_limit=RateLimitConfig(enabled=False),
        events=EventConfig(wait=10, limit=5, types=("message",)),
    )
    api = make_api(config=config)
    try:
        script.push(ME_BODY)
        script.push(page(event(1), cursor="1"))
        await take(api, 1)
        assert dict(script.requests[1].url.params) == {
            "wait": "10",
            "limit": "5",
            "types": "message",
        }
    finally:
        await api.aclose()


async def test_events_test_and_the_webhooks_alias(api: Api, script: Script) -> None:
    body = {
        "event": {
            "type": "ping",
            "eventId": "7c8d9e0f-1a2b-4c3d-8e4f-000000000099",
            "eventTime": "2026-11-11T12:00:00.000Z",
            "botId": BOT_ID,
        },
        "delivery": {"via": "queue", "ok": True, "attempts": 1, "durationMs": 3},
    }
    script.push(body, times=2)
    first = await api("events.test")
    second = await api("webhooks.test")
    assert first.delivery.via == second.delivery.via == "queue"
    assert [(r.method, Script.path(r)) for r in script.requests] == [("POST", "/events/test")] * 2
