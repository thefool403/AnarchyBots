"""Provider-agnostic playback queue and runner."""

from __future__ import annotations

import asyncio
from typing import Any

import pytest

from AnarchyBots.live import (
    Playback,
    PlaybackQueue,
    PlaybackResult,
    PlaylistFullError,
    PlaylistRunner,
    QueueItem,
)


async def settle(times: int = 30) -> None:
    for _ in range(times):
        await asyncio.sleep(0)


class FakeController:
    """Plays 'sources' until the test finishes them; implements PlaybackController."""

    def __init__(self) -> None:
        self.played: list[Any] = []
        self.stops = 0
        self._current: tuple[Any, asyncio.Future[PlaybackResult]] | None = None

    async def play(self, source: Any) -> Playback:
        future: asyncio.Future[PlaybackResult] = asyncio.get_running_loop().create_future()
        self._current = (source, future)
        self.played.append(source)
        return Playback(future)

    async def stop_playback(self) -> None:
        self.stops += 1
        if self._current is not None and not self._current[1].done():
            self._current[1].set_result(PlaybackResult(completed=False, stopped=True))

    def finish(self, *, error: BaseException | None = None) -> None:
        assert self._current is not None
        self._current[1].set_result(PlaybackResult(completed=error is None, error=error))


def item(name: str) -> QueueItem:
    return QueueItem(open=lambda: name, title=name)


# ----------------------------------------------------------------------------------------- queue
def test_queue_is_bounded_fifo() -> None:
    queue = PlaybackQueue(max_size=2)
    assert queue.enqueue(item("a")) == 1
    assert queue.enqueue(item("b")) == 2
    with pytest.raises(PlaylistFullError, match="2 items"):
        queue.enqueue(item("c"))
    assert len(queue) == 2
    assert [i.title for i in queue.items] == ["a", "b"]
    first = queue.pop_next()
    assert first is not None
    assert first.title == "a"
    assert queue.max_size == 2
    assert queue.pop_next() is not None
    assert queue.pop_next() is None


def test_queue_remove_clear_and_validation() -> None:
    queue = PlaybackQueue()
    a, b = item("a"), item("b")
    queue.enqueue(a)
    queue.enqueue(b)
    assert queue.remove(a.item_id) is True
    assert queue.remove(a.item_id) is False
    assert queue.clear() == 1
    assert len(queue) == 0
    with pytest.raises(ValueError, match="max_size"):
        PlaybackQueue(max_size=0)
    with pytest.raises(ValueError, match="loop mode"):
        queue.loop = "forever"  # type: ignore[assignment]
    queue.loop = "queue"
    assert queue.loop == "queue"
    assert item("x").item_id != item("x").item_id


@pytest.mark.parametrize(
    ("mode", "completed", "failed", "expected"),
    [
        ("off", True, False, ["y"]),
        ("track", True, False, ["x", "y"]),  # repeat what finished, before the rest
        ("track", False, False, ["y"]),  # a skip moves on
        ("track", True, True, ["y"]),  # a failure never repeats
        ("queue", True, False, ["y", "x"]),  # cycle to the back
        ("queue", False, False, ["y", "x"]),  # skipped items still cycle
        ("queue", True, True, ["y"]),
    ],
)
def test_requeue_rules(mode: str, completed: bool, failed: bool, expected: list[str]) -> None:
    queue = PlaybackQueue(loop=mode)  # type: ignore[arg-type]
    queue.enqueue(item("y"))
    queue.requeue_after(item("x"), completed=completed, failed=failed)
    assert [i.title for i in queue.items] == expected


def test_queue_loop_does_not_overflow_the_bound() -> None:
    queue = PlaybackQueue(max_size=1, loop="queue")
    queue.enqueue(item("y"))
    queue.requeue_after(item("x"), completed=True)
    assert len(queue) == 1


async def test_wait_for_item_blocks_until_enqueue() -> None:
    queue = PlaybackQueue()
    waiter = asyncio.create_task(queue.wait_for_item())
    await settle(5)
    assert not waiter.done()
    queue.enqueue(item("late"))
    assert (await asyncio.wait_for(waiter, 30)).title == "late"


# ---------------------------------------------------------------------------------------- runner
async def test_runner_plays_in_order_and_reports() -> None:
    queue, controller = PlaybackQueue(), FakeController()
    events: list[tuple[str, str]] = []
    runner = PlaylistRunner(
        queue,
        controller,
        on_start=lambda i: events.append(("start", i.title or "")),
        on_end=lambda i, r: events.append(("end", f"{i.title}:{r.completed}")),
        on_empty=lambda: events.append(("empty", "")),
    )
    queue.enqueue(item("a"))
    queue.enqueue(item("b"))
    runner.start()
    runner.start()  # idempotent
    assert runner.running
    await settle()
    assert controller.played == ["a"]
    assert runner.current is not None
    assert runner.current.title == "a"
    controller.finish()
    await settle()
    assert controller.played == ["a", "b"]
    controller.finish()
    await settle()
    assert events == [
        ("start", "a"),
        ("end", "a:True"),
        ("start", "b"),
        ("end", "b:True"),
        ("empty", ""),
    ]
    assert runner.current is None
    await runner.stop()
    await runner.stop()
    assert not runner.running


async def test_skip_moves_to_the_next_item() -> None:
    queue, controller = PlaybackQueue(), FakeController()
    runner = PlaylistRunner(queue, controller)
    queue.enqueue(item("a"))
    queue.enqueue(item("b"))
    runner.start()
    await settle()
    await runner.skip()
    await settle()
    assert controller.played == ["a", "b"]
    await runner.stop()


async def test_clear_can_also_stop_the_current_track() -> None:
    queue, controller = PlaybackQueue(), FakeController()
    runner = PlaylistRunner(queue, controller)
    for name in "abc":
        queue.enqueue(item(name))
    runner.start()
    await settle()
    assert await runner.clear() == 2
    assert controller.stops == 0
    queue.enqueue(item("d"))
    assert await runner.clear(stop_current=True) == 1
    assert controller.stops == 1
    await settle()
    await runner.stop()
    assert controller.played == ["a"]


async def test_failures_are_reported_and_the_runner_continues() -> None:
    queue, controller = PlaybackQueue(), FakeController()
    errors: list[tuple[str, str]] = []

    def broken() -> Any:
        raise OSError("disk gone")

    async def opens_async() -> str:
        return "b"

    runner = PlaylistRunner(
        queue, controller, on_error=lambda i, e: errors.append((i.title or "", type(e).__name__))
    )
    queue.enqueue(QueueItem(open=broken, title="bad"))
    queue.enqueue(QueueItem(open=opens_async, title="b"))  # an async opener is awaited
    runner.start()
    await settle()
    assert controller.played == ["b"]
    controller.finish(error=RuntimeError("decoder"))
    await settle()
    assert errors == [("bad", "OSError"), ("b", "RuntimeError")]
    await runner.stop()


async def test_track_loop_repeats_until_skipped_and_never_repeats_failures() -> None:
    queue, controller = PlaybackQueue(loop="track"), FakeController()
    runner = PlaylistRunner(queue, controller)
    queue.enqueue(item("a"))
    runner.start()
    for _ in range(3):
        await settle()
        controller.finish()
    await settle()
    assert controller.played == ["a", "a", "a", "a"]
    await runner.skip()  # skipping breaks the loop
    await settle()
    assert controller.played == ["a", "a", "a", "a"]
    assert len(queue) == 0
    await runner.stop()

    queue2, controller2 = PlaybackQueue(loop="track"), FakeController()
    runner2 = PlaylistRunner(queue2, controller2)
    queue2.enqueue(item("bad"))
    runner2.start()
    await settle()
    controller2.finish(error=RuntimeError("boom"))
    await settle()
    assert controller2.played == ["bad"]  # not retried forever
    await runner2.stop()


async def test_queue_loop_cycles() -> None:
    queue, controller = PlaybackQueue(loop="queue"), FakeController()
    runner = PlaylistRunner(queue, controller)
    queue.enqueue(item("a"))
    queue.enqueue(item("b"))
    runner.start()
    for _ in range(4):
        await settle()
        controller.finish()
    await settle()
    assert controller.played == ["a", "b", "a", "b", "a"]
    await runner.stop()


async def test_callback_errors_are_logged_not_raised(caplog: pytest.LogCaptureFixture) -> None:
    queue, controller = PlaybackQueue(), FakeController()

    def explode(*_: object) -> None:
        raise RuntimeError("callback bug")

    runner = PlaylistRunner(queue, controller, on_start=explode, on_end=explode, on_empty=explode)
    queue.enqueue(item("a"))
    with caplog.at_level("WARNING", logger="AnarchyBots.live.playlist"):
        runner.start()
        await settle()
        controller.finish()
        await settle()
    assert "playlist callback failed" in caplog.text
    assert runner.running
    await runner.stop()


async def test_stop_while_waiting_for_an_item_does_not_hang() -> None:
    runner = PlaylistRunner(PlaybackQueue(), FakeController())
    runner.start()
    await settle(5)
    await asyncio.wait_for(runner.stop(), 1)
