"""Small helpers shared by the fake-server modules (no SDK imports)."""

from __future__ import annotations

import json
import time
import uuid
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any, Protocol

if TYPE_CHECKING:
    import random

__all__ = ["JsonDict", "ServerClock", "SystemServerClock", "dumps_bytes", "iso", "new_uuid"]

JsonDict = dict[str, Any]


class ServerClock(Protocol):
    """The minimum the fake server needs from a clock.

    ``AnarchyBots.utils.clock.Clock`` (and ``FakeClock``) satisfy it.  ``time()`` is wall-clock
    seconds since the epoch (timestamps, TTLs); ``monotonic()`` is used for durations.
    ``sleep`` / ``sleep_sync`` are optional: when absent the server falls back to
    ``asyncio.sleep`` / ``time.sleep`` (only long polling and injected delays sleep).
    """

    def time(self) -> float: ...

    def monotonic(self) -> float: ...


class SystemServerClock:
    """Real time."""

    def time(self) -> float:
        return time.time()

    def monotonic(self) -> float:
        return time.monotonic()

    def sleep_sync(self, delay: float) -> None:
        time.sleep(delay)

    async def sleep(self, delay: float) -> None:
        import asyncio

        await asyncio.sleep(delay)


def iso(ts: float) -> str:
    """Epoch seconds -> ``2026-11-11T12:00:00.123Z`` (UTC, millisecond precision, as upstream)."""
    dt = datetime.fromtimestamp(ts, tz=UTC)
    return dt.strftime("%Y-%m-%dT%H:%M:%S.") + f"{dt.microsecond // 1000:03d}Z"


def new_uuid(rng: random.Random | None = None) -> str:
    """A random (version 4) UUID string; deterministic when ``rng`` is a seeded ``Random``."""
    if rng is None:
        return str(uuid.uuid4())
    return str(uuid.UUID(int=rng.getrandbits(128), version=4))


def dumps_bytes(obj: Any) -> bytes:
    """Compact UTF-8 JSON, the way a server would send it."""
    return json.dumps(obj, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
