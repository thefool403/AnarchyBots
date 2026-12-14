"""Less common EventPoller paths: async callbacks, stop fallbacks, threads, stream lease loss."""

# ruff: noqa: PT018, ASYNC109

from __future__ import annotations

import asyncio
import contextlib
import random
import threading
from typing import TYPE_CHECKING, Any

import pytest

import AnarchyBots.events.poller as poller_module
from AnarchyBots.config import EventConfig
from AnarchyBots.events import (
    AckHandle,
    Event,
    EventDispatcher,
    EventPage,
    EventPoller,
    MissedEvents,
    PollerError,
    PollerLeaseLostError,
    QueueSink,
)
from AnarchyBots.exceptions import ClosedClientError, ConfigurationError, InvalidCursorError
from AnarchyBots.storage import MemoryStorage
from AnarchyBots.testing.clock import FakeClock

if TYPE_CHECKING:
    from collections.abc import Callable, Sequence

BOT = "6f1c2b9e-3d4a-4e5f-8a7b-1c2d3e4f5a6b"


def page(events: Sequence[Event], cursor: str, *, missed: bool = False) -> EventPage:
    return EventPage(events=list(events), cursor=cursor, missed=missed)


class Source:
    def __init__(self, script: Sequence[Any]) -> None:
        self.script = list(script)
        self.exhausted = asyncio.Event()

    async def fetch(
        self, after: str | None, wait: int, limit: int, types: Sequence[str]
    ) -> EventPage:
        if not self.script:
            self.exhausted.set()
            await asyncio.Event().wait()
        item = self.script.pop(0)
        if isinstance(item, BaseException):
            raise item
        return item  # type: ignore[no-any-return]


def make(source: Any, sink: Any, **kw: Any) -> EventPoller:
    return EventPoller(
        source,
        kw.pop("config", EventConfig()),
        bot_id=BOT,
        sink=sink,
        clock=FakeClock(),
        rng=random.Random(5),
        **kw,
    )


async def until(predicate: Callable[[], bool], timeout: float = 30.0) -> None:
    deadline = asyncio.get_running_loop().time() + timeout
    while not predicate():
        if asyncio.get_running_loop().time() > deadline:
            raise AssertionError("condition not reached in time")
        await asyncio.sleep(0.001)


async def test_async_callbacks_are_awaited(events: Any) -> None:
    got: list[Any] = []

    async def on_missed(info: MissedEvents) -> None:
        got.append(("missed", info.new_cursor))

    async def on_error(err: PollerError) -> None:
        got.append(("error", err.kind))

    async def on_reset(old: str | None) -> None:
        got.append(("reset", old))

    source = Source([InvalidCursorError("x"), page([], "4", missed=True)])
    poller = make(
        source,
        EventDispatcher(EventConfig()),
        on_missed=on_missed,
        on_error=on_error,
        on_invalid_cursor=on_reset,
        initial_after="9",
    )
    poller.start()
    await asyncio.wait_for(source.exhausted.wait(), 2)
    await poller.stop()
    assert ("reset", "9") in got and ("missed", "4") in got and ("error", "reset_cursor") in got


async def test_stop_falls_back_to_cancelling_a_worker_that_will_not_finish(
    monkeypatch: pytest.MonkeyPatch, events: Any
) -> None:
    monkeypatch.setattr(poller_module, "_STOP_GRACE", 0.01)

    class StuckSink:
        durable = False

        async def submit(self, event: Event, *, ack: AckHandle | None = None) -> str:
            return "accepted"

        async def wait_idle(self, timeout: float | None) -> bool:
            await asyncio.Event().wait()  # ignores its timeout: a misbehaving sink
            return True

    source = Source([])
    poller = make(source, StuckSink())
    poller.start()
    await asyncio.wait_for(source.exhausted.wait(), 2)
    await asyncio.wait_for(poller.stop(timeout=0.01), 30)
    assert not poller.running


async def test_stop_cancelled_while_waiting_cancels_the_worker(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class StuckSink:
        durable = False

        async def submit(self, event: Event, *, ack: AckHandle | None = None) -> str:
            return "accepted"

        async def wait_idle(self, timeout: float | None) -> bool:
            await asyncio.Event().wait()
            return True

    source = Source([])
    poller = make(source, StuckSink())
    task = poller.start()
    await asyncio.wait_for(source.exhausted.wait(), 2)
    stopper = asyncio.create_task(poller.stop(timeout=30))
    await asyncio.sleep(0.02)
    stopper.cancel()
    with pytest.raises(asyncio.CancelledError):
        await stopper
    await asyncio.wait_for(asyncio.gather(task, return_exceptions=True), 2)
    assert task.done()


async def test_acknowledgements_from_other_threads_wake_the_committer(events: Any) -> None:
    storage = MemoryStorage()
    done_in_thread = threading.Event()

    class ThreadedSink:
        durable = False

        async def submit(self, event: Event, *, ack: AckHandle | None = None) -> str:
            def work() -> None:
                assert ack is not None
                ack.done()
                done_in_thread.set()

            threading.Thread(target=work).start()
            return "accepted"

    source = Source([page([events.message()], "6")])
    poller = make(source, ThreadedSink(), cursor_store=storage.cursors)
    poller.start()
    await until(lambda: poller.stats().committed_cursor == "6")
    # The worker thread sets the flag only AFTER ack.done() returned, and ack.done() is what lets the loop
    # commit the cursor: observing the commit does not yet mean the flag is set (SA-16). Wait for it.
    assert await asyncio.to_thread(done_in_thread.wait, 30)
    await poller.stop()


async def test_a_stopped_dispatcher_is_a_terminal_error(events: Any) -> None:
    dispatcher = EventDispatcher(EventConfig())
    await dispatcher.stop()
    source = Source([page([events.message()], "1")])
    poller = make(source, dispatcher)
    with pytest.raises(ClosedClientError):
        await poller.run()


async def test_failure_to_delete_the_stale_cursor_is_not_fatal(events: Any) -> None:
    class Store:
        async def get(self, bot_id: str) -> str | None:
            return "5"

        async def set(self, bot_id: str, cursor: str) -> None:
            return None

        async def delete(self, bot_id: str) -> None:
            raise OSError("read-only disk")

    source = Source([InvalidCursorError("ahead"), page([], "1")])
    poller = make(source, EventDispatcher(EventConfig()), cursor_store=Store())
    poller.start()
    await asyncio.wait_for(source.exhausted.wait(), 2)
    await poller.stop()
    assert poller.stats().cursor_resets == 1


async def test_stream_reports_persist_failures_but_keeps_going(events: Any) -> None:
    errors: list[PollerError] = []

    class Store:
        async def get(self, bot_id: str) -> str | None:
            return None

        async def set(self, bot_id: str, cursor: str) -> None:
            raise OSError("disk full")

        async def delete(self, bot_id: str) -> None:
            return None

    source = Source([page([events.message()], "1"), page([events.message()], "2")])
    poller = EventPoller(
        source,
        EventConfig(),
        bot_id=BOT,
        cursor_store=Store(),
        clock=FakeClock(),
        on_error=errors.append,
    )
    seen = 0
    async for _ in poller.stream():
        seen += 1
        if seen == 2:
            break
    assert [e.kind for e in errors] == ["commit"]
    assert poller.stats().commit_failures >= 1


async def test_stream_stops_with_the_lease_error(events: Any) -> None:
    class DyingLease:
        async def acquire_lease(self, bot_id: str, name: str, *, owner: str, ttl: float) -> bool:
            return True

        async def renew_lease(self, bot_id: str, name: str, *, owner: str, ttl: float) -> bool:
            return False

        async def release_lease(self, bot_id: str, name: str, *, owner: str) -> bool:
            return True

    poller = EventPoller(
        Source([]), EventConfig(), bot_id=BOT, clock=FakeClock(), lease_store=DyingLease()
    )
    with pytest.raises(PollerLeaseLostError):
        async for _ in poller.stream():
            pass


async def test_stream_with_a_held_lease_releases_it(events: Any) -> None:
    storage = MemoryStorage()
    source = Source([page([events.message()], "1")])
    poller = EventPoller(
        source, EventConfig(), bot_id=BOT, clock=FakeClock(), lease_store=storage.state
    )
    async with contextlib.aclosing(poller.stream()) as events_stream:
        async for _ in events_stream:
            assert await storage.state.lease_owner(BOT, "events-poller") is not None
            break
    assert await storage.state.lease_owner(BOT, "events-poller") is None


async def test_internal_guards_report_a_misused_poller() -> None:
    poller = EventPoller(Source([]), EventConfig(), bot_id=BOT)
    with pytest.raises(ConfigurationError):
        poller._require_sink()
    with pytest.raises(ClosedClientError):
        poller._require_poll()


async def test_queue_sink_refuses_events_of_other_bots(events: Any) -> None:
    storage = MemoryStorage()
    sink = QueueSink(storage.queue, BOT)
    from AnarchyBots.events import AckTracker

    foreign = events.message(bot_id="99999999-9999-4999-8999-999999999999")
    (handle,) = AckTracker().open("c", 1)
    assert await sink.submit(foreign, ack=handle) == "foreign"
    assert handle.state == "done"
    assert await storage.queue.size(BOT) == 0  # never stored under the wrong namespace
    assert await sink.submit(foreign) == "foreign"  # no ack handle: fine too
    mine = events.message()
    assert await sink.submit(mine) == "accepted"
    assert await storage.queue.size(BOT) == 1
    assert QueueSink.durable is True
