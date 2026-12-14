"""A fleet of synthetic bots on one FakeAnarchyServer, served by real clients through a MultiBotManager."""

from __future__ import annotations

import asyncio
import contextlib
from typing import TYPE_CHECKING, Any

import pytest

from AnarchyBots.multibot import ManagerConfig, MultiBotManager
from AnarchyBots.testing import FakeAnarchyServer, FakeClock

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Callable

    from AnarchyBots import AsyncAnarchyClient
    from AnarchyBots.config import ClientConfig
    from AnarchyBots.testing.world import FakeBot, FakeThread


class Fleet:
    """``n`` developer bots, one private chat each, plus group chats of 5 bots (upstream allows at most 5
    bots per chat) so a broadcast reaches everybody."""

    def __init__(self, n: int = 100, **server_kwargs: Any) -> None:
        server_kwargs.setdefault("long_poll_scale", 0.02)
        server_kwargs.setdefault("poll_interval", 0.05)
        server_kwargs.setdefault("queue_starts_active", True)
        server_kwargs.setdefault("seed", 5)
        server_kwargs.setdefault("max_recorded", 400_000)
        self.server = FakeAnarchyServer(**server_kwargs)
        self.n = n
        self.groups: list[FakeThread] = []
        self.user = self.server.create_user("Ana", role=101)
        self.bots: list[FakeBot] = []
        self.threads: list[FakeThread] = []
        for i in range(n):
            bot = self.server.create_bot(name=f"Bot {i:03d}")
            thread = self.server.add_thread(title=f"private-{i:03d}")
            self.server.add_bot_to_thread(bot, thread)
            if i % 5 == 0:
                self.groups.append(self.server.add_thread(title=f"group-{i // 5:02d}"))
            self.server.add_bot_to_thread(bot, self.groups[-1])
            self.bots.append(bot)
            self.threads.append(thread)
        # what each bot's handlers saw, per bot index
        self.received: list[list[str]] = [[] for _ in range(n)]
        self.errors: list[list[Any]] = [[] for _ in range(n)]
        self.managers: list[MultiBotManager] = []
        # ONE virtual clock for every client and the manager: clients that share a quota bucket must agree on
        # time (real clients do: they share the process monotonic clock)
        self.clock = FakeClock()

    def say_to_everybody(self, text: str) -> None:
        """One message in every group chat: each bot receives it exactly once."""
        for group in self.groups:
            self.server.say(group, self.user, text)

    def name(self, i: int) -> str:
        return f"bot-{i:03d}"

    def manager(self, **kwargs: Any) -> MultiBotManager:
        # lease=False: a shared auto-advancing FakeClock races past any lease TTL (leases are covered by the
        # dedicated cross-process test, which gives each manager its own clock)
        config = kwargs.pop("config", None) or ManagerConfig(startup_concurrency=32, lease=False)
        kwargs.setdefault("httpx_transport", self.server.async_transport())
        kwargs.setdefault("clock", self.clock)
        manager = MultiBotManager(config, **kwargs)
        self.managers.append(manager)
        return manager

    def add_bot(
        self,
        manager: MultiBotManager,
        i: int,
        *,
        handlers: bool = True,
        commands: bool = True,
        client_config: ClientConfig | None = None,
        fake_clock: bool = True,
        **client_kwargs: Any,
    ) -> AsyncAnarchyClient:
        if fake_clock:
            client_kwargs.setdefault("clock", self.clock)
        client = manager.create_client(
            self.name(i), self.bots[i].token, config=client_config, **client_kwargs
        )
        if handlers:
            received = self.received[i]

            @client.on("message")
            async def on_message(event: Any, _received: list[str] = received) -> None:
                _received.append(event.message.content)

            client.on_error(self.errors[i].append)
        if commands:

            @client.command(f"cmd{i:03d}")
            async def command(ctx: Any, _i: int = i) -> None:
                await ctx.reply(f"pong-{_i}")

        return client

    def populate(self, manager: MultiBotManager, **kwargs: Any) -> None:
        for i in range(self.n):
            self.add_bot(manager, i, **kwargs)

    def sent(self) -> list[Any]:
        return [r for r in self.server.requests if r.endpoint == "POST /threads/:threadId/messages"]

    async def until(self, predicate: Callable[[], object], timeout: float = 20.0) -> None:  # noqa: ASYNC109
        deadline = asyncio.get_running_loop().time() + timeout
        while not predicate():
            if asyncio.get_running_loop().time() > deadline:
                raise AssertionError(f"condition not met within {timeout:.1f}s")
            await asyncio.sleep(0.01)

    async def close(self) -> None:
        for manager in self.managers:
            with contextlib.suppress(Exception):
                await manager.shutdown(5.0)


@pytest.fixture
async def fleet() -> AsyncIterator[Fleet]:
    f = Fleet(100)
    yield f
    await f.close()


@pytest.fixture
async def small_fleet() -> AsyncIterator[Fleet]:
    f = Fleet(12)
    yield f
    await f.close()
