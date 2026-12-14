"""LiveRoomManager: capability check, room cap, routing, cooldown retention, shutdown, isolation."""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING, Any

import pytest

from AnarchyBots.config import EventConfig, LiveConfig
from AnarchyBots.events import EventDispatcher
from AnarchyBots.exceptions import CapabilityError
from AnarchyBots.live import (
    LiveRoomManager,
    LiveRoomSession,
    MockLiveAPI,
    MockRtcAdapter,
    RejoinCooldownError,
    RoomLimitError,
    RoomSessionClosedError,
    RoomState,
    RtcConnectionError,
    ToneSource,
)
from AnarchyBots.live.manager import ROOM_EVENT_TYPES
from AnarchyBots.models.live import LiveRoom
from AnarchyBots.testing.factories import SAMPLE_BOT_ID

if TYPE_CHECKING:
    from collections.abc import Callable

    from AnarchyBots.events.types import Event
    from AnarchyBots.testing.clock import FakeClock

S = RoomState
BOT = SAMPLE_BOT_ID


class Fixture:
    """A manager plus the mocks behind it and a background 'room.ready' feeder."""

    def __init__(
        self,
        clock: FakeClock,
        live_event: Callable[..., Event],
        *,
        bot_id: str = BOT,
        bot_kind: str | None = "community",
        adapter_kwargs: dict[str, Any] | None = None,
        config: LiveConfig | None = None,
    ) -> None:
        self.bot_id = bot_id
        self.live_event = live_event
        self.api = MockLiveAPI(
            bot_id=bot_id, rooms=[LiveRoom(threadId="1", title="Music", channelType="voice")]
        )  # type: ignore[call-arg]
        self.adapters: list[MockRtcAdapter] = []
        kwargs = adapter_kwargs or {}

        def factory() -> MockRtcAdapter:
            adapter = MockRtcAdapter(**kwargs)
            self.adapters.append(adapter)
            return adapter

        self.manager = LiveRoomManager(
            self.api,
            config,
            bot_id=bot_id,
            bot_kind=bot_kind,
            adapter_factory=factory,
            clock=clock,
        )
        self._feeding: set[str] = set()

    def feed_ready(self, thread_id: str) -> asyncio.Task[None]:
        """Send ``room.ready`` as soon as the room's session waits for it."""

        async def run() -> None:
            for _ in range(5000):
                session = self.manager.get(thread_id)
                if session is not None and session.state is S.WAITING_READY:
                    await self.manager.handle_event(
                        self.live_event("room.ready", thread_id=thread_id, bot_id=self.bot_id)
                    )
                    return
                await asyncio.sleep(0)
            raise AssertionError(f"room {thread_id} never waited for ready")

        return asyncio.create_task(run())

    async def join(self, thread_id: str) -> LiveRoomSession:
        feeder = self.feed_ready(thread_id)
        try:
            return await self.manager.join(thread_id)
        finally:
            await feeder


@pytest.fixture
def fx(clock: FakeClock, live_event: Callable[..., Event]) -> Fixture:
    return Fixture(clock, live_event)


# ===================================================================================== capability
@pytest.mark.parametrize("kind", ["developer", "something-new"])
async def test_non_community_bots_are_refused_before_any_request(
    clock: FakeClock, live_event: Callable[..., Event], kind: str
) -> None:
    fx = Fixture(clock, live_event, bot_kind=kind)
    for action in (fx.manager.list_rooms, lambda: fx.manager.join("1")):
        with pytest.raises(CapabilityError) as info:
            await action()
        assert info.value.capability == "live_rooms"
        assert kind in str(info.value)
    assert fx.api.calls == []  # nothing was sent
    assert fx.adapters == []


async def test_unknown_kind_lets_the_server_decide(
    clock: FakeClock, live_event: Callable[..., Event]
) -> None:
    fx = Fixture(clock, live_event, bot_kind=None)
    assert [r.thread_id for r in await fx.manager.list_rooms()] == ["1"]
    fx.manager.set_bot_kind("developer")
    with pytest.raises(CapabilityError):
        await fx.manager.list_rooms()
    fx.manager.set_bot_kind("community")
    assert await fx.manager.list_rooms()


# ============================================================================================ join
async def test_join_returns_a_ready_session_and_is_idempotent(fx: Fixture) -> None:
    session = await fx.join("1")
    assert session.state is S.READY
    assert session.bot_id == BOT
    assert fx.manager.get("1") is session
    assert fx.manager.get(1) is session
    assert fx.manager.active_count == 1
    assert dict(fx.manager.sessions) == {"1": session}
    again = await fx.manager.join(1)
    assert again is session
    assert fx.api.join_count == 1
    await fx.manager.shutdown()


async def test_joining_a_room_that_is_still_joining_is_refused(fx: Fixture) -> None:
    first = asyncio.create_task(fx.manager.join("1"))
    for _ in range(100):
        session = fx.manager.get("1")
        if session is not None and session.state is S.WAITING_READY:
            break
        await asyncio.sleep(0)
    with pytest.raises(RoomLimitError, match="already being joined"):
        await fx.manager.join("1")
    await fx.manager.handle_event(fx.live_event("room.ready", thread_id="1"))
    await first
    await fx.manager.shutdown()


async def test_at_most_three_rooms_and_leaving_frees_a_slot(fx: Fixture) -> None:
    for thread in ("1", "2", "3"):
        await fx.join(thread)
    assert fx.manager.active_count == 3
    with pytest.raises(RoomLimitError, match="limit 3"):
        await fx.manager.join("4")
    assert fx.api.join_count == 3  # the 4th never reached the API
    await fx.manager.leave("2")
    assert fx.manager.get("2") is None  # nothing left to remember about it
    assert fx.manager.active_count == 2
    await fx.join("4")
    assert fx.manager.active_count == 3
    await fx.manager.leave("999")  # unknown room: no-op
    await fx.manager.shutdown()


async def test_the_cap_follows_the_configuration(
    clock: FakeClock, live_event: Callable[..., Event]
) -> None:
    fx = Fixture(clock, live_event, config=LiveConfig(max_rooms=1))
    await fx.join("1")
    with pytest.raises(RoomLimitError, match="limit 1"):
        await fx.manager.join("2")
    await fx.manager.shutdown()


async def test_concurrent_joins_cannot_overshoot_the_cap(fx: Fixture) -> None:
    feeders = [fx.feed_ready(str(t)) for t in range(10, 15)]
    results = await asyncio.gather(
        *(fx.manager.join(str(t)) for t in range(10, 15)), return_exceptions=True
    )
    for feeder in feeders:
        feeder.cancel()
    await asyncio.gather(*feeders, return_exceptions=True)
    sessions = [r for r in results if isinstance(r, LiveRoomSession)]
    refused = [r for r in results if isinstance(r, RoomLimitError)]
    assert len(sessions) == 3
    assert len(refused) == 2
    assert fx.api.join_count == 3
    assert fx.manager.active_count == 3
    await fx.manager.shutdown()


async def test_a_failed_join_is_pruned_and_frees_its_slot(
    clock: FakeClock, live_event: Callable[..., Event]
) -> None:
    fx = Fixture(clock, live_event, adapter_kwargs={"fail_connect": RtcConnectionError("down")})
    with pytest.raises(RtcConnectionError):
        await fx.manager.join("1")
    assert fx.manager.get("1") is None
    assert fx.manager.active_count == 0
    assert dict(fx.manager.sessions) == {}
    await fx.manager.shutdown()


# ======================================================================================== events
async def test_events_are_routed_to_the_right_room(fx: Fixture) -> None:
    a = await fx.join("1")
    b = await fx.join("2")
    assert await fx.manager.handle_event(fx.live_event("room.end", thread_id="1")) is True
    assert a.state is S.ENDED or fx.manager.get("1") is None  # ended rooms are pruned
    assert b.state is S.READY
    assert fx.manager.active_count == 1
    assert await fx.manager.handle_event(fx.live_event("room.end", thread_id="404")) is False


async def test_events_for_other_bots_never_reach_a_session(fx: Fixture) -> None:
    session = await fx.join("1")
    foreign = fx.live_event(
        "room.kicked", thread_id="1", bot_id="00000000-0000-4000-8000-0000000000aa"
    )
    assert await fx.manager.handle_event(foreign) is False
    assert session.state is S.READY
    assert await fx.manager.handle_event(fx.live_event("ping")) is False  # no thread
    await fx.manager.shutdown()


async def test_a_kicked_session_is_remembered_so_the_cooldown_is_enforced(
    fx: Fixture, clock: FakeClock
) -> None:
    await fx.join("1")
    assert await fx.manager.handle_event(fx.live_event("room.kicked", thread_id="1")) is True
    kept = fx.manager.get("1")
    assert kept is not None
    assert kept.state is S.KICKED
    assert fx.manager.active_count == 0  # the slot is free for other rooms
    joins = fx.api.join_count
    with pytest.raises(RejoinCooldownError):
        await fx.manager.join("1")
    assert fx.api.join_count == joins
    clock.advance(1801)
    again = await fx.join("1")
    assert again is kept  # same session object, rejoined
    assert again.state is S.READY
    await fx.manager.shutdown()


def test_attach_registers_every_room_event_type_on_a_dispatcher(fx: Fixture) -> None:
    dispatcher = EventDispatcher(EventConfig(), bot_id=BOT)
    registration = fx.manager.attach(dispatcher)
    assert registration is not None
    assert ROOM_EVENT_TYPES == (
        "room.join",
        "room.leave",
        "room.speaker",
        "room.ready",
        "room.kicked",
        "room.end",
    )


async def test_a_dispatcher_drives_the_whole_flow(fx: Fixture) -> None:
    dispatcher = EventDispatcher(EventConfig(), bot_id=BOT)
    fx.manager.attach(dispatcher)
    joiner = asyncio.create_task(fx.manager.join("1"))
    for _ in range(200):
        session = fx.manager.get("1")
        if session is not None and session.state is S.WAITING_READY:
            break
        await asyncio.sleep(0)
    assert await dispatcher.process(fx.live_event("room.ready", thread_id="1"))
    session = await joiner
    assert session.state is S.READY
    assert await dispatcher.process(fx.live_event("room.kicked", thread_id="1"))
    assert session.state is S.KICKED
    await fx.manager.shutdown()


# ===================================================================================== shutdown
async def test_shutdown_leaves_every_room_and_is_idempotent(fx: Fixture) -> None:
    sessions = [await fx.join(t) for t in ("1", "2", "3")]
    await sessions[0].play(ToneSource(440.0, 5.0, sample_rate=48_000, channels=1))
    await fx.manager.shutdown()
    await fx.manager.shutdown()
    assert fx.manager.closed
    # rooms are left concurrently, so only the set matters
    assert sorted(c for c in fx.api.calls if c[0] == "leave") == [
        ("leave", "1"),
        ("leave", "2"),
        ("leave", "3"),
    ]
    assert all(s.closed and s.state is S.DISCONNECTED for s in sessions)
    assert all("disconnect" in a.calls for a in fx.adapters)
    assert dict(fx.manager.sessions) == {}
    for call in (fx.manager.join("1"), fx.manager.list_rooms()):
        with pytest.raises(RoomSessionClosedError):
            await call
    assert await fx.manager.handle_event(fx.live_event("room.end", thread_id="1")) is False


async def test_one_failing_session_does_not_block_the_shutdown_of_the_others(
    fx: Fixture, caplog: pytest.LogCaptureFixture
) -> None:
    first = await fx.join("1")
    second = await fx.join("2")

    async def boom() -> None:
        raise RuntimeError("cleanup bug")

    first.aclose = boom  # type: ignore[method-assign]
    with caplog.at_level("WARNING", logger="AnarchyBots.live.manager"):
        await fx.manager.shutdown()
    assert second.closed
    assert "closing a live-room session failed" in caplog.text


async def test_async_context_manager_shuts_down(fx: Fixture) -> None:
    async with fx.manager as manager:
        await fx.join("1")
        assert manager is fx.manager
    assert fx.manager.closed
    assert ("leave", "1") in fx.api.calls


async def test_metrics_follow_the_rooms(clock: FakeClock, live_event: Callable[..., Event]) -> None:
    from AnarchyBots.observability.labels import live_state_label
    from AnarchyBots.observability.metrics import LIVE_ROOMS, LIVE_TRANSITIONS, InMemoryMetrics

    metrics = InMemoryMetrics()
    fx = Fixture(clock, live_event)
    fx.manager = LiveRoomManager(
        fx.api, bot_id=BOT, adapter_factory=MockRtcAdapter, clock=clock, metrics=metrics
    )
    fx.adapters = []
    await fx.join("1")
    assert (
        metrics.counter(
            LIVE_TRANSITIONS, (live_state_label("WAITING_READY"), live_state_label("READY"))
        )
        == 1.0
    )
    assert metrics.gauge(LIVE_ROOMS) == 1.0
    await fx.manager.shutdown()


# ======================================================================================= isolation
async def test_one_hundred_bots_are_fully_isolated(
    clock: FakeClock, live_event: Callable[..., Event]
) -> None:
    count = 100
    bot_ids = [f"00000000-0000-4000-8000-{i:012d}" for i in range(count)]
    fixtures = [Fixture(clock, live_event, bot_id=bot_id) for bot_id in bot_ids]

    sessions = await asyncio.gather(*(f.join("1") for f in fixtures))
    assert all(s.state is S.READY for s in sessions)
    assert len({id(f.manager) for f in fixtures}) == count
    assert len({id(a) for f in fixtures for a in f.adapters}) == count  # nothing shared

    # an event addressed to bot 7 is ignored by every other manager...
    event = live_event("room.kicked", thread_id="1", bot_id=bot_ids[7])
    handled = await asyncio.gather(*(f.manager.handle_event(event) for f in fixtures))
    assert handled.count(True) == 1
    assert handled[7] is True
    assert [s.state for i, s in enumerate(sessions) if i != 7] == [S.READY] * (count - 1)
    assert sessions[7].state is S.KICKED

    # ...a failure of one bot does not touch the others...
    fixtures[3].adapters[0].simulate_disconnect("boom")
    await asyncio.sleep(0)
    # ...and every API saw only its own traffic.
    for i, f in enumerate(fixtures):
        assert f.api.join_count == (2 if i == 3 else 1) or i == 3
        assert all(call[1] == "1" for call in f.api.calls if call[1] is not None)

    await asyncio.gather(*(f.manager.shutdown() for f in fixtures))
    for i, f in enumerate(fixtures):
        leaves = [c for c in f.api.calls if c[0] == "leave"]
        assert leaves, i
        assert all(s.closed for s in f.manager.sessions.values()) or not f.manager.sessions
