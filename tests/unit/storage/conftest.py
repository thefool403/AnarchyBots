"""Fixtures for the storage tests: one ``storage`` fixture parametrised over every backend."""

from __future__ import annotations

import contextlib
import os
import time
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

import fakeredis
import fakeredis.aioredis
import pytest

from AnarchyBots.storage import MemoryStorage, SqliteStorage, Storage
from AnarchyBots.storage.redis import RedisStorage
from AnarchyBots.testing.clock import FakeClock

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator
    from pathlib import Path

REAL_REDIS_URL = os.environ.get(
    "ANARCHY_TEST_REDIS_URL"
)  # a throw-away real server: the same contract runs on it
BACKENDS = ("memory", "sqlite", "redis", *(("real-redis",) if REAL_REDIS_URL else ()))


@dataclass
class Env:
    """A storage plus the knobs tests need to move time on every backend."""

    storage: Storage
    clock: FakeClock
    kind: str
    # builds another Storage instance sharing the same underlying resource (file / server)
    reopen: Callable[..., Storage]

    def advance(self, seconds: float) -> None:
        """Move time forward.

        Memory/SQLite/queue logic follow the fake clock. Redis dedup/lease/state TTLs are
        enforced by the (fake) server, so those also need real time to pass; keep the
        durations used with ``advance`` tiny (<= 0.05 s) in tests.
        """
        self.clock.advance(seconds)
        if self.kind in {"redis", "real-redis"}:
            time.sleep(seconds)


@pytest.fixture
def clock() -> FakeClock:
    return FakeClock()


@pytest.fixture(params=BACKENDS)
def env(request: pytest.FixtureRequest, clock: FakeClock, tmp_path: Path) -> Iterator[Env]:
    kind: str = request.param
    opened: list[Storage] = []
    real_async_clients: list[Any] = []

    if kind == "memory":
        # memory has no shared resource: "reopen" yields a brand-new, empty instance
        def make(**kw: object) -> Storage:
            return MemoryStorage(clock=clock, **kw)  # type: ignore[arg-type]

    elif kind == "sqlite":
        db_path = tmp_path / "anarchy.sqlite"

        def make(**kw: object) -> Storage:
            return SqliteStorage(db_path, clock=clock, **kw)  # type: ignore[arg-type]

    elif kind == "real-redis":
        import redis
        import redis.asyncio

        assert REAL_REDIS_URL
        flusher = redis.Redis.from_url(REAL_REDIS_URL)
        flusher.flushdb()
        flusher.close()

        def make(**kw: object) -> Storage:
            async_client = redis.asyncio.Redis.from_url(REAL_REDIS_URL)
            real_async_clients.append(async_client)
            return RedisStorage(
                client=redis.Redis.from_url(REAL_REDIS_URL),
                async_client=async_client,
                clock=clock,
                **kw,  # type: ignore[arg-type]
            )

    else:
        server = fakeredis.FakeServer()

        def make(**kw: object) -> Storage:
            return RedisStorage(
                client=fakeredis.FakeRedis(server=server),
                async_client=fakeredis.aioredis.FakeRedis(server=server),
                clock=clock,
                **kw,  # type: ignore[arg-type]
            )

    def reopen(**kw: object) -> Storage:
        st = make(**kw)
        opened.append(st)
        return st

    primary = reopen()
    try:
        yield Env(primary, clock, kind, reopen)
    finally:
        for st in opened:
            st.close()
        for (
            async_client
        ) in real_async_clients:  # connections made inside the (already closed) test loops
            for conn in [
                *async_client.connection_pool._in_use_connections,
                *async_client.connection_pool._available_connections,
            ]:
                transport = getattr(getattr(conn, "_writer", None), "transport", None)
                if transport is not None:
                    with contextlib.suppress(
                        RuntimeError
                    ):  # the loop of that test is already closed
                        transport.abort()
                    conn._writer = conn._reader = None  # nothing left for __del__ to warn about


@pytest.fixture
def bot_a() -> str:
    return "6f1c2b9e-3d4a-4e5f-8a7b-1c2d3e4f5a6b"


@pytest.fixture
def bot_b() -> str:
    return "0a1b2c3d-4e5f-4a6b-8c7d-9e0f1a2b3c4d"
