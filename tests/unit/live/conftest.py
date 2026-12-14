"""Shared fixtures of the live-room tests (no network, no LiveKit, deterministic clock)."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

import pytest

from AnarchyBots.config import LiveConfig
from AnarchyBots.events import parse_event
from AnarchyBots.live import (
    LiveRoomSession,
    MockLiveAPI,
    MockRtcAdapter,
    RoomState,
)
from AnarchyBots.testing.clock import FakeClock
from AnarchyBots.testing.factories import SAMPLE_BOT_ID, make_event

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    from AnarchyBots.events.types import Event

BOT_ID = SAMPLE_BOT_ID
THREAD = "48213"


@pytest.fixture
def clock() -> FakeClock:
    return FakeClock()


@pytest.fixture
def live_event(clock: FakeClock) -> Callable[..., Event]:
    """Build a typed ``room.*`` event stamped *now* on the fake wall clock."""

    def build(
        kind: str,
        *,
        thread_id: str = THREAD,
        bot_id: str = BOT_ID,
        age: float = 0.0,
        **overrides: Any,
    ) -> Event:
        stamp = datetime.fromtimestamp(clock.time() - age, UTC).isoformat(timespec="milliseconds")
        raw = make_event(
            kind,
            bot_id=bot_id,
            thread_id=thread_id,
            event_time=stamp.replace("+00:00", "Z"),
            **overrides,
        )
        return parse_event(raw)

    return build


async def wait_for_state(
    session: LiveRoomSession, state: RoomState, *, within: float = 3.0
) -> None:
    """Yield to the loop until ``session`` reaches ``state`` (fails the test if it never does)."""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + within
    spins = 0
    while session.state is not state:
        if loop.time() > deadline:
            raise AssertionError(
                f"session never reached {state.value}; stuck in {session.state.value}"
            )
        spins += 1
        await asyncio.sleep(0 if spins % 50 else 0.001)


class Harness:
    """A session wired to mocks, plus every adapter it created."""

    def __init__(self, session: LiveRoomSession, api: MockLiveAPI, adapters: list[MockRtcAdapter]):
        self.session = session
        self.api = api
        self.adapters = adapters

    @property
    def adapter(self) -> MockRtcAdapter:
        return self.adapters[-1]


@pytest.fixture
def make_harness(clock: FakeClock) -> Callable[..., Harness]:
    def build(
        *,
        config: LiveConfig | None = None,
        api: MockLiveAPI | None = None,
        adapter_kwargs: list[dict[str, Any]] | dict[str, Any] | None = None,
        thread_id: str = THREAD,
        **session_kwargs: Any,
    ) -> Harness:
        api = api or MockLiveAPI(bot_id=BOT_ID)
        adapters: list[MockRtcAdapter] = []

        def factory() -> MockRtcAdapter:
            if isinstance(adapter_kwargs, list):
                kwargs = adapter_kwargs[min(len(adapters), len(adapter_kwargs) - 1)]
            else:
                kwargs = adapter_kwargs or {}
            adapter = MockRtcAdapter(**kwargs)
            adapters.append(adapter)
            return adapter

        session = LiveRoomSession(
            BOT_ID,
            thread_id,
            api,
            factory,
            config or LiveConfig(),
            clock=clock,
            **session_kwargs,
        )
        return Harness(session, api, adapters)

    return build


@pytest.fixture
def join_ready(live_event: Callable[..., Event]) -> Callable[[LiveRoomSession], Awaitable[None]]:
    """Join a session, feeding the ``room.ready`` event once it waits for it."""

    async def run(session: LiveRoomSession) -> None:
        task = asyncio.create_task(session.join())
        await wait_for_state(session, RoomState.WAITING_READY)
        assert await session.handle_event(live_event("room.ready", thread_id=session.thread_id))
        await task

    return run


@pytest.fixture
def wait_state() -> Callable[..., Awaitable[None]]:
    """``await wait_state(session, RoomState.X)``."""
    return wait_for_state


@pytest.fixture
def settle() -> Callable[..., Awaitable[None]]:
    """``await settle()``: let every runnable task make progress."""

    async def run(times: int = 50) -> None:
        for _ in range(times):
            await asyncio.sleep(0)

    return run
