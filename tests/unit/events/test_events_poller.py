"""EventPoller / iter_events_sync: cursor handling, pauses, back-off, acknowledgement strategies."""

# ruff: noqa: ASYNC109

from __future__ import annotations

import asyncio
import json
import random
from typing import TYPE_CHECKING, Any

import pytest

from AnarchyBots.config import EventConfig
from AnarchyBots.events import (
    Event,
    EventDispatcher,
    EventPage,
    EventPoller,
    MissedEvents,
    PollerConflictError,
    PollerError,
    PollerLeaseLostError,
    PollerRegistry,
    QueueSink,
    iter_events_sync,
)
from AnarchyBots.exceptions import (
    AuthenticationError,
    ClosedClientError,
    ConfigurationError,
    InvalidCursorError,
    InvalidRequestError,
    InvalidTokenError,
    NetworkError,
    RateLimitedError,
    RequestTimeoutError,
    ServiceUnavailableError,
    WebhookModeError,
)
from AnarchyBots.observability.metrics import EVENTS_MISSED, InMemoryMetrics
from AnarchyBots.storage import MemoryStorage
from AnarchyBots.testing.clock import FakeClock

if TYPE_CHECKING:
    from collections.abc import Callable, Sequence

BOT = "6f1c2b9e-3d4a-4e5f-8a7b-1c2d3e4f5a6b"
OTHER_BOT = "11111111-2222-4333-8444-555555555555"


def page(events: Sequence[Event], cursor: str, *, missed: bool = False) -> EventPage:
    return EventPage(events=list(events), cursor=cursor, missed=missed)


class ScriptedSource:
    """A PageSource that replays a script, then blocks (like a long poll with nothing to say)."""

    def __init__(
        self,
        script: Sequence[EventPage | BaseException | Callable[[], EventPage]],
        clock: FakeClock | None = None,
    ) -> None:
        self.script = list(script)
        self.calls: list[tuple[str | None, int, int, tuple[str, ...]]] = []
        self.clock = clock
        self.exhausted = asyncio.Event()

    async def fetch(
        self, after: str | None, wait: int, limit: int, types: Sequence[str]
    ) -> EventPage:
        self.calls.append((after, wait, limit, tuple(types)))
        if not self.script:
            self.exhausted.set()
            await asyncio.Event().wait()  # block until the poller cancels us
        item = self.script.pop(0)
        if isinstance(item, BaseException):
            raise item
        if callable(item):
            return item()
        return item


def make_poller(
    source: Any,
    sink: Any,
    *,
    clock: FakeClock | None = None,
    config: EventConfig | None = None,
    store: Any = None,
    **kw: Any,
) -> EventPoller:
    return EventPoller(
        source,
        config or EventConfig(),
        bot_id=BOT,
        sink=sink,
        cursor_store=store,
        clock=clock or FakeClock(),
        rng=random.Random(7),
        **kw,
    )


async def until(predicate: Callable[[], bool], timeout: float = 30.0) -> None:
    deadline = asyncio.get_running_loop().time() + timeout
    while not predicate():
        if asyncio.get_running_loop().time() > deadline:
            raise AssertionError("condition not reached in time")
        await asyncio.sleep(0.001)


# ---------------------------------------------------------------------- happy path
async def test_polls_from_newest_then_continues_from_the_returned_cursor(events: Any) -> None:
    storage = MemoryStorage()
    clock = FakeClock()
    e1, e2 = events.message(), events.message()
    source = ScriptedSource([page([], "0"), page([e1, e2], "2"), page([], "2")])
    got: list[str] = []
    dispatcher = EventDispatcher(EventConfig(), bot_id=BOT)
    dispatcher.add_handler(lambda e: got.append(e.event_id), "message")
    poller = make_poller(source, dispatcher, clock=clock, store=storage.cursors)
    poller.start()
    await asyncio.wait_for(source.exhausted.wait(), 2)
    await poller.stop()
    await dispatcher.stop()

    assert [c[0] for c in source.calls[:4]] == [None, "0", "2", "2"][: len(source.calls)]
    assert source.calls[0][1:] == (25, 50, ())  # wait, limit, types from EventConfig
    assert got == [e1.event_id, e2.event_id]
    assert await storage.cursors.get(BOT) == "2"
    assert poller.stats().events == 2
    assert poller.stats().committed_cursor == "2"


async def test_event_types_filter_is_sent_upstream(events: Any) -> None:
    source = ScriptedSource([page([], "0")])
    dispatcher = EventDispatcher(EventConfig())
    poller = make_poller(
        source, dispatcher, config=EventConfig(types=("message", "interaction"), wait=10, limit=5)
    )
    poller.start()
    await asyncio.wait_for(source.exhausted.wait(), 2)
    await poller.stop()
    assert source.calls[0] == (None, 10, 5, ("message", "interaction"))


async def test_restart_continues_from_the_stored_cursor(events: Any) -> None:
    storage = MemoryStorage()
    await storage.cursors.set(BOT, "41")
    source = ScriptedSource([page([events.message()], "42")])
    dispatcher = EventDispatcher(EventConfig())
    poller = make_poller(source, dispatcher, store=storage.cursors)
    poller.start()
    await until(lambda: len(source.calls) >= 2)
    await poller.stop()
    assert source.calls[0][0] == "41"  # nothing lost, nothing repeated
    assert source.calls[1][0] == "42"
    assert await storage.cursors.get(BOT) == "42"


async def test_cursor_is_namespaced_by_bot(events: Any) -> None:
    storage = MemoryStorage()
    await storage.cursors.set(OTHER_BOT, "99")
    source = ScriptedSource([])
    poller = make_poller(source, EventDispatcher(EventConfig()), store=storage.cursors)
    poller.start()
    await asyncio.wait_for(source.exhausted.wait(), 2)
    await poller.stop()
    assert source.calls[0][0] is None  # the other bot's cursor was not used


async def test_initial_after_overrides_the_store(events: Any) -> None:
    storage = MemoryStorage()
    await storage.cursors.set(BOT, "41")
    source = ScriptedSource([])
    poller = make_poller(
        source, EventDispatcher(EventConfig()), store=storage.cursors, initial_after="0"
    )
    poller.start()
    await asyncio.wait_for(source.exhausted.wait(), 2)
    await poller.stop()
    assert source.calls[0][0] == "0"  # everything kept


async def test_unreadable_cursor_store_refuses_to_guess(events: Any) -> None:
    class BrokenStore:
        async def get(self, bot_id: str) -> str | None:
            raise OSError("disk")

    poller = make_poller(ScriptedSource([]), EventDispatcher(EventConfig()), store=BrokenStore())
    with pytest.raises(ConfigurationError, match="refusing to guess"):
        await poller.run()


# ---------------------------------------------------------------------- idle pauses
async def test_fast_empty_pages_are_followed_by_a_jittered_pause(events: Any) -> None:
    clock = FakeClock()
    source = ScriptedSource([page([], "0")] * 5)
    poller = make_poller(source, EventDispatcher(EventConfig()), clock=clock)
    poller.start()
    await asyncio.wait_for(source.exhausted.wait(), 2)
    await poller.stop()
    assert len(clock.sleeps) >= 5  # one pause per fast empty answer: never a tight loop
    assert all(1.0 <= s <= 2.0 for s in clock.sleeps[:5])
    assert len(set(clock.sleeps[:5])) > 1  # jittered


async def test_wait_zero_polling_also_pauses(events: Any) -> None:
    clock = FakeClock()
    source = ScriptedSource([page([], "0")] * 3)
    poller = make_poller(source, EventDispatcher(EventConfig(wait=0)), clock=clock)
    poller.start()
    await asyncio.wait_for(source.exhausted.wait(), 2)
    await poller.stop()
    assert len([s for s in clock.sleeps if 1.0 <= s <= 2.0]) >= 3


async def test_a_page_with_events_is_followed_immediately(events: Any) -> None:
    clock = FakeClock()
    source = ScriptedSource([page([events.message()], "1"), page([events.message()], "2")])
    dispatcher = EventDispatcher(EventConfig())
    poller = make_poller(source, dispatcher, clock=clock)
    poller.start()
    await asyncio.wait_for(source.exhausted.wait(), 2)
    await poller.stop()
    await dispatcher.stop()
    assert clock.sleeps == []


async def test_a_real_long_poll_that_comes_back_empty_needs_no_extra_pause(events: Any) -> None:
    clock = FakeClock()

    def slow_empty() -> EventPage:
        clock.advance(25.0)  # the server really waited
        return page([], "5")

    source = ScriptedSource([slow_empty, slow_empty])
    poller = make_poller(source, EventDispatcher(EventConfig()), clock=clock)
    poller.start()
    await asyncio.wait_for(source.exhausted.wait(), 2)
    await poller.stop()
    assert clock.sleeps == []


# ---------------------------------------------------------------------- invalid cursor / missed
async def test_invalid_cursor_restarts_from_newest_and_tells_the_application(events: Any) -> None:
    storage = MemoryStorage()
    await storage.cursors.set(BOT, "999")
    resets: list[str | None] = []
    errors: list[PollerError] = []
    source = ScriptedSource(
        [InvalidCursorError("ahead of the queue"), page([events.message()], "3")]
    )
    dispatcher = EventDispatcher(EventConfig())
    poller = make_poller(
        source,
        dispatcher,
        store=storage.cursors,
        on_invalid_cursor=resets.append,
        on_error=errors.append,
    )
    poller.start()
    await until(lambda: len(source.calls) >= 3)
    await poller.stop()
    assert [c[0] for c in source.calls[:3]] == ["999", None, "3"]
    assert resets == ["999"]
    assert [e.kind for e in errors] == ["reset_cursor"]
    assert poller.stats().cursor_resets == 1
    assert await storage.cursors.get(BOT) == "3"  # the stale cursor is gone, the new one stored


async def test_missed_pages_are_reported_never_silent(events: Any) -> None:
    metrics = InMemoryMetrics()
    missed: list[MissedEvents] = []
    e = events.message()
    source = ScriptedSource([page([e], "12", missed=True)])
    dispatcher = EventDispatcher(EventConfig())
    handled: list[str] = []
    dispatcher.add_handler(lambda ev: handled.append(ev.event_id), "message")
    poller = make_poller(
        source, dispatcher, metrics=metrics, on_missed=missed.append, initial_after="5"
    )
    poller.start()
    await asyncio.wait_for(source.exhausted.wait(), 2)
    await poller.stop()
    await dispatcher.stop()
    assert missed == [MissedEvents("5", "12", 1)]
    assert poller.stats().missed_pages == 1
    assert metrics.counter(EVENTS_MISSED) == 1
    assert handled == [e.event_id]  # the events that did arrive are still processed


async def test_callback_errors_never_break_the_poller(events: Any) -> None:
    def bad(_: Any) -> None:
        raise RuntimeError("callback bug")

    source = ScriptedSource([page([], "1", missed=True), page([events.message()], "2")])
    dispatcher = EventDispatcher(EventConfig())
    poller = make_poller(source, dispatcher, on_missed=bad, on_error=bad)
    poller.start()
    await until(lambda: len(source.calls) >= 3)
    await poller.stop()
    assert poller.stats().events == 1


# ---------------------------------------------------------------------- errors
@pytest.mark.parametrize(
    "exc",
    [
        InvalidTokenError("bad token"),
        WebhookModeError("webhook active"),
        InvalidRequestError("malformed"),
    ],
)
async def test_unrecoverable_errors_stop_the_worker_without_retrying(exc: Exception) -> None:
    clock = FakeClock()
    seen: list[PollerError] = []
    source = ScriptedSource([exc, page([], "1")])
    poller = make_poller(source, EventDispatcher(EventConfig()), clock=clock, on_error=seen.append)
    with pytest.raises(type(exc)):
        await poller.run()
    assert len(source.calls) == 1  # "do not keep retrying polling requests"
    assert clock.sleeps == []
    assert poller.error is exc
    assert [e.kind for e in seen] == ["terminal"]
    assert not poller.running


async def test_started_worker_surfaces_the_terminal_error_via_wait() -> None:
    poller = make_poller(ScriptedSource([WebhookModeError("x")]), EventDispatcher(EventConfig()))
    poller.start()
    with pytest.raises(WebhookModeError):
        await poller.wait()
    await poller.stop()  # stop() after a failure is harmless


async def test_transient_errors_back_off_and_the_cursor_does_not_move(events: Any) -> None:
    clock = FakeClock()
    errors: list[PollerError] = []
    source = ScriptedSource(
        [
            NetworkError("reset"),
            RequestTimeoutError("slow"),
            ServiceUnavailableError("deploy"),
            page([events.message()], "9"),
        ]
    )
    dispatcher = EventDispatcher(EventConfig())
    poller = make_poller(
        source,
        dispatcher,
        clock=clock,
        config=EventConfig(error_backoff_initial=1.0, error_backoff_max=30.0),
        on_error=errors.append,
        initial_after="4",
    )
    poller.start()
    await until(lambda: len(source.calls) >= 5)
    await poller.stop()
    assert [c[0] for c in source.calls[:4]] == ["4", "4", "4", "4"]  # same cursor on every retry
    assert [e.kind for e in errors] == ["retry", "retry", "retry"]
    delays = [e.delay for e in errors]
    assert 0.5 <= delays[0] <= 1.0
    assert 1.0 <= delays[1] <= 2.0
    assert 2.0 <= delays[2] <= 4.0  # exponential
    assert poller.stats().errors == 3


async def test_backoff_is_capped_and_resets_after_success(events: Any) -> None:
    clock = FakeClock()
    errors: list[PollerError] = []
    script: list[Any] = [NetworkError("x")] * 8 + [page([], "1")] + [NetworkError("y")]
    source = ScriptedSource(script)
    poller = make_poller(
        source,
        EventDispatcher(EventConfig()),
        clock=clock,
        config=EventConfig(error_backoff_initial=1.0, error_backoff_max=4.0),
        on_error=errors.append,
    )
    poller.start()
    await asyncio.wait_for(source.exhausted.wait(), 2)
    await poller.stop()
    delays = [e.delay for e in errors]
    assert max(delays) <= 4.0
    assert delays[-1] <= 1.0  # after a success the next failure starts from the initial delay again


async def test_rate_limit_retry_after_is_honoured(events: Any) -> None:
    clock = FakeClock()
    source = ScriptedSource([RateLimitedError("slow down", retry_after=17), page([], "1")])
    poller = make_poller(source, EventDispatcher(EventConfig()), clock=clock)
    poller.start()
    await asyncio.wait_for(source.exhausted.wait(), 2)
    await poller.stop()
    assert clock.sleeps[0] >= 17


async def test_unexpected_programming_errors_are_terminal(events: Any) -> None:
    source = ScriptedSource([TypeError("bug in the page source")])
    poller = make_poller(source, EventDispatcher(EventConfig()))
    with pytest.raises(TypeError):
        await poller.run()


# ---------------------------------------------------------------------- acknowledgement strategies
async def test_after_handle_persists_the_cursor_only_after_handlers_finish(events: Any) -> None:
    storage = MemoryStorage()
    gate = asyncio.Event()
    source = ScriptedSource([page([events.message()], "5")])
    dispatcher = EventDispatcher(EventConfig(handler_timeout=None))

    async def slow(ev: Event) -> None:
        await gate.wait()

    dispatcher.add_handler(slow, "message")
    poller = make_poller(source, dispatcher, store=storage.cursors)
    poller.start()
    await asyncio.wait_for(source.exhausted.wait(), 2)
    await asyncio.sleep(0.03)
    assert await storage.cursors.get(BOT) is None  # received and queued, NOT acknowledged
    gate.set()
    await until(lambda: poller.stats().committed_cursor == "5")
    assert await storage.cursors.get(BOT) == "5"
    await poller.stop()


async def test_a_later_page_never_overtakes_an_unfinished_earlier_one(events: Any) -> None:
    storage = MemoryStorage()
    gate = asyncio.Event()
    slow_event, fast_event = events.message(thread_id="slow"), events.message(thread_id="fast")
    source = ScriptedSource([page([slow_event], "1"), page([fast_event], "2")])
    dispatcher = EventDispatcher(EventConfig(handler_timeout=None, concurrency=4))

    async def handler(ev: Event) -> None:
        if ev.thread_id == "slow":
            await gate.wait()

    dispatcher.add_handler(handler, "message")
    poller = make_poller(source, dispatcher, store=storage.cursors)
    poller.start()
    await asyncio.wait_for(source.exhausted.wait(), 2)
    await until(lambda: dispatcher.stats().handled == 1)  # page 2's event is done...
    await asyncio.sleep(0.03)
    assert await storage.cursors.get(BOT) is None  # ...but page 1 is not, so no cursor yet
    gate.set()
    await until(lambda: poller.stats().committed_cursor == "2")
    await poller.stop()


async def test_on_enqueue_with_the_in_memory_dispatcher_is_refused() -> None:
    with pytest.raises(ConfigurationError, match="durable"):
        make_poller(
            ScriptedSource([]),
            EventDispatcher(EventConfig()),
            config=EventConfig(ack="on_enqueue"),
        )


async def test_on_enqueue_with_a_durable_queue_sink(events: Any) -> None:
    storage = MemoryStorage()
    e1, e2 = events.message(), events.message()
    source = ScriptedSource([page([e1, e2], "2")])
    sink = QueueSink(storage.queue, BOT)
    poller = make_poller(source, sink, store=storage.cursors, config=EventConfig(ack="on_enqueue"))
    poller.start()
    await asyncio.wait_for(source.exhausted.wait(), 2)
    await until(lambda: poller.stats().committed_cursor == "2")
    await poller.stop()
    assert await storage.cursors.get(BOT) == "2"
    assert await storage.queue.size(BOT) == 2
    items = await storage.queue.get(BOT, limit=10)
    assert [json.loads(i.payload)["eventId"] for i in items] == [e1.event_id, e2.event_id]


async def test_queue_sink_failure_retries_the_remaining_events_without_skipping(
    events: Any,
) -> None:
    storage = MemoryStorage()
    ev = [events.message() for _ in range(3)]

    class FlakyQueue:
        def __init__(self) -> None:
            self.failures_left = 2
            self.puts: list[str] = []

        async def put(self, bot_id: str, payload: bytes | str) -> str:
            if self.failures_left and len(self.puts) == 1:
                self.failures_left -= 1
                raise OSError("queue down")
            self.puts.append(json.loads(payload)["eventId"])
            return "r"

    queue = FlakyQueue()
    source = ScriptedSource([page(ev, "3")])
    errors: list[PollerError] = []
    poller = make_poller(
        source,
        QueueSink(queue, BOT),  # type: ignore[arg-type]
        store=storage.cursors,
        config=EventConfig(ack="on_enqueue"),
        on_error=errors.append,
    )
    poller.start()
    await until(lambda: poller.stats().committed_cursor == "3")
    await poller.stop()
    assert queue.puts == [e.event_id for e in ev]  # in order, none lost, none duplicated
    assert [e.kind for e in errors] == ["submit", "submit"]
    assert len(source.calls) <= 2  # the page was not re-fetched, only its remaining events retried


async def test_cursor_write_failures_are_reported_and_retried(events: Any) -> None:
    class FlakyStore:
        def __init__(self) -> None:
            self.values: dict[str, str] = {}
            self.fail = 2

        async def get(self, bot_id: str) -> str | None:
            return self.values.get(bot_id)

        async def set(self, bot_id: str, cursor: str) -> None:
            if self.fail:
                self.fail -= 1
                raise OSError("disk full")
            self.values[bot_id] = cursor

        async def delete(self, bot_id: str) -> None:
            self.values.pop(bot_id, None)

    store = FlakyStore()
    errors: list[PollerError] = []
    source = ScriptedSource([page([events.message()], "7")])
    dispatcher = EventDispatcher(EventConfig())
    poller = make_poller(source, dispatcher, store=store, on_error=errors.append)
    poller.start()
    await until(lambda: store.values.get(BOT) == "7")
    await poller.stop()
    assert [e.kind for e in errors] == ["commit", "commit"]
    assert poller.stats().commit_failures == 2


async def test_final_flush_on_stop_covers_everything_that_finished(events: Any) -> None:
    storage = MemoryStorage()
    source = ScriptedSource([page([events.message()], "3")])
    dispatcher = EventDispatcher(EventConfig())
    dispatcher.add_handler(lambda e: None, "message")
    poller = make_poller(source, dispatcher, store=storage.cursors)
    poller.start()
    await asyncio.wait_for(source.exhausted.wait(), 2)
    await poller.stop()  # drains the dispatcher, then flushes
    assert await storage.cursors.get(BOT) == "3"


async def test_stop_without_drain_does_not_acknowledge_unfinished_work(events: Any) -> None:
    storage = MemoryStorage()
    source = ScriptedSource([page([events.message()], "3")])
    dispatcher = EventDispatcher(EventConfig(handler_timeout=None))
    started = asyncio.Event()

    async def hang(ev: Event) -> None:
        started.set()
        await asyncio.sleep(60)

    dispatcher.add_handler(hang, "message")
    poller = make_poller(source, dispatcher, store=storage.cursors)
    poller.start()
    await asyncio.wait_for(started.wait(), 2)
    await poller.stop(drain=False)
    await dispatcher.stop(drain=False)
    assert await storage.cursors.get(BOT) is None  # it will be re-delivered after a restart


# ---------------------------------------------------------------------- guards and lifecycle
async def test_two_pollers_for_one_bot_are_refused(events: Any) -> None:
    registry = PollerRegistry()
    first = make_poller(ScriptedSource([]), EventDispatcher(EventConfig()), registry=registry)
    second = make_poller(ScriptedSource([]), EventDispatcher(EventConfig()), registry=registry)
    first.start()
    await until(lambda: registry.is_active(BOT))
    with pytest.raises(PollerConflictError):
        await second.run()
    await first.stop()
    assert not registry.is_active(BOT)
    third = make_poller(ScriptedSource([]), EventDispatcher(EventConfig()), registry=registry)
    third.start()
    await until(lambda: registry.is_active(BOT))
    await third.stop()


async def test_registry_is_per_bot_and_can_come_from_the_page_source() -> None:
    registry = PollerRegistry()
    source = ScriptedSource([])
    source.poller_registry = registry  # type: ignore[attr-defined]
    p1 = EventPoller(
        source, EventConfig(), bot_id=BOT, sink=EventDispatcher(EventConfig()), clock=FakeClock()
    )
    p2 = EventPoller(
        ScriptedSource([]),
        EventConfig(),
        bot_id=OTHER_BOT,
        sink=EventDispatcher(EventConfig()),
        clock=FakeClock(),
        registry=registry,
    )
    p1.start()
    p2.start()
    await until(lambda: registry.is_active(BOT) and registry.is_active(OTHER_BOT))
    p3 = EventPoller(
        source, EventConfig(), bot_id=BOT, sink=EventDispatcher(EventConfig()), clock=FakeClock()
    )
    with pytest.raises(PollerConflictError):
        await p3.run()
    await p1.stop()
    await p2.stop()


def test_registry_acquire_release_semantics() -> None:
    r = PollerRegistry()
    a, b = object(), object()
    r.acquire("x", a)
    r.acquire("x", a)  # re-entrant for the same owner
    with pytest.raises(PollerConflictError):
        r.acquire("x", b)
    r.release("x", b)  # not the owner: ignored
    assert r.is_active("x")
    r.release("x", a)
    assert not r.is_active("x")


async def test_cross_process_lease_is_taken_and_released(events: Any) -> None:
    storage = MemoryStorage()
    source = ScriptedSource([])
    poller = make_poller(source, EventDispatcher(EventConfig()), lease_store=storage.state)
    poller.start()
    await asyncio.wait_for(source.exhausted.wait(), 2)
    assert await storage.state.lease_owner(BOT, "events-poller") is not None
    rival = make_poller(
        ScriptedSource([]),
        EventDispatcher(EventConfig()),
        lease_store=storage.state,
        registry=PollerRegistry(),
    )
    with pytest.raises(PollerConflictError):
        await rival.run()
    await poller.stop()
    assert await storage.state.lease_owner(BOT, "events-poller") is None


async def test_losing_the_lease_stops_the_poller(events: Any) -> None:
    class DyingLease:
        def __init__(self) -> None:
            self.released = False

        async def acquire_lease(self, bot_id: str, name: str, *, owner: str, ttl: float) -> bool:
            return True

        async def renew_lease(self, bot_id: str, name: str, *, owner: str, ttl: float) -> bool:
            return False

        async def release_lease(self, bot_id: str, name: str, *, owner: str) -> bool:
            self.released = True
            return True

    lease = DyingLease()
    poller = make_poller(ScriptedSource([]), EventDispatcher(EventConfig()), lease_store=lease)
    with pytest.raises(PollerLeaseLostError):
        await poller.run()
    assert lease.released


async def test_transient_lease_renewal_errors_do_not_stop_the_poller(events: Any) -> None:
    class FlakyLease:
        def __init__(self) -> None:
            self.renewals = 0

        async def acquire_lease(self, bot_id: str, name: str, *, owner: str, ttl: float) -> bool:
            return True

        async def renew_lease(self, bot_id: str, name: str, *, owner: str, ttl: float) -> bool:
            self.renewals += 1
            raise OSError("redis blip")

        async def release_lease(self, bot_id: str, name: str, *, owner: str) -> bool:
            return True

    lease = FlakyLease()
    poller = make_poller(ScriptedSource([]), EventDispatcher(EventConfig()), lease_store=lease)
    poller.start()
    await until(lambda: lease.renewals >= 2)
    assert poller.running
    await poller.stop()


async def test_stop_interrupts_a_blocked_long_poll_promptly() -> None:
    source = ScriptedSource([])  # blocks forever in fetch()
    poller = make_poller(source, EventDispatcher(EventConfig()))
    poller.start()
    await asyncio.wait_for(source.exhausted.wait(), 2)
    await asyncio.wait_for(poller.stop(timeout=1), 30)
    assert not poller.running
    assert poller.error is None


async def test_lifecycle_misuse_is_reported() -> None:
    poller = make_poller(ScriptedSource([]), EventDispatcher(EventConfig()))
    poller.start()
    with pytest.raises(RuntimeError, match="already started"):
        poller.start()
    await poller.stop()
    with pytest.raises(ClosedClientError):
        await poller.run()
    with pytest.raises(ConfigurationError, match="sink"):
        await EventPoller(ScriptedSource([]), EventConfig(), bot_id=BOT).run()
    with pytest.raises(ValueError, match="lease_ttl"):
        make_poller(ScriptedSource([]), EventDispatcher(EventConfig()), lease_ttl=0)


async def test_no_orphan_tasks_after_stop(events: Any) -> None:
    before = set(asyncio.all_tasks())
    dispatcher = EventDispatcher(EventConfig())
    dispatcher.add_handler(lambda e: None, "message")
    source = ScriptedSource([page([events.message()], "1")])
    poller = make_poller(source, dispatcher, store=MemoryStorage().cursors)
    poller.start()
    await asyncio.wait_for(source.exhausted.wait(), 2)
    await poller.stop()
    await dispatcher.stop()
    await asyncio.sleep(0)
    assert {t for t in asyncio.all_tasks() if t not in before and not t.done()} == set()


async def test_many_independent_pollers_do_not_interfere(events: Any) -> None:
    """Hundreds of bots: each poller keeps its own cursor, queue and registry slot."""
    storage = MemoryStorage()
    registry = PollerRegistry()
    n = 25
    sources, pollers, dispatchers = [], [], []
    handled: dict[str, list[str]] = {}
    for i in range(n):
        bot = f"bot-{i:03d}"
        ev = events.message(bot_id=bot, content=f"for-{bot}")
        src = ScriptedSource([page([ev], f"c{i}")])
        disp = EventDispatcher(EventConfig(), bot_id=bot)
        handled[bot] = []
        disp.add_handler(lambda e, b=bot: handled[b].append(e.message.content), "message")
        poller = EventPoller(
            src,
            EventConfig(),
            bot_id=bot,
            sink=disp,
            cursor_store=storage.cursors,
            clock=FakeClock(),
            registry=registry,
        )
        sources.append(src)
        dispatchers.append(disp)
        pollers.append(poller)
        poller.start()
    for src in sources:
        await asyncio.wait_for(src.exhausted.wait(), 5)
    for p in pollers:
        await p.stop()
    for d in dispatchers:
        await d.stop()
    for i in range(n):
        bot = f"bot-{i:03d}"
        assert handled[bot] == [f"for-{bot}"]  # no event crossover
        assert await storage.cursors.get(bot) == f"c{i}"  # no cursor crossover
    assert not any(registry.is_active(f"bot-{i:03d}") for i in range(n))


# ---------------------------------------------------------------------- stream flavour
async def test_stream_persists_a_page_cursor_after_the_consumer_finished_it(events: Any) -> None:
    storage = MemoryStorage()
    e1, e2 = events.message(), events.message()
    source = ScriptedSource([page([e1, e2], "2"), page([events.message()], "3")])
    poller = EventPoller(
        source,
        EventConfig(),
        bot_id=BOT,
        cursor_store=storage.cursors,
        clock=FakeClock(),
        rng=random.Random(1),
    )
    got: list[str] = []
    async for ev in poller.stream():
        got.append(ev.event_id)
        if len(got) == 1:
            assert await storage.cursors.get(BOT) is None  # mid-page: nothing acknowledged
        if len(got) == 3:
            assert await storage.cursors.get(BOT) == "2"  # page 1 finished, page 2 in progress
            break
    assert got[:2] == [e1.event_id, e2.event_id]
    assert await storage.cursors.get(BOT) == "2"  # breaking left page 2 un-acknowledged


async def test_stream_releases_the_guard_and_raises_terminal_errors(events: Any) -> None:
    registry = PollerRegistry()
    source = ScriptedSource([InvalidTokenError("bad")])
    poller = EventPoller(source, EventConfig(), bot_id=BOT, clock=FakeClock(), registry=registry)
    with pytest.raises(AuthenticationError):
        async for _ in poller.stream():
            pass
    assert not registry.is_active(BOT)
    assert isinstance(poller.error, InvalidTokenError)
    with pytest.raises(ClosedClientError):
        async for _ in poller.stream():
            pass


async def test_stream_stops_when_asked(events: Any) -> None:
    source = ScriptedSource([])
    poller = EventPoller(source, EventConfig(), bot_id=BOT, clock=FakeClock())

    async def consume() -> None:
        async for _ in poller.stream():
            pass

    task = asyncio.create_task(consume())
    await asyncio.wait_for(source.exhausted.wait(), 30)
    await poller.stop()
    await asyncio.wait_for(task, 30)


# ---------------------------------------------------------------------- synchronous iteration
class SyncSource:
    def __init__(self, script: Sequence[EventPage | BaseException]) -> None:
        self.script = list(script)
        self.calls: list[str | None] = []

    def fetch(self, after: str | None, wait: int, limit: int, types: Sequence[str]) -> EventPage:
        self.calls.append(after)
        item = self.script.pop(0)
        if isinstance(item, BaseException):
            raise item
        return item


def test_sync_iterator_yields_events_and_persists_after_each_finished_page(events: Any) -> None:
    storage = MemoryStorage()
    e1, e2 = events.message(), events.message()
    source = SyncSource([page([e1], "1"), page([e2], "2"), page([], "2")])
    clock = FakeClock()
    seen: list[str] = []
    stop = False

    def should_stop() -> bool:
        return stop

    for ev in iter_events_sync(
        source,
        EventConfig(),
        bot_id=BOT,
        cursor_store=storage.cursors,
        clock=clock,
        rng=random.Random(3),
        should_stop=should_stop,
    ):
        seen.append(ev.event_id)
        if len(seen) == 2:
            assert storage.cursors.get_sync(BOT) == "1"  # page 2 not finished yet
            stop = True
    assert seen == [e1.event_id, e2.event_id]
    assert source.calls == [None, "1"]
    assert storage.cursors.get_sync(BOT) == "2"


def test_sync_iterator_pauses_after_empty_pages_and_recovers_from_errors(events: Any) -> None:
    clock = FakeClock()
    resets: list[str | None] = []
    missed: list[MissedEvents] = []
    errors: list[PollerError] = []
    source = SyncSource(
        [
            page([], "0"),
            NetworkError("x"),
            InvalidCursorError("bad"),
            page([events.message()], "9", missed=True),
        ]
    )
    storage = MemoryStorage()
    storage.cursors.set_sync(BOT, "777")
    out = list(
        _take(
            iter_events_sync(
                source,
                EventConfig(),
                bot_id=BOT,
                cursor_store=storage.cursors,
                clock=clock,
                rng=random.Random(3),
                on_invalid_cursor=resets.append,
                on_missed=missed.append,
                on_error=errors.append,
                initial_after="0",
            ),
            1,
        )
    )
    assert len(out) == 1
    assert source.calls == ["0", "0", "0", None]
    assert resets == ["0"]
    assert [m.new_cursor for m in missed] == ["9"]
    assert [e.kind for e in errors] == ["retry", "reset_cursor"]
    assert any(1.0 <= s <= 2.0 for s in clock.sleeps)  # idle pause after the fast empty page
    assert storage.cursors.get_sync(BOT) is None  # the invalid cursor was dropped


def test_sync_iterator_terminal_error_and_guard_release() -> None:
    registry = PollerRegistry()
    source = SyncSource([WebhookModeError("webhook")])
    gen = iter_events_sync(source, EventConfig(), bot_id=BOT, registry=registry, clock=FakeClock())
    with pytest.raises(WebhookModeError):
        next(gen)
    assert not registry.is_active(BOT)


def test_sync_iterator_guard_conflict() -> None:
    registry = PollerRegistry()
    blocker = object()
    registry.acquire(BOT, blocker)
    gen = iter_events_sync(
        SyncSource([]), EventConfig(), bot_id=BOT, registry=registry, clock=FakeClock()
    )
    with pytest.raises(PollerConflictError):
        next(gen)


def _take(it: Any, n: int) -> list[Event]:
    out: list[Event] = []
    for item in it:
        out.append(item)
        if len(out) >= n:
            break
    it.close()
    return out
