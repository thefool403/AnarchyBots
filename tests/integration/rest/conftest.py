"""Integration fixtures: the REST clients against the stateful in-process ``FakeAnarchyServer``."""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

import pytest

from AnarchyBots import AnarchyClient, AsyncAnarchyClient
from AnarchyBots.config import ClientConfig, RateLimitConfig
from AnarchyBots.testing import FakeAnarchyServer, FakeClock

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Callable

    from AnarchyBots.testing import FakeBot, FakeThread, FakeUser
    from AnarchyBots.testing.core import FakeAnarchyCore  # noqa: F401


@dataclass
class World:
    """A fake server with one developer bot in one chat, plus a person to talk to it."""

    clock: FakeClock
    server: FakeAnarchyServer
    bot: FakeBot
    thread: FakeThread
    user: FakeUser

    def client(self, flavor: str, *, bot: FakeBot | None = None, **kwargs: Any) -> Any:
        target = bot or self.bot
        config = kwargs.pop("config", None) or ClientConfig(
            rate_limit=RateLimitConfig(enabled=False)
        )
        common: dict[str, Any] = {
            "token": target.token,
            "config": config,
            "clock": self.clock,
            **kwargs,
        }
        if flavor == "async":
            return AsyncAnarchyClient(httpx_transport=self.server.async_transport(), **common)
        return AnarchyClient(httpx_transport=self.server.sync_transport(), **common)


@pytest.fixture
def world() -> World:
    clock = FakeClock()
    server = FakeAnarchyServer(seed=7, clock=clock, long_poll_scale=0.01)
    bot = server.create_bot(name="DJ")
    thread = server.add_thread(title="General")
    server.add_bot_to_thread(bot, thread)
    user = server.create_user("Ana", role=101, level=7)
    return World(clock, server, bot, thread, user)


@pytest.fixture(params=["async", "sync"])
def flavor(request: pytest.FixtureRequest) -> str:
    return str(request.param)


@pytest.fixture
async def bot(world: World, flavor: str) -> AsyncIterator[Any]:
    """The client wrapped so that calls can be awaited uniformly (see ``call``)."""
    client = world.client(flavor)
    try:
        yield client
    finally:
        if flavor == "async":
            await client.aclose()
        else:
            client.close()


@pytest.fixture
def call() -> Callable[..., Any]:
    """``await call(client.messages.send, ...)`` works for both clients."""
    import inspect

    async def invoke(fn: Callable[..., Any], *args: Any, **kwargs: Any) -> Any:
        result = fn(*args, **kwargs)
        if inspect.isawaitable(result):
            result = await result
        return result

    return invoke
