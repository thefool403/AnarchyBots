"""Fixtures for the runtime tests: a FakeAnarchyServer world plus real clients wired to it."""

from __future__ import annotations

import asyncio
import contextlib
from typing import TYPE_CHECKING, Any

import pytest

from AnarchyBots import AnarchyClient, AsyncAnarchyClient
from AnarchyBots.testing import FakeAnarchyServer, FakeClock

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Callable

    from AnarchyBots.testing.world import FakeBot


class Harness:
    """A fake server with one chat, one developer bot, two people, and helpers to build clients."""

    def __init__(self, **server_kwargs: Any) -> None:
        server_kwargs.setdefault("long_poll_scale", 0.01)
        server_kwargs.setdefault("queue_starts_active", True)
        server_kwargs.setdefault("seed", 11)
        self.server = FakeAnarchyServer(**server_kwargs)
        self.bot = self.server.create_bot(name="DJ")
        self.thread = self.server.add_thread()
        self.server.add_bot_to_thread(self.bot, self.thread)
        self.ana = self.server.create_user("Ana", role=101)
        self.bob = self.server.create_user("Bob", role=None)
        self.clients: list[AsyncAnarchyClient] = []
        self.tasks: list[asyncio.Task[Any]] = []

    def client(self, bot: FakeBot | None = None, **kwargs: Any) -> AsyncAnarchyClient:
        target = bot or self.bot
        kwargs.setdefault("clock", FakeClock())
        client = AsyncAnarchyClient(
            token=target.token, httpx_transport=self.server.async_transport(), **kwargs
        )
        self.clients.append(client)
        return client

    def sync_client(self, bot: FakeBot | None = None, **kwargs: Any) -> AnarchyClient:
        target = bot or self.bot
        kwargs.setdefault("clock", FakeClock())
        return AnarchyClient(
            token=target.token, httpx_transport=self.server.sync_transport(), **kwargs
        )

    def spawn(self, coro: Any) -> asyncio.Task[Any]:
        task = asyncio.get_running_loop().create_task(coro)
        self.tasks.append(task)
        return task

    async def until(self, predicate: Callable[[], object], timeout: float = 30.0) -> None:  # noqa: ASYNC109
        """Poll ``predicate`` (real time, 5 ms) until it is truthy or fail with a clear message."""
        deadline = asyncio.get_running_loop().time() + timeout
        while not predicate():
            if asyncio.get_running_loop().time() > deadline:
                raise AssertionError(f"condition not met within {timeout:.1f}s")
            await asyncio.sleep(0.005)

    async def cancel(self, task: asyncio.Task[Any]) -> None:
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task

    def sent(self) -> list[Any]:
        return [r for r in self.server.requests if r.endpoint == "POST /threads/:threadId/messages"]

    async def close(self) -> None:
        for task in self.tasks:
            if not task.done():
                task.cancel()
        for task in self.tasks:
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await task
        for client in self.clients:
            await client.aclose()


@pytest.fixture
async def harness() -> AsyncIterator[Harness]:
    h = Harness()
    yield h
    await h.close()
