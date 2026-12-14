"""Injectable clock so all timing code is deterministic under test.

Local timing (rate limiting, retry back-off, timeouts) uses the **monotonic** clock; the wall clock
(:meth:`Clock.time`) is only for comparing against server-issued timestamps (webhook freshness).
"""

from __future__ import annotations

import asyncio
import time
from typing import Protocol, runtime_checkable

__all__ = ["Clock", "SystemClock"]


@runtime_checkable
class Clock(Protocol):
    """Time source used throughout the SDK."""

    def monotonic(self) -> float:
        """Monotonic seconds (for durations / deadlines)."""
        ...

    def time(self) -> float:
        """Wall-clock seconds since the epoch (for server timestamps only)."""
        ...

    async def sleep(self, delay: float) -> None:
        """Asynchronously wait ``delay`` seconds (cancellation-safe)."""
        ...

    def sleep_sync(self, delay: float) -> None:
        """Block the calling thread for ``delay`` seconds."""
        ...


class SystemClock:
    """The real clock."""

    __slots__ = ()

    def monotonic(self) -> float:
        return time.monotonic()

    def time(self) -> float:
        return time.time()

    async def sleep(self, delay: float) -> None:
        await asyncio.sleep(max(delay, 0.0))

    def sleep_sync(self, delay: float) -> None:
        if delay > 0:
            time.sleep(delay)

    def __repr__(self) -> str:
        return "SystemClock()"
