"""Session-level security: no secret leaks, no early publishing, no cooldown bypass, no cross-bot bleed."""

from __future__ import annotations

import asyncio
import logging
from datetime import UTC, datetime
from typing import Any

import pytest

from AnarchyBots.config import LiveConfig
from AnarchyBots.events import parse_event
from AnarchyBots.exceptions import error_from_response
from AnarchyBots.live import (
    LiveKitAdapter,
    LiveRoomManager,
    LiveRoomSession,
    MockLiveAPI,
    MockRtcAdapter,
    RejoinCooldownError,
    RoomState,
    RtcConnectionError,
    ToneSource,
)
from AnarchyBots.testing.clock import FakeClock
from AnarchyBots.testing.factories import SAMPLE_BOT_ID, make_event

SECRET = "mock-token-not-a-real-jwt"
GRANT_URL = "livekit.invalid"
S = RoomState


def SimpleNamespace_kwargs(**kwargs: Any) -> Any:
    from types import SimpleNamespace

    return SimpleNamespace(kwargs=kwargs)


class World:
    """One session over mocks, with a helper to stamp events on the fake wall clock."""

    def __init__(self, *, bot_id: str = SAMPLE_BOT_ID, thread_id: str = "48213") -> None:
        self.clock = FakeClock()
        self.api = MockLiveAPI(bot_id=bot_id)
        self.adapters: list[MockRtcAdapter] = []
        self.bot_id = bot_id
        self.thread_id = thread_id

        def factory() -> MockRtcAdapter:
            adapter = MockRtcAdapter()
            self.adapters.append(adapter)
            return adapter

        self.session = LiveRoomSession(
            bot_id, thread_id, self.api, factory, LiveConfig(), clock=self.clock
        )

    def event(
        self, kind: str, *, thread_id: str | None = None, bot_id: str | None = None, **kw: Any
    ):  # type: ignore[no-untyped-def]
        stamp = datetime.fromtimestamp(self.clock.time(), UTC).isoformat(timespec="milliseconds")
        return parse_event(
            make_event(
                kind,
                bot_id=bot_id or self.bot_id,
                thread_id=thread_id or self.thread_id,
                event_time=stamp.replace("+00:00", "Z"),
                **kw,
            )
        )

    async def wait(self, state: RoomState) -> None:
        for _ in range(3000):
            if self.session.state is state:
                return
            await asyncio.sleep(0)
        raise AssertionError(f"stuck in {self.session.state.value}, wanted {state.value}")

    async def join(self) -> None:
        task = asyncio.create_task(self.session.join())
        await self.wait(S.WAITING_READY)
        await self.session.handle_event(self.event("room.ready"))
        await task


# =========================================================================== secrets never leak
async def test_grants_never_appear_in_logs_reprs_or_error_messages(
    caplog: pytest.LogCaptureFixture,
) -> None:
    world = World()
    session = world.session
    with caplog.at_level(logging.DEBUG):
        await world.join()
        await session.play(ToneSource(440.0, 1.0, sample_rate=48_000, channels=1))
        # a reconnect, a kick and a failing re-join: every code path that handles a grant
        world.adapters[0].simulate_disconnect("lost")
        for _ in range(300):
            if len(world.adapters) >= 2 and session.state is S.WAITING_READY:
                break
            await asyncio.sleep(0)
        await session.handle_event(world.event("room.ready"))
        await session.handle_event(world.event("room.kicked", retryAfter=60))
        with pytest.raises(RejoinCooldownError) as cooldown:
            await session.join()
        failing = World()
        failing.adapters.clear()
        await session.aclose()

    everything = caplog.text + repr(session) + str(cooldown.value) + repr(session.history)
    assert SECRET not in everything
    assert GRANT_URL not in everything
    assert SECRET not in repr(world.api.calls)
    # the mock adapters only ever recorded identities
    assert all(SECRET not in repr(vars(a)) for a in world.adapters)


async def test_connection_errors_do_not_carry_the_grant(caplog: pytest.LogCaptureFixture) -> None:
    class LeakyAdapter(MockRtcAdapter):
        async def connect(self, grant: Any) -> None:
            raise RtcConnectionError("connect failed")

    clock = FakeClock()
    api = MockLiveAPI()
    session = LiveRoomSession("bot", "48213", api, LeakyAdapter, LiveConfig(), clock=clock)
    with caplog.at_level(logging.DEBUG), pytest.raises(RtcConnectionError) as info:
        await session.join()
    assert SECRET not in str(info.value) + caplog.text
    assert GRANT_URL not in str(info.value) + caplog.text


# =========================================================================== readiness gate
async def test_foreign_stale_and_wrongly_timed_ready_events_never_authorise_publishing() -> None:
    world = World()
    session = world.session
    task = asyncio.create_task(session.join())
    await world.wait(S.WAITING_READY)
    spoofs = [
        world.event("room.ready", thread_id="99999"),  # another room
        world.event("room.ready", bot_id="00000000-0000-4000-8000-0000000000bb"),  # another bot
        world.event("room.end", thread_id="99999"),
        world.event("room.join"),
        world.event("room.speaker"),
    ]
    for spoof in spoofs:
        await session.handle_event(spoof)
    await asyncio.sleep(0.02)
    assert "publish" not in world.adapters[0].calls
    assert session.state is S.WAITING_READY
    await session.handle_event(world.event("room.ready"))
    await task
    assert world.adapters[0].calls == ["connect", "publish"]
    await session.aclose()


async def test_an_old_ready_cannot_authorise_a_new_connection_after_a_reconnect() -> None:
    world = World()
    session = world.session
    await world.join()
    old_ready = world.event("room.ready")
    world.clock.advance(120)  # time passes; the connection then drops and a new attempt starts
    world.adapters[0].simulate_disconnect("lost")
    for _ in range(300):
        if len(world.adapters) >= 2 and session.state is S.WAITING_READY:
            break
        await asyncio.sleep(0)
    # the earlier ready predates this attempt by far more than the staleness tolerance
    assert await session.handle_event(old_ready) is False
    assert "publish" not in world.adapters[1].calls
    await session.aclose()


# ====================================================================== kick cooldown / grants
async def test_the_kick_cooldown_cannot_be_bypassed() -> None:
    world = World()
    session = world.session
    await world.join()
    await session.handle_event(world.event("room.kicked", retryAfter=1800))
    joins = world.api.join_count
    for _ in range(25):
        world.clock.advance(60)  # 1500 s in total: still inside the 30 minutes
        for attempt in (session.join, session.rejoin):
            with pytest.raises(RejoinCooldownError):
                await attempt()
    await asyncio.gather(*(session.join() for _ in range(5)), return_exceptions=True)
    assert world.api.join_count == joins  # not one request reached the API
    assert session.state is S.KICKED
    await session.aclose()
    with pytest.raises(Exception):  # noqa: B017 - closed sessions refuse everything
        await session.join()


async def test_a_later_kick_event_can_extend_but_never_shorten_the_cooldown() -> None:
    world = World()
    session = world.session
    await world.join()
    await session.handle_event(world.event("room.kicked", retryAfter=600))
    assert session.rejoin_available_in == pytest.approx(600.0)
    # a duplicate / replayed / spoofed event with a tiny retryAfter must not unlock the room early
    assert await session.handle_event(world.event("room.kicked", retryAfter=1)) is True
    assert session.rejoin_available_in == pytest.approx(600.0)
    with pytest.raises(RejoinCooldownError):
        await session.join()
    # a longer one does extend it
    await session.handle_event(world.event("room.kicked", retryAfter=900))
    assert session.rejoin_available_in == pytest.approx(900.0)
    world.clock.advance(901)
    assert session.rejoin_available_in == 0.0
    await session.aclose()


async def test_every_connection_uses_a_fresh_single_use_grant() -> None:
    world = World()
    session = world.session
    await world.join()
    for _ in range(4):
        world.adapters[-1].simulate_disconnect("lost")
        count = len(world.adapters)
        for _ in range(500):
            if len(world.adapters) > count and session.state is S.WAITING_READY:
                break
            await asyncio.sleep(0)
        await session.handle_event(world.event("room.ready"))
        for _ in range(100):
            if session.state is S.READY:
                break
            await asyncio.sleep(0)
    identities = [i for a in world.adapters for i in a.identities]
    assert len(identities) == len(set(identities)) == 5  # no grant was ever presented twice
    assert all(a.calls.count("connect") == 1 for a in world.adapters)
    await session.aclose()


async def test_reconnect_storms_are_bounded() -> None:
    world = World()
    world.api.fail_next_join(
        *[
            error_from_response(http_status=503, body={"anarchy:error": "unavailable"})
            for _ in range(50)
        ]
    )
    session = LiveRoomSession(
        world.bot_id,
        world.thread_id,
        world.api,
        MockRtcAdapter,
        LiveConfig(),
        clock=world.clock,
        reconnect_attempts=3,
    )
    with pytest.raises(Exception):  # noqa: B017
        await session.join()
    # the explicit join failed once; nothing retried it behind the caller's back
    assert world.api.join_count == 0
    assert len([c for c in world.api.calls if c[0] == "join"]) == 1
    await session.aclose()


# ============================================================================== isolation
async def test_two_bots_in_the_same_room_do_not_share_anything() -> None:
    a = World(bot_id="00000000-0000-4000-8000-00000000000a")
    b = World(bot_id="00000000-0000-4000-8000-00000000000b")
    await a.join()
    await b.join()
    assert a.session is not b.session
    assert a.adapters[0] is not b.adapters[0]
    # a kick addressed to bot A is delivered to both: only A reacts
    kick = a.event("room.kicked")
    assert await a.session.handle_event(kick) is True
    assert await b.session.handle_event(kick) is False
    assert a.session.state is S.KICKED
    assert b.session.state is S.READY
    assert b.api.calls == [("join", "48213")]
    await a.session.aclose()
    await b.session.aclose()


async def test_an_event_for_one_room_never_reaches_another_room_of_the_same_bot() -> None:
    clock = FakeClock()
    api = MockLiveAPI()
    manager = LiveRoomManager(
        api, bot_id=SAMPLE_BOT_ID, adapter_factory=MockRtcAdapter, clock=clock
    )

    def event(kind: str, thread: str) -> Any:
        stamp = datetime.fromtimestamp(clock.time(), UTC).isoformat(timespec="milliseconds")
        return parse_event(
            make_event(
                kind,
                bot_id=SAMPLE_BOT_ID,
                thread_id=thread,
                event_time=stamp.replace("+00:00", "Z"),
            )
        )

    async def join(thread: str) -> LiveRoomSession:
        task = asyncio.create_task(manager.join(thread))
        for _ in range(500):
            session = manager.get(thread)
            if session is not None and session.state is S.WAITING_READY:
                await manager.handle_event(event("room.ready", thread))
                break
            await asyncio.sleep(0)
        return await task

    one, two = await join("1"), await join("2")
    await manager.handle_event(event("room.kicked", "1"))
    assert one.state is S.KICKED
    assert two.state is S.READY
    await manager.shutdown()


# ==================================================================== no subscription / recording
def test_the_livekit_adapter_exposes_no_way_to_receive_or_record_audio() -> None:
    forbidden = {
        "subscribe",
        "record",
        "start_recording",
        "publish_data",
        "send_data",
        "set_subscribed",
    }
    assert not forbidden & {name for name in dir(LiveKitAdapter) if not name.startswith("_")}


async def test_the_livekit_adapter_connects_with_auto_subscribe_disabled() -> None:
    from types import SimpleNamespace

    options: list[dict[str, Any]] = []

    class Room:
        def on(self, *_: Any) -> None: ...

        async def connect(self, url: str, token: str, opts: Any) -> None:
            options.append(opts.kwargs)

        async def disconnect(self) -> None: ...

    rtc = SimpleNamespace(Room=Room, RoomOptions=SimpleNamespace_kwargs)
    adapter = LiveKitAdapter(rtc_module=rtc)
    from AnarchyBots.live.mock_adapter import _fresh_grant

    await adapter.connect(_fresh_grant("bot:x:1"))
    assert options == [{"auto_subscribe": False, "dynacast": False}]
    await adapter.disconnect()
