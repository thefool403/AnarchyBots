"""The queue consumer: handlers run out of band, acks follow handling, nothing spins."""

# ruff: noqa: TC001
from __future__ import annotations

import asyncio
import json
from typing import TYPE_CHECKING

import pytest
from wh_support import SECRET, build_delivery

from AnarchyBots.config import EventConfig
from AnarchyBots.events import Event, EventDispatcher
from AnarchyBots.exceptions import ConfigurationError
from AnarchyBots.storage import MemoryStorage
from AnarchyBots.testing import FakeClock
from AnarchyBots.testing.factories import SAMPLE_BOT_ID, make_event
from AnarchyBots.webhook import WebhookReceiver, WebhookVerifier, WebhookWorker

if TYPE_CHECKING:
    from AnarchyBots.storage.protocols import QueuedEvent


async def put_event(
    storage: MemoryStorage, event_id: str, event_type: str = "message", **kw
) -> None:  # type: ignore[no-untyped-def]
    payload = json.dumps(make_event(event_type, event_id=event_id, **kw))
    await storage.queue.put(SAMPLE_BOT_ID, payload)


def make_worker(storage, dispatcher, clock, **kwargs) -> WebhookWorker:  # type: ignore[no-untyped-def]
    return WebhookWorker(storage.queue, SAMPLE_BOT_ID, dispatcher, clock=clock, **kwargs)


@pytest.fixture
def dispatcher(clock: FakeClock) -> EventDispatcher:
    return EventDispatcher(EventConfig(), bot_id=SAMPLE_BOT_ID, clock=clock)


async def test_events_are_handled_then_acked(
    storage: MemoryStorage, dispatcher: EventDispatcher, clock: FakeClock
) -> None:
    handled: list[str] = []

    @dispatcher.on("message")
    async def on_message(event: Event) -> None:
        handled.append(event.event_id)

    for index in range(3):
        await put_event(storage, f"evt-{index}")
    worker = make_worker(storage, dispatcher, clock)
    assert await worker.run_once() == 3
    assert await worker.drain(2)
    assert sorted(handled) == ["evt-0", "evt-1", "evt-2"]
    assert await storage.queue.size(SAMPLE_BOT_ID) == 0
    assert worker.stats.acked == 3
    assert worker.stats.in_flight == 0
    await dispatcher.aclose()


async def test_nothing_is_acked_before_the_handler_finishes(
    storage: MemoryStorage, dispatcher: EventDispatcher, clock: FakeClock
) -> None:
    started = asyncio.Event()
    release = asyncio.Event()

    @dispatcher.on("message")
    async def slow(event: Event) -> None:
        started.set()
        await release.wait()

    await put_event(storage, "slow-1")
    worker = make_worker(storage, dispatcher, clock)
    await worker.run_once()
    await asyncio.wait_for(started.wait(), 1)
    await worker._flush_acks()
    assert await storage.queue.size(SAMPLE_BOT_ID) == 1  # still leased, not deleted
    assert worker.stats.in_flight == 1
    release.set()
    assert await worker.drain(2)
    assert await storage.queue.size(SAMPLE_BOT_ID) == 0
    await dispatcher.aclose()


async def test_a_handler_failure_is_isolated_and_the_event_is_acked_by_default(
    storage: MemoryStorage, dispatcher: EventDispatcher, clock: FakeClock
) -> None:
    @dispatcher.on("message")
    async def boom(event: Event) -> None:
        raise RuntimeError("handler bug")

    await put_event(storage, "bad-1")
    worker = make_worker(storage, dispatcher, clock)
    await worker.run_once()
    assert await worker.drain(2)
    assert await storage.queue.size(SAMPLE_BOT_ID) == 0
    await dispatcher.aclose()


async def test_hold_policy_leaves_the_item_for_redelivery(
    storage: MemoryStorage, clock: FakeClock
) -> None:
    dispatcher = EventDispatcher(
        EventConfig(), bot_id=SAMPLE_BOT_ID, clock=clock, failure_policy="hold"
    )
    attempts: list[str] = []

    @dispatcher.on("message")
    async def flaky(event: Event) -> None:
        attempts.append(event.event_id)
        if len(attempts) == 1:
            raise RuntimeError("first attempt fails")

    await put_event(storage, "retry-1")
    worker = make_worker(storage, dispatcher, clock, visibility_timeout=30)
    await worker.run_once()
    await worker.drain(2)
    assert await storage.queue.size(SAMPLE_BOT_ID) == 1  # not acked: it will come back
    clock.advance(31)  # visibility timeout elapses -> redelivery
    worker._inflight.clear()
    await worker.run_once()
    await worker.drain(2)
    assert len(attempts) == 2
    assert await storage.queue.size(SAMPLE_BOT_ID) == 0
    await dispatcher.aclose()


async def test_poison_items_are_acked_reported_and_never_block_others(
    storage: MemoryStorage, dispatcher: EventDispatcher, clock: FakeClock
) -> None:
    handled: list[str] = []
    poisoned: list[QueuedEvent] = []

    @dispatcher.on("message")
    async def on_message(event: Event) -> None:
        handled.append(event.event_id)

    await storage.queue.put(SAMPLE_BOT_ID, b"this is not json")
    await storage.queue.put(SAMPLE_BOT_ID, b"[1,2,3]")
    await put_event(storage, "good-1")
    worker = make_worker(storage, dispatcher, clock, on_poison=poisoned.append)
    await worker.run_once()
    await worker.drain(2)
    assert handled == ["good-1"]
    assert len(poisoned) == 2
    assert worker.stats.poison == 2
    assert await storage.queue.size(SAMPLE_BOT_ID) == 0
    await dispatcher.aclose()


async def test_a_failing_poison_hook_does_not_stop_the_worker(
    storage: MemoryStorage, dispatcher: EventDispatcher, clock: FakeClock
) -> None:
    def hook(item: QueuedEvent) -> None:
        raise RuntimeError("dead-letter store down")

    await storage.queue.put(SAMPLE_BOT_ID, b"garbage")
    worker = make_worker(storage, dispatcher, clock, on_poison=hook)
    assert await worker.run_once() == 1
    assert await storage.queue.size(SAMPLE_BOT_ID) == 0
    await dispatcher.aclose()


async def test_an_item_still_being_handled_is_not_submitted_twice(
    storage: MemoryStorage, dispatcher: EventDispatcher, clock: FakeClock
) -> None:
    started = asyncio.Event()
    release = asyncio.Event()
    calls: list[str] = []

    @dispatcher.on("message")
    async def slow(event: Event) -> None:
        calls.append(event.event_id)
        started.set()
        await release.wait()

    await put_event(storage, "once-1")
    worker = make_worker(storage, dispatcher, clock, visibility_timeout=5)
    await worker.run_once()
    await asyncio.wait_for(started.wait(), 1)
    clock.advance(10)  # the lease expired while the handler is still running
    assert await worker.run_once() == 1  # the queue hands the same item out again...
    assert worker.stats.submitted == 1  # ...but the worker did not submit it a second time
    release.set()
    await worker.drain(2)
    assert calls == ["once-1"]
    await dispatcher.aclose()


async def test_max_in_flight_bounds_fetching(
    storage: MemoryStorage, dispatcher: EventDispatcher, clock: FakeClock
) -> None:
    release = asyncio.Event()

    @dispatcher.on("message")
    async def slow(event: Event) -> None:
        await release.wait()

    for index in range(10):
        await put_event(storage, f"b-{index}")
    worker = make_worker(storage, dispatcher, clock, batch_size=10, max_in_flight=3)
    assert await worker.run_once() == 3
    assert await worker.run_once() == 0  # at capacity: nothing more is leased
    assert worker.stats.in_flight == 3
    release.set()
    await worker.drain(2)
    await dispatcher.aclose()


async def test_unknown_event_types_flow_through(
    storage: MemoryStorage, dispatcher: EventDispatcher, clock: FakeClock
) -> None:
    seen: list[str] = []

    @dispatcher.on("*")
    async def everything(event: Event) -> None:
        seen.append(event.type)

    await put_event(storage, "u-1", "room.hologram")
    worker = make_worker(storage, dispatcher, clock)
    await worker.run_once()
    await worker.drain(2)
    assert seen == ["room.hologram"]
    await dispatcher.aclose()


async def test_queue_errors_back_off_instead_of_spinning(
    storage: MemoryStorage, dispatcher: EventDispatcher
) -> None:
    clock = FakeClock()

    class BrokenQueue:
        calls = 0

        async def get(self, *a, **k):  # type: ignore[no-untyped-def]
            BrokenQueue.calls += 1
            if BrokenQueue.calls >= 6:
                raise asyncio.CancelledError
            raise RuntimeError("queue down")

        async def ack(self, *a, **k):  # type: ignore[no-untyped-def]
            return 0

        async def nack(self, *a, **k):  # type: ignore[no-untyped-def]
            return 0

    worker = WebhookWorker(
        BrokenQueue(),
        SAMPLE_BOT_ID,
        dispatcher,
        clock=clock,  # type: ignore[arg-type]
        error_backoff_initial=1.0,
        error_backoff_max=4.0,
    )
    with pytest.raises(asyncio.CancelledError):
        await worker._loop()
    assert clock.sleeps == [1.0, 2.0, 4.0, 4.0, 4.0]  # exponential, then held at the maximum
    assert worker.stats.errors == 5


async def test_an_empty_queue_backs_off_between_polls(
    storage: MemoryStorage, dispatcher: EventDispatcher
) -> None:
    clock = FakeClock()
    polls = 0
    real_get = storage.queue.get

    async def counting_get(*args, **kwargs):  # type: ignore[no-untyped-def]
        nonlocal polls
        polls += 1
        if polls > 6:
            raise asyncio.CancelledError
        return await real_get(*args, **kwargs)

    storage.queue.get = counting_get  # type: ignore[method-assign]
    worker = WebhookWorker(
        storage.queue, SAMPLE_BOT_ID, dispatcher, clock=clock, idle_min=0.1, idle_max=0.5
    )
    with pytest.raises(asyncio.CancelledError):
        await worker._loop()
    assert clock.sleeps == [0.1, 0.2, 0.4, 0.5, 0.5, 0.5]  # grows, then holds: never a tight loop


async def test_background_loop_start_stop_and_graceful_drain(storage: MemoryStorage) -> None:
    dispatcher = EventDispatcher(EventConfig(), bot_id=SAMPLE_BOT_ID)
    done = asyncio.Event()

    @dispatcher.on("message")
    async def handler(event: Event) -> None:
        done.set()

    worker = WebhookWorker(storage.queue, SAMPLE_BOT_ID, dispatcher, idle_min=0.005, idle_max=0.02)
    async with worker:
        assert worker.running
        await put_event(storage, "loop-1")
        await asyncio.wait_for(done.wait(), 2)
    assert not worker.running
    assert await storage.queue.size(SAMPLE_BOT_ID) == 0
    await worker.start()  # restartable
    await worker.start()  # idempotent
    await worker.stop(1)
    await dispatcher.aclose()


async def test_stop_before_start_is_harmless(
    storage: MemoryStorage, dispatcher: EventDispatcher
) -> None:
    worker = WebhookWorker(storage.queue, SAMPLE_BOT_ID, dispatcher)
    await worker.stop(0.1)
    assert "WebhookWorker" in repr(worker)
    await dispatcher.aclose()


async def test_ack_failures_are_retried_not_lost(
    storage: MemoryStorage, dispatcher: EventDispatcher, clock: FakeClock
) -> None:
    @dispatcher.on("message")
    async def ok(event: Event) -> None:
        return None

    await put_event(storage, "ack-1")
    real_ack = storage.queue.ack
    failures = 1

    async def flaky_ack(bot_id, receipts):  # type: ignore[no-untyped-def]
        nonlocal failures
        if failures:
            failures -= 1
            raise RuntimeError("ack failed")
        return await real_ack(bot_id, receipts)

    storage.queue.ack = flaky_ack  # type: ignore[method-assign]
    worker = make_worker(storage, dispatcher, clock)
    await worker.run_once()
    await dispatcher.wait_idle(2)
    with pytest.raises(RuntimeError):
        await worker._flush_acks()
    assert await worker.drain(2)  # the receipt was kept and acked on the next attempt
    assert await storage.queue.size(SAMPLE_BOT_ID) == 0
    await dispatcher.aclose()


async def test_a_dispatcher_that_refuses_nacks_the_item_and_raises(
    storage: MemoryStorage, clock: FakeClock
) -> None:
    dispatcher = EventDispatcher(EventConfig(), bot_id=SAMPLE_BOT_ID, clock=clock)
    await dispatcher.start()
    await dispatcher.stop()
    await put_event(storage, "closed-1")
    worker = make_worker(storage, dispatcher, clock)
    with pytest.raises(Exception, match="stopped"):
        await worker.run_once()
    assert worker.stats.in_flight == 0
    assert await storage.queue.size(SAMPLE_BOT_ID) == 1  # nacked: visible again


async def test_foreign_items_are_not_submitted(
    storage: MemoryStorage, dispatcher: EventDispatcher, clock: FakeClock
) -> None:
    class LeakyQueue:
        def __init__(self, inner: MemoryStorage) -> None:
            self.inner = inner.queue

        async def get(self, bot_id, **kw):  # type: ignore[no-untyped-def]
            items = await self.inner.get(bot_id, **kw)
            return [
                type(i)(i.receipt, "someone-else", i.payload, i.enqueued_at, i.attempts)
                for i in items
            ]

        async def ack(self, *a, **k):  # type: ignore[no-untyped-def]
            return await self.inner.ack(*a, **k)

        async def nack(self, *a, **k):  # type: ignore[no-untyped-def]
            return await self.inner.nack(*a, **k)

    handled: list[str] = []

    @dispatcher.on("*")
    async def sink(event: Event) -> None:
        handled.append(event.event_id)

    await put_event(storage, "leak-1")
    worker = WebhookWorker(LeakyQueue(storage), SAMPLE_BOT_ID, dispatcher, clock=clock)  # type: ignore[arg-type]
    await worker.run_once()
    assert handled == []
    await dispatcher.aclose()


def test_worker_construction_is_validated(
    storage: MemoryStorage, dispatcher: EventDispatcher
) -> None:
    for kwargs in (
        {"batch_size": 0},
        {"visibility_timeout": 0},
        {"idle_min": 0},
        {"idle_min": 2, "idle_max": 1},
        {"error_backoff_initial": 5, "error_backoff_max": 1},
        {"max_in_flight": 0},
    ):
        with pytest.raises(ConfigurationError):
            WebhookWorker(storage.queue, SAMPLE_BOT_ID, dispatcher, **kwargs)  # type: ignore[arg-type]
    with pytest.raises(ConfigurationError):
        WebhookWorker(storage.queue, "", dispatcher)


async def test_end_to_end_receiver_then_worker(
    storage: MemoryStorage, dispatcher: EventDispatcher, clock: FakeClock
) -> None:
    """The slow handler runs after the HTTP answer was produced."""
    receiver = WebhookReceiver(
        WebhookVerifier([SECRET], clock=clock),
        bot_id=SAMPLE_BOT_ID,
        dedup=storage.dedup,
        queue=storage.queue,
        clock=clock,
    )
    release = asyncio.Event()
    handled: list[str] = []

    @dispatcher.on("message")
    async def slow(event: Event) -> None:
        await release.wait()
        handled.append(event.event_id)

    delivery = build_delivery()
    result = await receiver.handle(delivery.body, delivery.headers)
    assert result.status == 200
    assert handled == []  # the response did not wait for the handler
    worker = make_worker(storage, dispatcher, clock)
    await worker.run_once()
    release.set()
    await worker.drain(2)
    assert handled == [delivery.event_id]
    # a redelivery of the same event is absorbed by the receiver and the dispatcher
    assert (await receiver.handle(delivery.body, delivery.headers)).action == "duplicate"
    await dispatcher.aclose()


async def test_poison_items_without_a_hook_are_still_acked(
    storage: MemoryStorage, dispatcher: EventDispatcher, clock: FakeClock
) -> None:
    await storage.queue.put(SAMPLE_BOT_ID, b"not json")
    worker = make_worker(storage, dispatcher, clock)
    assert await worker.run_once() == 1
    assert await storage.queue.size(SAMPLE_BOT_ID) == 0
    await dispatcher.aclose()


async def test_the_loop_does_not_start_when_stop_was_already_requested(
    storage: MemoryStorage, dispatcher: EventDispatcher, clock: FakeClock
) -> None:
    worker = make_worker(storage, dispatcher, clock)
    worker._stop_requested = True
    await worker._loop()
    assert clock.sleeps == []
    await dispatcher.aclose()


async def test_any_sink_with_submit_works_without_start_or_wait_idle(
    storage: MemoryStorage, clock: FakeClock
) -> None:
    """The worker only needs ``submit(event, ack=...)``; ``start`` / ``wait_idle`` are optional."""
    seen: list[str] = []

    class MinimalSink:
        durable = False

        async def submit(self, event: Event, *, ack=None):  # type: ignore[no-untyped-def]
            seen.append(event.event_id)
            if ack is not None:
                ack.done()
            return "accepted"

    await put_event(storage, "min-1")
    worker = WebhookWorker(storage.queue, SAMPLE_BOT_ID, MinimalSink(), clock=clock)  # type: ignore[arg-type]
    await worker.start()
    await worker.stop(1)
    await worker.run_once()
    assert await worker.drain(1)
    assert seen == ["min-1"]
    assert await storage.queue.size(SAMPLE_BOT_ID) == 0
