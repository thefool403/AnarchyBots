"""EventDispatcher: routing, ordering, bounds, failure isolation, cancellation and acks."""

# ruff: noqa: PT018, ASYNC109

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING, Any

import pytest

from AnarchyBots.config import EventConfig
from AnarchyBots.events import (
    AckTracker,
    Event,
    EventDeduplicator,
    EventDispatcher,
    EventError,
    EventQueueFullError,
    HandlerTimeoutError,
    UnknownEvent,
    by_command,
    parse_event,
)
from AnarchyBots.exceptions import ClosedClientError
from AnarchyBots.observability.metrics import (
    EVENT_QUEUE_DEPTH,
    EVENTS_PROCESSED,
    HANDLER_FAILURES,
    InMemoryMetrics,
)

if TYPE_CHECKING:
    from collections.abc import Callable

BOT = "6f1c2b9e-3d4a-4e5f-8a7b-1c2d3e4f5a6b"


def cfg(**kw: Any) -> EventConfig:
    return EventConfig(**kw)


async def until(predicate: Callable[[], bool], timeout: float = 30.0) -> None:
    """Poll a condition (no fixed sleeps in the assertions that matter)."""
    deadline = asyncio.get_running_loop().time() + timeout
    while not predicate():
        if asyncio.get_running_loop().time() > deadline:
            raise AssertionError("condition not reached in time")
        await asyncio.sleep(0.001)


# ---------------------------------------------------------------------- routing
async def test_handlers_receive_matching_events_only(events: Any) -> None:
    d = EventDispatcher(cfg(), bot_id=BOT)
    seen: list[str] = []

    @d.on("message")
    async def only_messages(ev: Event) -> None:
        seen.append(f"m:{ev.event_id}")

    @d.on("ping", "message.deleted")
    def sync_handler(ev: Event) -> None:
        seen.append(f"s:{ev.type}")

    @d.on()
    async def everything(ev: Event) -> None:
        seen.append(f"*:{ev.type}")

    assert only_messages.__name__ == "only_messages"  # the decorator returns the function unchanged
    m, p = events.message(), events.ping()
    assert await d.submit(m) == "accepted"
    assert await d.submit(p) == "accepted"
    assert await d.wait_idle(2)
    assert f"m:{m.event_id}" in seen
    assert "s:ping" in seen
    assert "*:message" in seen and "*:ping" in seen
    assert "s:message" not in seen
    await d.stop()


async def test_star_means_all_types_and_filter_narrows(events: Any) -> None:
    d = EventDispatcher(cfg())
    got: list[str] = []
    d.add_handler(lambda e: got.append("star:" + e.type), "*")
    d.add_handler(lambda e: got.append("cmd"), "message", filter=by_command("go"))
    await d.submit(events.message())
    await d.submit(events.message(command={"name": "go", "args": [], "text": ""}))
    await d.wait_idle(2)
    assert got.count("cmd") == 1
    assert got.count("star:message") == 2
    await d.stop()


async def test_handlers_run_in_registration_order_and_failures_are_isolated(events: Any) -> None:
    d = EventDispatcher(cfg())
    order: list[str] = []
    errors: list[EventError] = []
    d.add_error_hook(errors.append)

    @d.on("message")
    async def first(ev: Event) -> None:
        order.append("first")

    @d.on("message")
    async def broken(ev: Event) -> None:
        order.append("broken")
        raise RuntimeError("boom")

    @d.on("message")
    async def third(ev: Event) -> None:
        order.append("third")

    await d.submit(events.message())
    await d.wait_idle(2)
    assert order == ["first", "broken", "third"]  # the failure did not skip the next handler
    assert len(errors) == 1
    assert errors[0].kind == "handler"
    assert isinstance(errors[0].exception, RuntimeError)
    assert errors[0].handler is not None and errors[0].handler.endswith("broken")
    assert d.stats().failed == 1 and d.stats().handled == 0
    # the dispatcher is still alive
    await d.submit(events.message())
    await d.wait_idle(2)
    assert d.stats().handler_calls == 6
    await d.stop()


async def test_error_hook_failures_are_ignored(events: Any) -> None:
    d = EventDispatcher(cfg())
    calls: list[int] = []

    def bad_hook(err: EventError) -> None:
        calls.append(1)
        raise ValueError("hook bug")

    async def async_hook(err: EventError) -> None:
        calls.append(2)

    d.add_error_hook(bad_hook)
    d.add_error_hook(async_hook)
    d.add_handler(lambda e: 1 / 0, "message")
    await d.submit(events.message())
    await d.wait_idle(2)
    assert calls == [1, 2]
    await d.stop()


async def test_remove_handler(events: Any) -> None:
    d = EventDispatcher(cfg())
    hits: list[int] = []
    reg = d.add_handler(lambda e: hits.append(1), "message")
    assert d.remove_handler(reg) is True
    assert d.remove_handler(reg) is False
    await d.submit(events.message())
    await d.wait_idle(2)
    assert hits == []
    await d.stop()


async def test_empty_type_names_and_bad_policies_are_rejected() -> None:
    d = EventDispatcher(cfg())
    with pytest.raises(ValueError, match="non-empty"):
        d.add_handler(lambda e: None, "")
    with pytest.raises(ValueError, match="overflow"):
        EventDispatcher(cfg(), overflow="nope")  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="failure"):
        EventDispatcher(cfg(), failure_policy="nope")  # type: ignore[arg-type]


async def test_a_raising_filter_is_reported_and_means_no_match(events: Any) -> None:
    from AnarchyBots.events import predicate

    d = EventDispatcher(cfg())
    errors: list[EventError] = []
    d.add_error_hook(errors.append)
    hits: list[int] = []
    d.add_handler(lambda e: hits.append(1), "message", filter=predicate(lambda e: 1 / 0, "bad"))
    await d.submit(events.message())
    await d.wait_idle(2)
    assert hits == []
    await asyncio.sleep(0.01)  # the filter report is scheduled from a sync context
    assert [e.kind for e in errors] == ["filter"]
    await d.stop()


# ---------------------------------------------------------------------- middleware
async def test_middleware_wraps_handlers_outermost_first(events: Any) -> None:
    d = EventDispatcher(cfg())
    trace: list[str] = []

    async def outer(ev: Event, call_next: Any) -> None:
        trace.append("outer-in")
        await call_next(ev)
        trace.append("outer-out")

    async def inner(ev: Event, call_next: Any) -> None:
        trace.append("inner-in")
        await call_next(ev)
        trace.append("inner-out")

    d.add_middleware(outer)
    d.add_middleware(inner)
    d.add_handler(lambda e: trace.append("handler"), "message")
    await d.submit(events.message())
    await d.wait_idle(2)
    assert trace == ["outer-in", "inner-in", "handler", "inner-out", "outer-out"]
    await d.stop()


async def test_middleware_can_short_circuit(events: Any) -> None:
    d = EventDispatcher(cfg())
    hits: list[int] = []

    async def block(ev: Event, call_next: Any) -> None:
        return None  # policy check failed: do not continue

    d.add_middleware(block)
    d.add_handler(lambda e: hits.append(1), "message")
    await d.submit(events.message())
    await d.wait_idle(2)
    assert hits == []
    assert d.stats().handled == 1  # blocking is a normal outcome, not a failure
    await d.stop()


async def test_middleware_exception_is_reported(events: Any) -> None:
    d = EventDispatcher(cfg())
    errors: list[EventError] = []
    d.add_error_hook(errors.append)

    async def explode(ev: Event, call_next: Any) -> None:
        raise PermissionError("policy bug")

    d.add_middleware(explode)
    await d.submit(events.message())
    await d.wait_idle(2)
    assert [e.kind for e in errors] == ["middleware"]
    assert d.stats().failed == 1
    await d.stop()


# ---------------------------------------------------------------------- timeouts
async def test_handler_timeout_is_reported_and_next_handler_still_runs(events: Any) -> None:
    d = EventDispatcher(cfg(handler_timeout=0.05))
    errors: list[EventError] = []
    d.add_error_hook(errors.append)
    ran: list[str] = []

    async def slow(ev: Event) -> None:
        await asyncio.sleep(5)

    d.add_handler(slow, "message")
    d.add_handler(lambda e: ran.append("after"), "message")
    await d.submit(events.message())
    await d.wait_idle(2)
    assert ran == ["after"]
    assert [e.kind for e in errors] == ["timeout"]
    assert isinstance(errors[0].exception, HandlerTimeoutError)
    assert d.stats().timed_out == 1
    await d.stop()


async def test_a_handlers_own_timeout_error_is_an_ordinary_failure(events: Any) -> None:
    d = EventDispatcher(cfg(handler_timeout=5.0))
    errors: list[EventError] = []
    d.add_error_hook(errors.append)

    async def raises_timeout(ev: Event) -> None:
        raise TimeoutError("upstream call timed out")

    d.add_handler(raises_timeout, "message")
    await d.submit(events.message())
    await d.wait_idle(2)
    assert [e.kind for e in errors] == ["handler"]
    assert d.stats().timed_out == 0
    await d.stop()


async def test_no_timeout_when_disabled(events: Any) -> None:
    d = EventDispatcher(cfg(handler_timeout=None))
    done = asyncio.Event()

    async def handler(ev: Event) -> None:
        await asyncio.sleep(0.02)
        done.set()

    d.add_handler(handler, "message")
    await d.submit(events.message())
    await asyncio.wait_for(done.wait(), 2)
    await d.stop()


# ---------------------------------------------------------------------- concurrency and ordering
async def test_concurrency_is_bounded(events: Any) -> None:
    d = EventDispatcher(cfg(concurrency=3, ordered_per_thread=False, queue_size=100))
    active = 0
    peak = 0

    async def handler(ev: Event) -> None:
        nonlocal active, peak
        active += 1
        peak = max(peak, active)
        await asyncio.sleep(0.01)
        active -= 1

    d.add_handler(handler, "message")
    for _ in range(12):
        await d.submit(events.message())
    assert await d.wait_idle(5)
    assert peak == 3
    await d.stop()


async def test_same_thread_is_serial_in_submission_order_but_threads_run_in_parallel(
    events: Any,
) -> None:
    d = EventDispatcher(cfg(concurrency=8, ordered_per_thread=True, queue_size=100))
    started: list[tuple[str, int]] = []
    in_thread: dict[str, int] = {}
    max_in_thread = 0
    both_threads_running = asyncio.Event()
    running_threads: set[str] = set()

    async def handler(ev: Event) -> None:
        nonlocal max_in_thread
        thread = str(ev.thread_id)
        seq = int(ev.message.content)  # type: ignore[attr-defined]
        started.append((thread, seq))
        in_thread[thread] = in_thread.get(thread, 0) + 1
        max_in_thread = max(max_in_thread, in_thread[thread])
        running_threads.add(thread)
        if len(running_threads) == 2:
            both_threads_running.set()
        await asyncio.sleep(0.01)
        in_thread[thread] -= 1

    d.add_handler(handler, "message")
    for i in range(5):
        await d.submit(events.message(thread_id="A", content=str(i)))
        await d.submit(events.message(thread_id="B", content=str(i)))
    assert await d.wait_idle(5)
    assert max_in_thread == 1  # never two events of one chat at once
    assert both_threads_running.is_set()  # but different chats overlapped
    assert [s for t, s in started if t == "A"] == [0, 1, 2, 3, 4]
    assert [s for t, s in started if t == "B"] == [0, 1, 2, 3, 4]
    await d.stop()


async def test_unordered_mode_allows_overlap_within_a_thread(events: Any) -> None:
    d = EventDispatcher(cfg(concurrency=4, ordered_per_thread=False))
    active = 0
    peak = 0

    async def handler(ev: Event) -> None:
        nonlocal active, peak
        active += 1
        peak = max(peak, active)
        await asyncio.sleep(0.02)
        active -= 1

    d.add_handler(handler, "message")
    for _ in range(4):
        await d.submit(events.message(thread_id="same"))
    await d.wait_idle(5)
    assert peak > 1
    await d.stop()


async def test_events_without_a_thread_share_one_lane(events: Any) -> None:
    d = EventDispatcher(cfg(concurrency=8, ordered_per_thread=True))
    active = 0
    peak = 0

    async def handler(ev: Event) -> None:
        nonlocal active, peak
        active += 1
        peak = max(peak, active)
        await asyncio.sleep(0.005)
        active -= 1

    d.add_handler(handler, "ping")
    for _ in range(4):
        await d.submit(events.ping())
    await d.wait_idle(5)
    assert peak == 1
    await d.stop()


# ---------------------------------------------------------------------- bounded queue
async def test_block_policy_applies_backpressure(events: Any) -> None:
    d = EventDispatcher(
        cfg(queue_size=2, concurrency=1, ordered_per_thread=False), overflow="block"
    )
    gate = asyncio.Event()
    started = asyncio.Event()

    async def handler(ev: Event) -> None:
        started.set()
        await gate.wait()

    d.add_handler(handler, "message")
    await d.submit(events.message())
    await started.wait()
    await d.submit(events.message())
    third = asyncio.create_task(d.submit(events.message()))
    await asyncio.sleep(0.03)
    assert not third.done()  # the producer is held back: memory stays bounded
    assert d.pending == 2
    gate.set()
    assert await asyncio.wait_for(third, 30) == "accepted"
    assert await d.wait_idle(30)
    assert d.stats().handled == 3
    await d.stop()


async def test_raise_policy_refuses_and_allows_a_retry_later(events: Any) -> None:
    d = EventDispatcher(
        cfg(queue_size=1, concurrency=1, ordered_per_thread=False), overflow="raise"
    )
    gate = asyncio.Event()
    handled: list[str] = []

    async def handler(ev: Event) -> None:
        await gate.wait()
        handled.append(ev.event_id)

    d.add_handler(handler, "message")
    first, second = events.message(), events.message()
    await d.submit(first)
    with pytest.raises(EventQueueFullError):
        await d.submit(second)
    gate.set()
    await d.wait_idle(2)
    # the refused event was un-marked in the de-duplicator, so offering it again works
    assert await d.submit(second) == "accepted"
    await d.wait_idle(2)
    assert handled == [first.event_id, second.event_id]
    await d.stop()


async def test_drop_oldest_policy_sacrifices_the_oldest_queued_event_loudly(events: Any) -> None:
    d = EventDispatcher(
        cfg(queue_size=2, concurrency=1, ordered_per_thread=False), overflow="drop_oldest"
    )
    gate = asyncio.Event()
    started = asyncio.Event()
    handled: list[str] = []
    errors: list[EventError] = []
    d.add_error_hook(errors.append)

    async def handler(ev: Event) -> None:
        started.set()
        await gate.wait()
        handled.append(ev.message.content)  # type: ignore[attr-defined]

    d.add_handler(handler, "message")
    tracker = AckTracker()
    acks = tracker.open("c1", 3)
    await d.submit(events.message(content="running"), ack=acks[0])
    await started.wait()
    await d.submit(events.message(content="oldest-queued"), ack=acks[1])
    await d.submit(events.message(content="newest"), ack=acks[2])
    assert d.pending == 2
    gate.set()
    await d.wait_idle(2)
    assert handled == ["running", "newest"]
    assert d.stats().dropped == 1
    await asyncio.sleep(0.01)
    assert [e.kind for e in errors] == ["dropped"]  # never silent
    assert tracker.safe_cursor == "c1"  # the lossy policy acknowledges what it dropped
    await d.stop()


# ---------------------------------------------------------------------- dedup, foreign events
async def test_duplicates_are_skipped_and_acknowledged(events: Any) -> None:
    d = EventDispatcher(cfg())
    hits: list[int] = []
    d.add_handler(lambda e: hits.append(1), "message")
    event = events.message()
    tracker = AckTracker()
    handles = tracker.open("c1", 2)
    assert await d.submit(event, ack=handles[0]) == "accepted"
    assert await d.submit(event, ack=handles[1]) == "duplicate"
    assert handles[1].state == "done"  # a duplicate must not block the cursor
    await d.wait_idle(2)
    assert hits == [1]
    assert d.stats().duplicates == 1
    await d.stop()


async def test_custom_deduplicator_is_used(events: Any) -> None:
    dedup = EventDeduplicator(capacity=5)
    d = EventDispatcher(cfg(), deduplicator=dedup)
    d.add_handler(lambda e: None, "message")
    event = events.message()
    await d.submit(event)
    assert event.event_id in dedup
    await d.stop()


async def test_events_for_another_bot_are_refused(events: Any) -> None:
    d = EventDispatcher(cfg(), bot_id=BOT)
    hits: list[int] = []
    d.add_handler(lambda e: hits.append(1), "message")
    foreign = events.message(bot_id="99999999-9999-4999-8999-999999999999")
    tracker = AckTracker()
    (handle,) = tracker.open("c", 1)
    assert await d.submit(foreign, ack=handle) == "foreign"
    assert handle.state == "done"
    assert not await d.process(events.message(bot_id="99999999-9999-4999-8999-999999999999"))
    await d.wait_idle(1)
    assert hits == []
    assert d.stats().foreign == 2
    await d.stop()


# ---------------------------------------------------------------------- acknowledgement semantics
async def test_ack_is_resolved_only_after_the_handler_finished(events: Any) -> None:
    d = EventDispatcher(cfg())
    gate = asyncio.Event()

    async def handler(ev: Event) -> None:
        await gate.wait()

    d.add_handler(handler, "message")
    tracker = AckTracker()
    (handle,) = tracker.open("c1", 1)
    await d.submit(events.message(), ack=handle)
    await asyncio.sleep(0.02)
    assert handle.state == "pending"  # accepted != handled
    assert tracker.safe_cursor is None
    gate.set()
    await until(lambda: handle.state == "done")
    assert tracker.safe_cursor == "c1"
    await d.stop()


async def test_failure_policy_ack_and_report_acknowledges_the_failed_event(events: Any) -> None:
    d = EventDispatcher(cfg(), failure_policy="ack_and_report")
    d.add_handler(lambda e: 1 / 0, "message")
    tracker = AckTracker()
    (handle,) = tracker.open("c1", 1)
    await d.submit(events.message(), ack=handle)
    await d.wait_idle(2)
    assert handle.state == "done"
    await d.stop()


async def test_failure_policy_hold_keeps_the_cursor_back_and_allows_redelivery(events: Any) -> None:
    d = EventDispatcher(cfg(), failure_policy="hold")
    attempts: list[int] = []

    def flaky(ev: Event) -> None:
        attempts.append(1)
        if len(attempts) == 1:
            raise RuntimeError("transient")

    d.add_handler(flaky, "message")
    tracker = AckTracker()
    handles = tracker.open("c1", 2)
    event = events.message()
    await d.submit(event, ack=handles[0])
    await d.wait_idle(2)
    assert handles[0].state == "held"
    assert tracker.safe_cursor is None
    # the redelivery is processed again (not treated as a duplicate) and releases the hold
    assert await d.submit(event, ack=handles[1]) == "accepted"
    await d.wait_idle(2)
    assert handles[1].state == "done"
    handles[0].done()
    assert tracker.safe_cursor == "c1"
    assert len(attempts) == 2
    await d.stop()


# ---------------------------------------------------------------------- lifecycle
async def test_stop_drains_in_flight_work(events: Any) -> None:
    d = EventDispatcher(cfg())
    finished: list[int] = []

    async def handler(ev: Event) -> None:
        await asyncio.sleep(0.03)
        finished.append(1)

    d.add_handler(handler, "message")
    for _ in range(3):
        await d.submit(events.message())
    await d.stop(timeout=5)
    assert finished == [1, 1, 1]
    assert d.state == "stopped"
    assert d.pending == 0


async def test_stop_without_drain_cancels_and_never_acknowledges(events: Any) -> None:
    d = EventDispatcher(cfg(concurrency=1, ordered_per_thread=False))
    started = asyncio.Event()
    cancelled: list[int] = []

    async def handler(ev: Event) -> None:
        started.set()
        try:
            await asyncio.sleep(60)
        except asyncio.CancelledError:
            cancelled.append(1)
            raise

    d.add_handler(handler, "message")
    tracker = AckTracker()
    handles = tracker.open("c1", 2)
    await d.submit(events.message(), ack=handles[0])
    await started.wait()
    await d.submit(events.message(), ack=handles[1])  # queued, never started
    await d.stop(drain=False)
    assert cancelled == [1]
    assert [h.state for h in handles] == ["pending", "pending"]  # re-delivered after a restart
    assert tracker.safe_cursor is None
    assert d.stats().cancelled == 1
    assert d.pending == 0


async def test_stop_after_drain_timeout_cancels_the_rest(events: Any) -> None:
    d = EventDispatcher(cfg(handler_timeout=None))
    started = asyncio.Event()

    async def handler(ev: Event) -> None:
        started.set()
        await asyncio.sleep(60)

    d.add_handler(handler, "message")
    await d.submit(events.message())
    await started.wait()
    await d.stop(timeout=0.05)
    assert d.state == "stopped"
    assert d.stats().cancelled == 1


async def test_no_orphan_tasks_after_stop(events: Any) -> None:
    before = set(asyncio.all_tasks())
    d = EventDispatcher(cfg())
    d.add_handler(lambda e: None, "message")
    for _ in range(20):
        await d.submit(events.message(thread_id=str(_)))
    await d.stop()
    await asyncio.sleep(0)
    leftovers = {t for t in asyncio.all_tasks() if t not in before and not t.done()}
    assert leftovers == set()


async def test_submit_after_stop_is_refused_and_stop_is_idempotent(events: Any) -> None:
    d = EventDispatcher(cfg())
    await d.start()
    await d.start()  # idempotent
    await d.stop()
    await d.stop()
    await d.aclose()
    with pytest.raises(ClosedClientError):
        await d.submit(events.message())
    with pytest.raises(ClosedClientError):
        await d.start()
    with pytest.raises(ClosedClientError):
        d.stream()


async def test_blocked_producer_is_released_when_the_dispatcher_stops(events: Any) -> None:
    d = EventDispatcher(
        cfg(queue_size=1, concurrency=1, ordered_per_thread=False, handler_timeout=None)
    )
    started = asyncio.Event()

    async def handler(ev: Event) -> None:
        started.set()
        await asyncio.sleep(60)

    d.add_handler(handler, "message")
    await d.submit(events.message())
    await started.wait()
    blocked = asyncio.create_task(d.submit(events.message()))
    await asyncio.sleep(0.02)
    assert not blocked.done()
    await d.stop(drain=False)
    with pytest.raises(ClosedClientError):
        await asyncio.wait_for(blocked, 30)


async def test_async_context_manager(events: Any) -> None:
    hits: list[int] = []
    async with EventDispatcher(cfg()) as d:
        d.add_handler(lambda e: hits.append(1), "message")
        assert d.state == "running"
        await d.submit(events.message())
    assert d.state == "stopped"
    assert hits == [1]


async def test_wait_idle_times_out(events: Any) -> None:
    d = EventDispatcher(cfg(handler_timeout=None))
    gate = asyncio.Event()

    async def handler(ev: Event) -> None:
        await gate.wait()

    d.add_handler(handler, "message")
    await d.submit(events.message())
    assert await d.wait_idle(0.02) is False
    gate.set()
    assert await d.wait_idle(2) is True
    await d.stop()


# ---------------------------------------------------------------------- stream
async def test_stream_yields_events_and_acknowledges_on_next(events: Any) -> None:
    d = EventDispatcher(cfg())
    tracker = AckTracker()
    handles = tracker.open("c1", 2)
    first, second = events.message(thread_id="A"), events.message(thread_id="B")
    async with d.stream("message") as stream:
        await d.submit(first, ack=handles[0])
        await d.submit(second, ack=handles[1])
        got_first = await anext(stream)
        await asyncio.sleep(0.02)
        assert handles[0].state == "pending"  # still being "handled" by the consumer
        got_second = await anext(stream)  # asking for the next one finishes the previous
        await until(lambda: handles[0].state == "done" or handles[1].state == "done")
        assert {got_first.event_id, got_second.event_id} == {first.event_id, second.event_id}
    await d.wait_idle(2)
    assert all(h.state == "done" for h in handles)  # closing releases the last one too
    await d.stop()


async def test_stream_ends_when_the_dispatcher_stops(events: Any) -> None:
    d = EventDispatcher(cfg())
    received: list[str] = []

    async def consume() -> None:
        async for ev in d.stream("message"):
            received.append(ev.event_id)  # noqa: PERF401 - must be visible incrementally

    task = asyncio.create_task(consume())
    await asyncio.sleep(0.01)
    await d.submit(events.message())
    await until(lambda: len(received) == 1)
    await d.stop()
    await asyncio.wait_for(task, 30)


async def test_stream_filters_by_type(events: Any) -> None:
    d = EventDispatcher(cfg())
    got: list[str] = []
    async with d.stream("ping") as stream:
        await d.submit(events.message())
        await d.submit(events.ping())
        ev = await asyncio.wait_for(anext(stream), 2)
        got.append(ev.type)
    assert got == ["ping"]
    await d.stop()


# ---------------------------------------------------------------------- deletion hooks
class RecordingPurger:
    def __init__(self) -> None:
        self.calls: list[tuple[str, str, str]] = []

    async def purge(self, bot_id: str, thread_id: str, message_id: str) -> None:
        self.calls.append((bot_id, thread_id, message_id))

    def purge_sync(self, bot_id: str, thread_id: str, message_id: str) -> None:
        raise AssertionError("the async flavour is used inside the dispatcher")


async def test_message_deleted_calls_purgers_before_handlers(events: Any) -> None:
    d = EventDispatcher(cfg(), bot_id=BOT)
    order: list[str] = []
    purger = RecordingPurger()
    original = purger.purge

    async def tracking_purge(bot_id: str, thread_id: str, message_id: str) -> None:
        order.append("purge")
        await original(bot_id, thread_id, message_id)

    purger.purge = tracking_purge  # type: ignore[method-assign]
    d.add_purger(purger)
    sync_calls: list[tuple[str, str, str]] = []
    d.add_purger(lambda b, t, m: sync_calls.append((b, t, m)))  # a plain callable works too
    d.add_handler(lambda e: order.append("handler"), "message.deleted")
    await d.submit(parse_event(events.raw_deleted(thread_id="48213", message_id="90210")))
    await d.wait_idle(2)
    assert order == ["purge", "handler"]
    assert purger.calls == [(BOT, "48213", "90210")]
    assert sync_calls == [(BOT, "48213", "90210")]
    await d.stop()


async def test_purger_errors_are_isolated_and_reported(events: Any) -> None:
    d = EventDispatcher(cfg())
    errors: list[EventError] = []
    d.add_error_hook(errors.append)
    good = RecordingPurger()

    async def bad(bot_id: str, thread_id: str, message_id: str) -> None:
        raise OSError("disk gone")

    d.add_purger(bad)
    d.add_purger(good)
    handler_hits: list[int] = []
    d.add_handler(lambda e: handler_hits.append(1), "message.deleted")
    await d.submit(parse_event(events.raw_deleted()))
    await d.wait_idle(2)
    assert len(good.calls) == 1  # the second purger still ran
    assert handler_hits == [1]  # and so did the handler
    assert [e.kind for e in errors] == ["purger"]
    await d.stop()


async def test_purgers_only_run_for_message_deleted(events: Any) -> None:
    d = EventDispatcher(cfg())
    purger = RecordingPurger()
    d.add_purger(purger)
    await d.submit(events.message())
    await d.submit(events.ping())
    await d.wait_idle(2)
    assert purger.calls == []
    await d.stop()


# ---------------------------------------------------------------------- malformed / unknown
async def test_malformed_known_event_never_reaches_typed_handlers(events: Any) -> None:
    d = EventDispatcher(cfg())
    typed: list[int] = []
    catch_all: list[Event] = []
    errors: list[EventError] = []
    d.add_error_hook(errors.append)
    d.add_handler(lambda e: typed.append(1), "message")
    d.add_handler(catch_all.append)
    raw = events.raw_message()
    del raw["message"]["author"]
    broken = parse_event(raw)
    assert isinstance(broken, UnknownEvent) and broken.malformed
    await d.submit(broken)
    await d.wait_idle(2)
    assert typed == []  # fail closed
    assert catch_all == [broken]
    assert [e.kind for e in errors] == ["malformed"]
    await d.stop()


async def test_unknown_event_types_reach_handlers_registered_for_them(raw_event: Any) -> None:
    d = EventDispatcher(cfg())
    got: list[Event] = []
    d.add_handler(got.append, "poll.vote")
    event = parse_event(raw_event("unknown_future_type"))
    await d.submit(event)
    await d.wait_idle(2)
    assert got == [event]
    await d.stop()


# ---------------------------------------------------------------------- process() and stats
async def test_process_runs_inline_and_deduplicates(events: Any) -> None:
    d = EventDispatcher(cfg())
    hits: list[int] = []
    d.add_handler(lambda e: hits.append(1), "message")
    event = events.message()
    assert await d.process(event) is True
    assert hits == [1]
    assert await d.process(event) is False  # duplicate
    d.add_handler(lambda e: 1 / 0, "message")
    assert await d.process(events.message()) is False  # failure reported as False
    await d.stop()


async def test_process_with_hold_policy_forgets_a_failed_event(events: Any) -> None:
    d = EventDispatcher(cfg(), failure_policy="hold")
    calls: list[int] = []

    def flaky(e: Event) -> None:
        calls.append(1)
        if len(calls) == 1:
            raise RuntimeError("x")

    d.add_handler(flaky, "message")
    event = events.message()
    assert await d.process(event) is False
    assert await d.process(event) is True
    await d.stop()


async def test_stats_snapshot(events: Any) -> None:
    d = EventDispatcher(cfg())
    d.add_handler(lambda e: None, "message")
    for _ in range(3):
        await d.submit(events.message())
    await d.wait_idle(2)
    s = d.stats()
    assert (s.received, s.accepted, s.handled, s.failed, s.queued, s.in_flight) == (
        3,
        3,
        3,
        0,
        0,
        0,
    )
    await d.stop()


# ---------------------------------------------------------------------- metrics
async def test_metrics_are_emitted_with_bounded_labels(events: Any, raw_event: Any) -> None:
    metrics = InMemoryMetrics()
    d = EventDispatcher(cfg(), metrics=metrics)
    d.add_handler(lambda e: None, "message")
    d.add_handler(lambda e: 1 / 0, "ping")
    await d.submit(events.message())
    await d.submit(events.ping())
    await d.submit(parse_event(raw_event("unknown_future_type")))  # unknown type -> "other" label
    dup = events.message()
    await d.submit(dup)
    await d.submit(dup)
    await d.wait_idle(2)
    assert metrics.counter(EVENTS_PROCESSED, ("message", "ok")) == 2
    assert metrics.counter(EVENTS_PROCESSED, ("ping", "error")) == 1
    assert metrics.counter(EVENTS_PROCESSED, ("other", "ok")) == 1
    assert metrics.counter(EVENTS_PROCESSED, ("message", "duplicate")) == 1
    assert metrics.counter(HANDLER_FAILURES, ("ping",)) == 1
    assert metrics.gauge(EVENT_QUEUE_DEPTH) == 0.0
    labels_seen = {labels[0] for labels in metrics.series(EVENTS_PROCESSED)}
    assert "poll.vote" not in labels_seen  # unbounded type strings never become label values
    await d.stop()
