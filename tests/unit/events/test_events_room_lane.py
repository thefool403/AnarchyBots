"""``room.*`` events run on their own per-chat lane (found by the examples review).

A command handler that awaits a live-room join in chat X waits for the ``room.ready`` event of chat X. When
both shared one ordered lane the ``room.ready`` sat *behind* the handler that was waiting for it, so the join
only "worked" after ``ready_timeout``. These tests pin the fix and the ordering guarantees that must survive it.
"""

# ruff: noqa: PT018

from __future__ import annotations

import asyncio
from typing import Any

from AnarchyBots.config import EventConfig
from AnarchyBots.events import Event, EventDispatcher, parse_event

BOT = "6f1c2b9e-3d4a-4e5f-8a7b-1c2d3e4f5a6b"
_USER = {"uid": "0a1b2c3d-4e5f-4a6b-8c7d-9e0f1a2b3c4d", "nickname": "Ana"}


def cfg(**kw: Any) -> EventConfig:
    return EventConfig(**kw)


def room(type_: str, thread_id: str, n: int) -> Event:
    raw: dict[str, Any] = {
        "type": type_,
        "threadId": thread_id,
        "ndcId": 12,
        # ids start at 9_000 so they never collide with the shared `events` factory (dedup is by event id)
        "eventId": f"7c8d9e0f-1a2b-4c3d-8e4f-{9000 + n:012d}",
        "eventTime": "2026-11-11T12:00:00.000Z",
        "botId": BOT,
    }
    if type_ in {"room.join", "room.leave", "room.speaker"}:
        raw["user"] = {**_USER, "nickname": f"u{n}"}
    if type_ in {"room.join", "room.speaker"}:
        raw["speaker"] = type_ == "room.speaker"
    event = parse_event(raw)
    assert type(event).__name__ != "UnknownEvent", (
        type_
    )  # a malformed event would skip its handlers
    return event


async def test_a_blocked_message_handler_does_not_hold_back_room_ready_of_its_chat(
    events: Any,
) -> None:
    d = EventDispatcher(cfg(concurrency=4, ordered_per_thread=True), bot_id=BOT)
    ready_seen = asyncio.Event()
    resumed: list[str] = []

    async def on_message(ev: Event) -> None:  # "!join": waits for the room to become ready
        await asyncio.wait_for(ready_seen.wait(), timeout=5)
        resumed.append("message")

    async def on_ready(ev: Event) -> None:
        ready_seen.set()
        resumed.append("room.ready")

    d.add_handler(on_message, "message")
    d.add_handler(on_ready, "room.ready")
    await d.submit(events.message(thread_id="48213", content="!join"))
    await d.submit(room("room.ready", "48213", 1))
    assert await d.wait_idle(5)
    assert resumed == ["room.ready", "message"]  # the room event overtook the waiting handler
    stats = d.stats()
    assert stats.failed == 0 and stats.timed_out == 0  # no timeout, no failure
    await d.stop()


async def test_room_events_of_one_chat_stay_strictly_ordered_and_serial(events: Any) -> None:
    d = EventDispatcher(cfg(concurrency=8, ordered_per_thread=True, queue_size=100), bot_id=BOT)
    order: list[str] = []
    running = 0
    peak = 0

    async def handler(ev: Event) -> None:
        nonlocal running, peak
        running += 1
        peak = max(peak, running)
        order.append(ev.event_id)
        await asyncio.sleep(0.005)
        running -= 1

    d.add_handler(handler, "room.join", "room.leave", "room.speaker", "room.ready", "room.end")
    types = ["room.join", "room.speaker", "room.ready", "room.leave", "room.end", "room.join"]
    sent = [room(t, "A", i) for i, t in enumerate(types, start=1)]
    for ev in sent:
        await d.submit(ev)
    assert await d.wait_idle(5)
    assert order == [ev.event_id for ev in sent]
    assert peak == 1
    await d.stop()


async def test_message_events_stay_ordered_and_serial_even_with_room_events_interleaved(
    events: Any,
) -> None:
    d = EventDispatcher(cfg(concurrency=8, ordered_per_thread=True, queue_size=100), bot_id=BOT)
    seen: list[int] = []
    running = 0
    peak = 0

    async def on_message(ev: Event) -> None:
        nonlocal running, peak
        running += 1
        peak = max(peak, running)
        seen.append(int(ev.message.content))  # type: ignore[attr-defined]
        await asyncio.sleep(0.005)
        running -= 1

    async def on_room(ev: Event) -> None:
        await asyncio.sleep(0.001)

    d.add_handler(on_message, "message")
    d.add_handler(on_room, "room.join")
    for i in range(6):
        await d.submit(events.message(thread_id="A", content=str(i)))
        await d.submit(room("room.join", "A", 100 + i))
    assert await d.wait_idle(5)
    assert seen == [0, 1, 2, 3, 4, 5]
    assert peak == 1
    await d.stop()


async def test_room_lanes_of_different_chats_are_independent(events: Any) -> None:
    d = EventDispatcher(cfg(concurrency=8, ordered_per_thread=True), bot_id=BOT)
    both = asyncio.Event()
    active: set[str] = set()

    async def handler(ev: Event) -> None:
        active.add(str(ev.thread_id))
        if len(active) == 2:
            both.set()
        await asyncio.wait_for(both.wait(), timeout=5)

    d.add_handler(handler, "room.ready")
    await d.submit(room("room.ready", "A", 1))
    await d.submit(room("room.ready", "B", 2))
    assert await d.wait_idle(5)
    assert both.is_set()
    await d.stop()


async def test_lane_keys_separate_room_events_without_colliding_with_chat_ids(events: Any) -> None:
    d = EventDispatcher(cfg(ordered_per_thread=True), bot_id=BOT)
    assert d._lane_key(events.message(thread_id="A")) == "A"
    assert d._lane_key(room("room.ready", "A", 1)) == ("A", "room")
    assert d._lane_key(events.message(thread_id="room")) == "room"  # a chat literally named "room"
    assert d._lane_key(room("room.ready", "room", 2)) == ("room", "room")
    assert d._lane_key(events.ping()) == ""  # no chat: the shared lane
    unordered = EventDispatcher(cfg(ordered_per_thread=False), bot_id=BOT)
    unordered._seq = 1  # every submitted event gets the next sequence number as its own lane
    assert unordered._lane_key(room("room.ready", "A", 3)) == 1
    unordered._seq = 2
    assert unordered._lane_key(room("room.ready", "A", 4)) == 2
    await d.stop()
    await unordered.stop()


async def test_stopping_with_blocked_message_and_room_handlers_leaves_no_tasks(
    events: Any,
) -> None:
    baseline = set(asyncio.all_tasks())
    d = EventDispatcher(
        cfg(concurrency=4, ordered_per_thread=True, handler_timeout=None), bot_id=BOT
    )
    started = asyncio.Event()
    started_room = asyncio.Event()

    async def blocked_message(ev: Event) -> None:
        started.set()
        await asyncio.Event().wait()  # never finishes on its own

    async def blocked_room(ev: Event) -> None:
        started_room.set()
        await asyncio.Event().wait()

    d.add_handler(blocked_message, "message")
    d.add_handler(blocked_room, "room.ready")
    await d.submit(events.message(thread_id="A", content="x"))
    await d.submit(room("room.ready", "A", 1))
    await asyncio.wait_for(started.wait(), 5)
    await asyncio.wait_for(started_room.wait(), 5)  # both lanes run concurrently
    await d.stop(timeout=0.2)
    leftovers = {t for t in asyncio.all_tasks() - baseline if t is not asyncio.current_task()}
    assert not leftovers
