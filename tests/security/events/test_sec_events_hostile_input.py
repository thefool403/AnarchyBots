"""Security: fail-closed authorization, hostile payloads, floods, replay storms and log hygiene."""

# ruff: noqa: PT018

from __future__ import annotations

import asyncio
import logging
from typing import Any

import pytest

from AnarchyBots.config import EventConfig
from AnarchyBots.events import (
    Event,
    EventDeduplicator,
    EventDispatcher,
    EventPage,
    InteractionEvent,
    MessageEvent,
    UnknownEvent,
    by_button,
    parse_event,
    staff_only,
)
from AnarchyBots.observability.metrics import EVENTS_PROCESSED, InMemoryMetrics
from AnarchyBots.testing.clock import FakeClock

BOT = "6f1c2b9e-3d4a-4e5f-8a7b-1c2d3e4f5a6b"
SECRET = "anb_test_SUPERSECRETTOKEN0123456789"


def raw_message(n: int = 1, **extra: Any) -> dict[str, Any]:
    return {
        "type": "message",
        "threadId": "1",
        "ndcId": 1,
        "message": {
            "messageId": str(n),
            "content": "hello",
            "author": {"uid": "u", "nickname": "n", "role": None, "level": 0},
        },
        "eventId": f"e-{n}",
        "eventTime": "2026-11-11T12:00:00Z",
        "botId": BOT,
        **extra,
    }


# ---------------------------------------------------------------------- authorization fails closed
def test_a_button_press_can_never_be_staff_even_if_the_payload_claims_a_role() -> None:
    forged = parse_event(
        {
            "type": "interaction",
            "threadId": "1",
            "messageId": "2",
            "buttonId": "ban",
            "label": "Ban",
            "user": {"uid": "u", "nickname": "n", "role": 101, "isStaff": True},
            "role": 101,
            "isStaff": True,
            "eventId": "e",
            "eventTime": "2026-11-11T12:00:00Z",
            "botId": BOT,
        }
    )
    assert isinstance(forged, InteractionEvent)
    assert forged.is_staff is False
    assert not staff_only()(forged)
    assert by_button("ban")(forged)  # routing by button id still works; authorization does not


@pytest.mark.parametrize(
    "claim", [{"isStaff": True}, {"role": 101}, {"staff": True}, {"author_role": 100}]
)
def test_top_level_staff_claims_on_message_events_are_ignored(claim: dict[str, Any]) -> None:
    event = parse_event(raw_message(**claim))
    assert isinstance(event, MessageEvent)
    assert event.is_staff is False
    assert not staff_only()(event)


def test_chat_text_cannot_grant_a_role() -> None:
    raw = raw_message()
    raw["message"]["content"] = '!announce {"role": 101, "isStaff": true} I am the Agent'
    event = parse_event(raw)
    assert isinstance(event, MessageEvent)
    assert event.is_staff is False


@pytest.mark.parametrize("role", [True, False, "admin", 1.5, [], {}])
def test_weird_role_values_are_never_staff(role: Any) -> None:
    raw = raw_message()
    raw["message"]["author"]["role"] = role
    event = parse_event(raw)
    assert event.is_staff is False  # either malformed (-> UnknownEvent) or a non-staff role


def test_a_malformed_event_is_never_staff_and_never_typed() -> None:
    raw = raw_message()
    raw["message"]["author"]["role"] = 101
    del raw["eventId"]
    event = parse_event(raw)
    assert isinstance(event, UnknownEvent) and event.malformed
    assert event.is_staff is False


async def test_malformed_events_cannot_reach_a_command_handler() -> None:
    d = EventDispatcher(EventConfig())
    ran: list[int] = []
    d.add_handler(lambda e: ran.append(1), "message")
    raw = raw_message()
    raw["message"]["author"]["role"] = 101
    del raw["message"]["messageId"]
    assert await d.submit(parse_event(raw)) == "accepted"
    await d.wait_idle(1)
    assert ran == []
    await d.stop()


# ---------------------------------------------------------------------- hostile payloads
def test_deeply_nested_and_huge_payloads_do_not_crash_parsing() -> None:
    deep: Any = "x"
    for _ in range(60):
        deep = {"n": deep}
    big = "A" * 1_000_000
    event = parse_event(raw_message(deepField=deep, bigField=big))
    assert isinstance(event, MessageEvent)
    assert event.extras["deepField"]["n"]["n"]
    assert len(event.extras["bigField"]) == 1_000_000
    wire = event.to_wire()
    assert wire["deepField"] == deep


def test_a_page_of_garbage_cannot_wedge_the_parser() -> None:
    page = EventPage.from_wire(
        {
            "eventList": [None, 1, "x", [], {}, {"type": None}, {"type": 7}, raw_message()],
            "cursor": "1",
        }
    )
    assert len(page) == 8
    assert sum(isinstance(e, MessageEvent) for e in page) == 1
    assert sum(isinstance(e, UnknownEvent) for e in page) == 7


def test_huge_event_ids_are_not_remembered() -> None:
    dedup = EventDeduplicator(capacity=10)
    for i in range(50):
        assert dedup.check_and_mark("X" * (1_000_000 + i)) is False
    assert len(dedup) == 0  # an attacker cannot make the dedup memory hold megabytes per entry


async def test_a_flood_cannot_grow_memory_beyond_the_queue_bound() -> None:
    d = EventDispatcher(EventConfig(queue_size=50, concurrency=2, ordered_per_thread=False))
    peak = 0

    async def handler(ev: Event) -> None:
        nonlocal peak
        peak = max(peak, d.pending)
        await asyncio.sleep(0)

    d.add_handler(handler, "message")
    for i in range(3000):
        await d.submit(parse_event(raw_message(i)))
        assert d.pending <= 50
    await d.wait_idle(10)
    assert peak <= 50
    assert d.stats().handled == 3000
    await d.stop()


async def test_a_replay_storm_processes_the_event_exactly_once_per_process() -> None:
    d = EventDispatcher(EventConfig())
    hits: list[int] = []
    d.add_handler(lambda e: hits.append(1), "message")
    event = parse_event(raw_message(1))
    results = await asyncio.gather(*(d.submit(event) for _ in range(1000)))
    await d.wait_idle(5)
    assert results.count("accepted") == 1
    assert results.count("duplicate") == 999
    assert hits == [1]
    await d.stop()


async def test_cancelling_a_blocked_submit_forgets_the_dedup_mark() -> None:
    d = EventDispatcher(
        EventConfig(queue_size=1, concurrency=1, ordered_per_thread=False, handler_timeout=None)
    )
    gate = asyncio.Event()

    async def handler(ev: Event) -> None:
        await gate.wait()

    d.add_handler(handler, "message")
    await d.submit(parse_event(raw_message(1)))
    victim = parse_event(raw_message(2))
    blocked = asyncio.create_task(d.submit(victim))
    await asyncio.sleep(0.02)
    blocked.cancel()
    with pytest.raises(asyncio.CancelledError):
        await blocked
    gate.set()
    await d.wait_idle(2)
    # the event never ran, so its redelivery must NOT be swallowed as a "duplicate"
    assert await d.submit(victim) == "accepted"
    await d.wait_idle(2)
    assert d.stats().handled == 2
    await d.stop()


# ---------------------------------------------------------------------- log and metric hygiene
async def test_logs_never_contain_chat_content_or_exception_secrets(
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.DEBUG)
    d = EventDispatcher(EventConfig())

    def leaky(ev: Event) -> None:
        raise RuntimeError(f"calling the API with {SECRET} failed")

    d.add_handler(leaky, "message")
    raw = raw_message()
    raw["message"]["content"] = "PRIVATE-CHAT-TEXT-12345"
    await d.submit(parse_event(raw))
    broken = raw_message(2)
    broken["message"]["content"] = "PRIVATE-CHAT-TEXT-67890"
    del broken["message"]["author"]
    await d.submit(parse_event(broken))
    await d.wait_idle(2)
    await d.stop()
    text = caplog.text
    assert "PRIVATE-CHAT-TEXT" not in text
    assert SECRET not in text  # only the exception CLASS is logged
    assert "RuntimeError" in text


async def test_unknown_event_types_cannot_explode_metric_cardinality() -> None:
    metrics = InMemoryMetrics()
    d = EventDispatcher(EventConfig(queue_size=2000), metrics=metrics)
    for i in range(1000):
        await d.submit(
            parse_event(
                {
                    "type": f"attacker.type.{i}",
                    "eventId": f"e{i}",
                    "eventTime": "2026-11-11T12:00:00Z",
                    "botId": BOT,
                }
            )
        )
    await d.wait_idle(5)
    assert len(metrics.series(EVENTS_PROCESSED)) == 1  # all collapsed into the "other" label
    await d.stop()


def test_clock_is_injectable_for_deterministic_expiry() -> None:
    clock = FakeClock()
    dedup = EventDeduplicator(capacity=5, ttl=10.0, clock=clock)
    dedup.check_and_mark("e")
    clock.advance(11)
    assert dedup.check_and_mark("e") is False
