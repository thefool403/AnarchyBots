"""``SystemClock`` and the deterministic ``FakeClock``."""

from __future__ import annotations

import asyncio
import contextlib
import threading
import time

import pytest

from AnarchyBots.testing.clock import FakeClock
from AnarchyBots.utils.clock import Clock, SystemClock


# --------------------------------------------------------------------------- SystemClock
def test_system_clock_satisfies_the_protocol() -> None:
    clock = SystemClock()
    assert isinstance(clock, Clock)
    assert isinstance(FakeClock(), Clock)
    assert repr(clock) == "SystemClock()"


def test_system_clock_time_sources() -> None:
    clock = SystemClock()
    a, b = clock.monotonic(), clock.monotonic()
    assert b >= a
    assert abs(clock.time() - time.time()) < 1.0


async def test_system_clock_async_sleep() -> None:
    clock = SystemClock()
    start = clock.monotonic()
    await clock.sleep(0.02)
    assert clock.monotonic() - start >= 0.01
    await clock.sleep(-5)  # negative is clamped, never raises


def test_system_clock_sync_sleep() -> None:
    clock = SystemClock()
    start = clock.monotonic()
    clock.sleep_sync(0.02)
    assert clock.monotonic() - start >= 0.01
    clock.sleep_sync(0)
    clock.sleep_sync(-1)


# ------------------------------------------------------------------ FakeClock: auto-advance
async def test_fake_clock_auto_advance_records_and_moves_time() -> None:
    clock = FakeClock(start=10.0)
    assert clock.monotonic() == 10.0
    await clock.sleep(2.5)
    clock.sleep_sync(0.5)
    assert clock.monotonic() == 13.0
    assert clock.sleeps == [2.5, 0.5]
    assert clock.total_slept == 3.0
    await clock.sleep(-1)
    assert clock.sleeps[-1] == 0.0


def test_fake_clock_wall_time_tracks_monotonic() -> None:
    clock = FakeClock(start=5.0, wall_start=1_000.0)
    assert clock.time() == 1_000.0
    clock.advance(30)
    assert clock.time() == 1_030.0
    assert clock.monotonic() == 35.0
    clock.set_wall_time(2_000.0)
    assert clock.time() == 2_000.0
    assert clock.monotonic() == 35.0


def test_fake_clock_cannot_go_backwards() -> None:
    with pytest.raises(ValueError, match="backwards"):
        FakeClock().advance(-1)


def test_fake_clock_repr() -> None:
    assert "FakeClock" in repr(FakeClock())


# --------------------------------------------------------------------------- FakeClock: manual mode
async def test_manual_mode_sleepers_wait_for_advance() -> None:
    clock = FakeClock(auto_advance=False)
    done: list[str] = []

    async def sleeper(name: str, delay: float) -> None:
        await clock.sleep(delay)
        done.append(name)

    tasks = [asyncio.create_task(sleeper("a", 1)), asyncio.create_task(sleeper("b", 5))]
    await asyncio.sleep(0.01)
    assert clock.pending_sleepers == 2
    assert done == []
    clock.advance(1)
    await asyncio.sleep(0.01)
    assert done == ["a"]
    assert clock.pending_sleepers == 1
    clock.advance(4)
    await asyncio.gather(*tasks)
    assert done == ["a", "b"]
    assert clock.pending_sleepers == 0


async def test_manual_mode_zero_sleep_returns_immediately() -> None:
    clock = FakeClock(auto_advance=False)
    await asyncio.wait_for(clock.sleep(0), timeout=30)
    assert clock.pending_sleepers == 0


async def test_manual_mode_cancellation_removes_the_waiter() -> None:
    clock = FakeClock(auto_advance=False)
    task = asyncio.create_task(clock.sleep(10))
    await asyncio.sleep(0.01)
    assert clock.pending_sleepers == 1
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert clock.pending_sleepers == 0
    clock.advance(20)  # nothing left to wake, must not raise


def test_manual_mode_blocks_threads_until_advance() -> None:
    clock = FakeClock(auto_advance=False)
    finished = threading.Event()

    def worker() -> None:
        clock.sleep_sync(3)
        finished.set()

    thread = threading.Thread(target=worker, daemon=True)
    thread.start()
    deadline = time.monotonic() + 2
    while clock.pending_sleepers == 0 and time.monotonic() < deadline:
        time.sleep(0.001)
    assert clock.pending_sleepers == 1
    assert not finished.is_set()
    clock.advance(3)
    assert finished.wait(2)
    thread.join(2)
    assert clock.pending_sleepers == 0


def test_manual_mode_zero_sync_sleep_does_not_block() -> None:
    clock = FakeClock(auto_advance=False)
    clock.sleep_sync(0)
    assert clock.sleeps == [0.0]


async def test_manual_mode_wakes_async_sleepers_from_another_thread() -> None:
    clock = FakeClock(auto_advance=False)
    task = asyncio.create_task(clock.sleep(1))
    await asyncio.sleep(0.01)
    threading.Thread(target=clock.advance, args=(1,)).start()
    await asyncio.wait_for(task, timeout=30)


async def test_switching_to_auto_advance_wakes_pending_async_sleepers() -> None:
    clock = FakeClock(auto_advance=False)
    task = asyncio.create_task(clock.sleep(5))
    await asyncio.sleep(0.01)
    clock.auto_advance = True
    await clock.sleep(10)  # advances virtual time past the pending deadline
    await asyncio.wait_for(task, timeout=30)
    assert clock.pending_sleepers == 0


def test_switching_to_auto_advance_wakes_pending_threads() -> None:
    clock = FakeClock(auto_advance=False)
    finished = threading.Event()
    thread = threading.Thread(target=lambda: (clock.sleep_sync(5), finished.set()), daemon=True)
    thread.start()
    deadline = time.monotonic() + 2
    while clock.pending_sleepers == 0 and time.monotonic() < deadline:
        time.sleep(0.001)
    clock.auto_advance = True
    clock.sleep_sync(10)
    assert finished.wait(2)
    thread.join(2)


async def test_cancelled_sleeper_does_not_break_a_concurrent_advance() -> None:
    clock = FakeClock(auto_advance=False)
    task = asyncio.create_task(clock.sleep(1))
    await asyncio.sleep(0.01)
    clock.advance(1)  # schedules the wake-up on the loop...
    task.cancel()  # ...but the sleeper is cancelled before it runs
    with contextlib.suppress(asyncio.CancelledError):
        await task
    await asyncio.sleep(0.01)
    assert clock.pending_sleepers == 0
