"""A deterministic :class:`~AnarchyBots.utils.clock.Clock` for tests.

* ``auto_advance=True`` (default): ``sleep(d)`` records ``d`` in :attr:`FakeClock.sleeps`,
  advances virtual time by ``d`` immediately and only yields to the event loop -- tests that
  would otherwise wait seconds finish instantly and can assert on the exact delays requested.
* ``auto_advance=False``: sleepers really wait until :meth:`FakeClock.advance` moves virtual
  time past their deadline. Works for both ``await sleep()`` and thread-blocking
  ``sleep_sync()``.
"""

from __future__ import annotations

import asyncio
import threading
from dataclasses import dataclass, field

__all__ = ["FakeClock"]


@dataclass(eq=False)
class _Waiter:
    deadline: float
    loop: asyncio.AbstractEventLoop | None = None
    future: asyncio.Future[None] | None = None
    event: threading.Event | None = None
    done: bool = field(default=False)

    def wake(self) -> None:
        self.done = True
        if self.event is not None:
            self.event.set()
        if self.future is not None and self.loop is not None:
            future = self.future

            def _set() -> None:
                if not future.done():
                    future.set_result(None)

            self.loop.call_soon_threadsafe(_set)


class FakeClock:
    """Virtual monotonic + wall clock. Thread-safe."""

    def __init__(
        self, start: float = 0.0, *, auto_advance: bool = True, wall_start: float = 1_800_000_000.0
    ) -> None:
        self._now = float(start)
        self._wall_offset = float(wall_start) - float(start)
        self.auto_advance = auto_advance
        self.sleeps: list[float] = []
        self._lock = threading.Lock()
        self._waiters: list[_Waiter] = []

    # ------------------------------------------------------------------ Clock protocol
    def monotonic(self) -> float:
        with self._lock:
            return self._now

    def time(self) -> float:
        with self._lock:
            return self._now + self._wall_offset

    async def sleep(self, delay: float) -> None:
        delay = max(float(delay), 0.0)
        with self._lock:
            self.sleeps.append(delay)
            if self.auto_advance:
                self._now += delay
                woken = self._collect_due_locked()
                waiter = None
            else:
                loop = asyncio.get_running_loop()
                waiter = _Waiter(deadline=self._now + delay, loop=loop, future=loop.create_future())
                if delay == 0.0:
                    waiter.done = True
                else:
                    self._waiters.append(waiter)
                woken = []
        for w in woken:
            w.wake()
        if waiter is None or waiter.done:
            await asyncio.sleep(0)
            return
        assert waiter.future is not None
        try:
            await waiter.future
        finally:
            with self._lock:
                if waiter in self._waiters:
                    self._waiters.remove(waiter)

    def sleep_sync(self, delay: float) -> None:
        delay = max(float(delay), 0.0)
        with self._lock:
            self.sleeps.append(delay)
            if self.auto_advance:
                self._now += delay
                woken = self._collect_due_locked()
                waiter = None
            else:
                waiter = _Waiter(deadline=self._now + delay, event=threading.Event())
                if delay == 0.0:
                    waiter.done = True
                else:
                    self._waiters.append(waiter)
                woken = []
        for w in woken:
            w.wake()
        if waiter is None or waiter.done:
            return
        assert waiter.event is not None
        try:
            waiter.event.wait()
        finally:
            with self._lock:
                if waiter in self._waiters:
                    self._waiters.remove(waiter)

    # ------------------------------------------------------------------ test controls
    def advance(self, seconds: float) -> None:
        """Move virtual time forward and wake every sleeper whose deadline has passed."""
        if seconds < 0:
            raise ValueError("cannot move a monotonic clock backwards")
        with self._lock:
            self._now += float(seconds)
            woken = self._collect_due_locked()
        for w in woken:
            w.wake()

    def set_wall_time(self, epoch_seconds: float) -> None:
        """Set the wall clock (``time()``) without touching the monotonic clock."""
        with self._lock:
            self._wall_offset = float(epoch_seconds) - self._now

    @property
    def pending_sleepers(self) -> int:
        """Number of sleepers currently blocked (manual mode only)."""
        with self._lock:
            return len(self._waiters)

    @property
    def total_slept(self) -> float:
        """Sum of all requested sleep durations."""
        with self._lock:
            return sum(self.sleeps)

    def _collect_due_locked(self) -> list[_Waiter]:
        due = [w for w in self._waiters if w.deadline <= self._now]
        self._waiters = [w for w in self._waiters if w.deadline > self._now]
        return due

    def __repr__(self) -> str:
        return (
            f"FakeClock(now={self._now:.3f}, auto_advance={self.auto_advance}, "
            f"sleeps={len(self.sleeps)})"
        )
