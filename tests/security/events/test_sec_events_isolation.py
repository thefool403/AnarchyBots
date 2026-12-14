"""Security: bot isolation (no event, cursor, dedup or purge crossover between bots)."""

from __future__ import annotations

import asyncio
import random
from typing import Any

from AnarchyBots.config import EventConfig
from AnarchyBots.events import (
    Event,
    EventDispatcher,
    EventPage,
    EventPoller,
    PollerRegistry,
    StoreDeduplicator,
    parse_event,
)
from AnarchyBots.storage import MemoryStorage
from AnarchyBots.testing.clock import FakeClock

N_BOTS = 100


def bot_id(i: int) -> str:
    return f"00000000-0000-4000-8000-{i:012d}"


def message(bot: str, n: int, *, thread: str = "1", content: str = "hi") -> Event:
    return parse_event(
        {
            "type": "message",
            "threadId": thread,
            "ndcId": 1,
            "message": {
                "messageId": str(n),
                "content": content,
                "author": {"uid": "u", "nickname": "n", "role": None, "level": 0},
            },
            "eventId": f"e-{bot}-{n}",
            "eventTime": "2026-11-11T12:00:00Z",
            "botId": bot,
        }
    )


def deleted(bot: str, n: int) -> Event:
    return parse_event(
        {
            "type": "message.deleted",
            "threadId": "1",
            "ndcId": 1,
            "messageId": str(n),
            "eventId": f"d-{bot}-{n}",
            "eventTime": "2026-11-11T12:00:00Z",
            "botId": bot,
        }
    )


async def test_a_hundred_dispatchers_never_process_each_others_events() -> None:
    dispatchers: list[EventDispatcher] = []
    handled: dict[str, list[str]] = {}
    purged: dict[str, list[tuple[str, str, str]]] = {}
    for i in range(N_BOTS):
        b = bot_id(i)
        d = EventDispatcher(EventConfig(), bot_id=b)
        handled[b] = []
        purged[b] = []
        d.add_handler(lambda e, b=b: handled[b].append(e.event_id), "message")
        d.add_purger(lambda bot, thread, msg, b=b: purged[b].append((bot, thread, msg)))
        dispatchers.append(d)

    # Broadcast EVERY bot's events to EVERY dispatcher (a routing bug or hostile route would).
    all_events = [message(bot_id(i), 1) for i in range(N_BOTS)]
    all_deletes = [deleted(bot_id(i), 77) for i in range(N_BOTS)]
    results = await asyncio.gather(
        *(d.submit(ev) for d in dispatchers for ev in (*all_events, *all_deletes))
    )
    for d in dispatchers:
        await d.wait_idle(5)
    assert results.count("accepted") == N_BOTS * 2  # each dispatcher accepted only its own two
    assert results.count("foreign") == N_BOTS * (2 * N_BOTS - 2)
    for i in range(N_BOTS):
        b = bot_id(i)
        assert handled[b] == [f"e-{b}-1"]
        assert purged[b] == [(b, "1", "77")]  # a purge for another bot's message never ran here
        assert dispatchers[i].stats().foreign == 2 * N_BOTS - 2
    for d in dispatchers:
        await d.stop()


async def test_a_foreign_message_deleted_never_reaches_a_purger() -> None:
    mine, theirs = bot_id(1), bot_id(2)
    d = EventDispatcher(EventConfig(), bot_id=mine)
    calls: list[tuple[str, str, str]] = []
    d.add_purger(lambda *a: calls.append(a))
    assert await d.submit(deleted(theirs, 5)) == "foreign"
    await d.wait_idle(1)
    assert calls == []
    await d.stop()


async def test_event_ids_collide_across_bots_without_cross_suppression() -> None:
    """Two bots may legitimately see the same eventId string; neither may hide the other's event."""
    storage = MemoryStorage()
    a, b = bot_id(1), bot_id(2)
    da = EventDispatcher(EventConfig(), bot_id=a, deduplicator=StoreDeduplicator(storage.dedup, a))
    db = EventDispatcher(EventConfig(), bot_id=b, deduplicator=StoreDeduplicator(storage.dedup, b))
    seen: list[str] = []
    da.add_handler(lambda e: seen.append("a"), "message")
    db.add_handler(lambda e: seen.append("b"), "message")

    def same_id(bot: str) -> Event:
        ev = message(bot, 1)
        return parse_event({**ev.to_wire(), "eventId": "shared-event-id"})

    assert await da.submit(same_id(a)) == "accepted"
    assert await db.submit(same_id(b)) == "accepted"  # not a duplicate of bot A's event
    await da.wait_idle(1)
    await db.wait_idle(1)
    assert sorted(seen) == ["a", "b"]
    await da.stop()
    await db.stop()


class _Source:
    def __init__(self, pages: list[EventPage]) -> None:
        self.pages = pages
        self.afters: list[str | None] = []
        self.exhausted = asyncio.Event()

    async def fetch(self, after: str | None, wait: int, limit: int, types: Any) -> EventPage:
        self.afters.append(after)
        if not self.pages:
            self.exhausted.set()
            await asyncio.Event().wait()
        return self.pages.pop(0)


async def test_pollers_for_a_hundred_bots_keep_separate_cursors_and_registry_slots() -> None:
    storage = MemoryStorage()
    registry = PollerRegistry()
    for i in range(N_BOTS):  # pre-seed a cursor per bot: nobody may read someone else's
        await storage.cursors.set(bot_id(i), f"seed-{i}")
    sources: list[_Source] = []
    pollers: list[EventPoller] = []
    dispatchers: list[EventDispatcher] = []
    for i in range(N_BOTS):
        b = bot_id(i)
        src = _Source([EventPage([message(b, 1)], f"after-{i}")])
        disp = EventDispatcher(EventConfig(), bot_id=b)
        disp.add_handler(lambda e: None, "message")
        poller = EventPoller(
            src,
            EventConfig(),
            bot_id=b,
            sink=disp,
            cursor_store=storage.cursors,
            clock=FakeClock(),
            rng=random.Random(i),
            registry=registry,
        )
        sources.append(src)
        dispatchers.append(disp)
        pollers.append(poller)
        poller.start()
    await asyncio.gather(*(asyncio.wait_for(s.exhausted.wait(), 10) for s in sources))
    await asyncio.gather(*(p.stop() for p in pollers))
    await asyncio.gather(*(d.stop() for d in dispatchers))
    for i in range(N_BOTS):
        assert sources[i].afters[0] == f"seed-{i}"  # started from its OWN stored cursor
        assert await storage.cursors.get(bot_id(i)) == f"after-{i}"
        assert not registry.is_active(bot_id(i))  # clean shutdown: nothing leaked
