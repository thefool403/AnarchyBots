"""LiveRoomSession: the readiness gate, kick cooldown, reconnection, interruption and shutdown."""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING, Any

import pytest

from AnarchyBots.config import LiveConfig
from AnarchyBots.exceptions import (
    APIError,
    LiveRoomError,
    PermissionDeniedError,
    RoomKickedError,
    ValidationError,
    error_from_response,
)
from AnarchyBots.live import (
    AudioOutputError,
    GrantExpiredError,
    LiveRoomSession,
    MockAudioSink,
    MockLiveAPI,
    MockRtcAdapter,
    PCMSource,
    RejoinCooldownError,
    RoomInterruptedError,
    RoomNotReadyError,
    RoomReadyTimeoutError,
    RoomSessionClosedError,
    RoomState,
    RtcConnectionError,
    ToneSource,
)

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    from AnarchyBots.events.types import Event
    from AnarchyBots.testing.clock import FakeClock

    from .conftest import Harness  # pragma: no cover

S = RoomState
THREAD = "48213"
RATE = 48_000


def api_error(status: int, cause: str, *, retry_after: str | None = None) -> APIError:
    headers = {"Retry-After": retry_after} if retry_after else None
    return error_from_response(
        http_status=status,
        body={"anarchy:statuscode": status, "anarchy:error": cause, "anarchy:message": "x"},
        headers=headers,
    )


def tone(seconds: float = 30.0) -> ToneSource:
    return ToneSource(440.0, seconds, sample_rate=RATE, channels=1)


# ======================================================================================== joining
async def test_nothing_is_published_before_room_ready(
    make_harness: Callable[..., Harness],
    live_event: Callable[..., Event],
    wait_state: Callable[..., Awaitable[None]],
) -> None:
    h = make_harness()
    s = h.session
    task = asyncio.create_task(s.join())
    await wait_state(s, S.WAITING_READY)
    assert h.adapter.calls == ["connect"]  # connected, but no track exists yet
    assert s.player is None
    await asyncio.sleep(0.02)  # waiting longer does not authorise publishing either
    assert h.adapter.calls == ["connect"]
    assert h.adapter.sinks == []

    assert await s.handle_event(live_event("room.ready")) is True
    await task
    assert h.adapter.calls == ["connect", "publish"]
    assert s.state is S.READY
    assert s.player is not None
    assert [t.new for t in s.history] == [S.JOINING, S.CONNECTING, S.WAITING_READY, S.READY]
    assert h.api.calls == [("join", THREAD)]
    assert s.is_active
    await s.aclose()


async def test_a_ready_event_before_the_connection_attempt_is_ignored(
    make_harness: Callable[..., Harness],
    live_event: Callable[..., Event],
    wait_state: Callable[..., Awaitable[None]],
) -> None:
    api = MockLiveAPI()
    api.join_delay = 0.05
    h = make_harness(api=api)
    s = h.session
    task = asyncio.create_task(s.join())
    await wait_state(s, S.JOINING)
    # Anarchy cannot enable publishing before the bot connected: this one is stale / foreign.
    assert await s.handle_event(live_event("room.ready")) is False
    await wait_state(s, S.WAITING_READY)
    assert h.adapter.calls == ["connect"]  # still not publishing
    assert await s.handle_event(live_event("room.ready")) is True
    await task
    assert s.state is S.READY
    await s.aclose()


async def test_a_ready_event_that_arrives_while_connecting_is_latched(
    make_harness: Callable[..., Harness],
    live_event: Callable[..., Event],
    wait_state: Callable[..., Awaitable[None]],
) -> None:
    h = make_harness(adapter_kwargs={"connect_delay": 0.05})
    s = h.session
    task = asyncio.create_task(s.join())
    await wait_state(s, S.CONNECTING)
    assert await s.handle_event(live_event("room.ready")) is True
    await asyncio.wait_for(task, 30)  # no second ready needed
    assert s.state is S.READY
    await s.aclose()


async def test_stale_ready_kicked_and_end_events_are_ignored(
    make_harness: Callable[..., Harness],
    live_event: Callable[..., Event],
    join_ready: Callable[..., Awaitable[None]],
) -> None:
    h = make_harness()
    s = h.session
    await join_ready(s)
    for kind in ("room.kicked", "room.end", "room.ready"):
        assert await s.handle_event(live_event(kind, age=3600)) is False
    assert s.state is S.READY
    assert h.api.calls == [("join", THREAD)]  # no leave
    await s.aclose()


async def test_room_ready_timeout_fails_and_frees_the_room(
    make_harness: Callable[..., Harness],
) -> None:
    h = make_harness(config=LiveConfig(ready_timeout=0.05))
    with pytest.raises(RoomReadyTimeoutError, match=r"room\.ready was not received"):
        await h.session.join()
    assert h.session.state is S.FAILED
    assert h.adapter.calls == ["connect", "disconnect"]  # never published, then released
    assert ("leave", THREAD) in h.api.calls  # the server-side slot is released
    assert h.session.player is None


async def test_publishing_is_retried_while_anarchy_enables_it(
    make_harness: Callable[..., Harness],
    join_ready: Callable[..., Awaitable[None]],
    clock: FakeClock,
) -> None:
    h = make_harness(adapter_kwargs={"publish_failures": 2})
    await join_ready(h.session)
    assert h.adapter.calls.count("publish") == 3
    assert clock.sleeps == [0.5, 0.5]
    assert h.session.state is S.READY
    await h.session.aclose()


async def test_publishing_gives_up_after_the_bounded_attempts(
    make_harness: Callable[..., Harness],
    live_event: Callable[..., Event],
    wait_state: Callable[..., Awaitable[None]],
) -> None:
    h = make_harness(adapter_kwargs={"publish_failures": 99}, publish_attempts=3)
    s = h.session
    task = asyncio.create_task(s.join())
    await wait_state(s, S.WAITING_READY)
    await s.handle_event(live_event("room.ready"))
    with pytest.raises(RtcConnectionError, match="refused 3 times"):
        await task
    assert s.state is S.FAILED
    assert h.adapter.calls.count("publish") == 3
    assert ("leave", THREAD) in h.api.calls


async def test_connect_failure_fails_the_join_and_leaves_the_room(
    make_harness: Callable[..., Harness],
) -> None:
    h = make_harness(adapter_kwargs={"fail_connect": RtcConnectionError("no route")})
    with pytest.raises(RtcConnectionError, match="no route"):
        await h.session.join()
    assert h.session.state is S.FAILED
    assert ("leave", THREAD) in h.api.calls


async def test_connect_timeout(make_harness: Callable[..., Harness]) -> None:
    h = make_harness(adapter_kwargs={"connect_delay": 5.0}, connect_timeout=0.05)
    with pytest.raises(RtcConnectionError, match="timed out"):
        await h.session.join()
    assert h.session.state is S.FAILED
    assert ("leave", THREAD) in h.api.calls


async def test_join_api_error_fails_without_connecting_or_leaving(
    make_harness: Callable[..., Harness],
) -> None:
    api = MockLiveAPI()
    api.fail_next_join(api_error(403, "not_community_bot"))
    h = make_harness(api=api)
    with pytest.raises(PermissionDeniedError):
        await h.session.join()
    assert h.session.state is S.FAILED
    assert h.adapters[0].calls == []  # never connected
    assert [c[0] for c in api.calls] == ["join"]  # never joined, so nothing to leave


async def test_missing_rtc_dependency_fails_before_any_request(clock: FakeClock) -> None:
    from AnarchyBots.exceptions import MissingDependencyError

    def no_livekit() -> MockRtcAdapter:
        raise MissingDependencyError(extra="live", package="livekit")

    api = MockLiveAPI()
    session = LiveRoomSession("bot", THREAD, api, no_livekit, clock=clock)
    with pytest.raises(MissingDependencyError, match=r"AnarchyBots\[live\]"):
        await session.join()
    assert api.calls == []  # no grant, no room slot consumed
    assert session.state is S.FAILED


async def test_join_while_connected_is_refused(
    make_harness: Callable[..., Harness], join_ready: Callable[..., Awaitable[None]]
) -> None:
    h = make_harness()
    await join_ready(h.session)
    with pytest.raises(LiveRoomError, match="Cannot join while the session is READY"):
        await h.session.join()
    with pytest.raises(LiveRoomError, match="Nothing to rejoin"):
        await h.session.rejoin()
    await h.session.aclose()


def test_thread_id_is_validated_and_normalised(make_harness: Callable[..., Harness]) -> None:
    assert make_harness(thread_id="48213").session.thread_id == "48213"
    with pytest.raises(ValidationError):
        make_harness(thread_id="../etc")
    session = LiveRoomSession("bot", 48213, MockLiveAPI(), MockRtcAdapter)
    assert session.thread_id == "48213"
    assert "48213" in repr(session)
    assert "DISCONNECTED" in repr(session)


# ========================================================================================== kicks
async def test_kick_while_playing_enters_the_cooldown(
    make_harness: Callable[..., Harness],
    join_ready: Callable[..., Awaitable[None]],
    live_event: Callable[..., Event],
    clock: FakeClock,
) -> None:
    h = make_harness()
    s = h.session
    await join_ready(s)
    playback = await s.play(tone())
    assert s.state is S.PLAYING

    assert await s.handle_event(live_event("room.kicked")) is True  # retryAfter 1800 in the event
    assert s.state is S.KICKED
    assert not s.is_active  # frees the room slot
    assert (await playback.wait()).stopped  # audio stopped
    assert s.player is None
    assert "disconnect" in h.adapter.calls
    assert ("leave", THREAD) in h.api.calls
    assert s.rejoin_available_in == pytest.approx(1800.0)

    joins_before = h.api.join_count
    for attempt in (s.join, s.rejoin):
        with pytest.raises(RejoinCooldownError) as info:
            await attempt()
        assert info.value.thread_id == THREAD
        assert info.value.remaining == pytest.approx(1800.0)
    assert h.api.join_count == joins_before  # the API was not even asked
    clock.advance(1799.0)
    with pytest.raises(RejoinCooldownError):
        await s.join()

    clock.advance(2.0)  # cooldown over
    assert s.rejoin_available_in == 0.0
    rejoin = asyncio.create_task(s.rejoin())
    await _wait_new_adapter(h, 2)
    await _ready(s, live_event)
    await rejoin
    assert s.state is S.READY
    assert h.api.join_count == 2
    assert h.adapters[0].identities != h.adapters[1].identities  # a fresh grant, never reused
    await s.aclose()


async def _wait_new_adapter(h: Harness, count: int) -> None:
    for _ in range(500):
        if len(h.adapters) >= count and h.session.state is S.WAITING_READY:
            return
        await asyncio.sleep(0)
    raise AssertionError("no new adapter reached WAITING_READY")


async def _ready(s: LiveRoomSession, live_event: Callable[..., Event]) -> None:
    assert await s.handle_event(live_event("room.ready")) is True


async def test_kick_uses_the_events_retry_after_and_clamps_it(
    make_harness: Callable[..., Harness],
    join_ready: Callable[..., Awaitable[None]],
    live_event: Callable[..., Event],
) -> None:
    h = make_harness()
    s = h.session
    await join_ready(s)
    await s.handle_event(live_event("room.kicked", retryAfter=90))
    assert s.rejoin_available_in == pytest.approx(90.0)

    h2 = make_harness()
    await join_ready(h2.session)
    await h2.session.handle_event(live_event("room.kicked", retryAfter=10**12))
    assert h2.session.rejoin_available_in == pytest.approx(7 * 24 * 3600.0)  # sanity cap

    h3 = make_harness()
    await join_ready(h3.session)
    await h3.session.handle_event(live_event("room.kicked", retryAfter=-5))
    assert h3.session.state is S.KICKED
    assert h3.session.rejoin_available_in == 0.0  # a nonsense value never locks the bot out


async def test_a_kick_interrupts_an_in_flight_join(
    make_harness: Callable[..., Harness],
    live_event: Callable[..., Event],
    wait_state: Callable[..., Awaitable[None]],
) -> None:
    h = make_harness()
    s = h.session
    task = asyncio.create_task(s.join())
    await wait_state(s, S.WAITING_READY)
    assert await s.handle_event(live_event("room.kicked")) is True
    with pytest.raises(RoomInterruptedError):
        await task
    assert s.state is S.KICKED
    assert h.adapter.calls == ["connect", "disconnect"]  # never published
    assert [c for c in h.api.calls if c[0] == "leave"] == [("leave", THREAD)]


async def test_the_server_refusing_a_join_with_room_kicked_starts_the_cooldown(
    make_harness: Callable[..., Harness],
) -> None:
    api = MockLiveAPI()
    api.fail_next_join(api_error(403, "room_kicked", retry_after="120"))
    h = make_harness(api=api)
    with pytest.raises(RoomKickedError):
        await h.session.join()
    assert h.session.state is S.KICKED
    assert h.session.rejoin_available_in == pytest.approx(120.0)
    with pytest.raises(RejoinCooldownError):
        await h.session.join()
    assert [c[0] for c in api.calls] == ["join"]  # the second attempt never reached the API


async def test_no_reconnect_after_a_kick_even_if_the_old_connection_reports_loss(
    make_harness: Callable[..., Harness],
    join_ready: Callable[..., Awaitable[None]],
    live_event: Callable[..., Event],
    settle: Callable[..., Awaitable[None]],
) -> None:
    h = make_harness()
    await join_ready(h.session)
    await h.session.handle_event(live_event("room.kicked"))
    h.adapter.simulate_disconnect("kicked_by_host")  # LiveKit drops us right after the removal
    await settle()
    assert h.api.join_count == 1
    assert h.session.state is S.KICKED


# ============================================================================================ end
async def test_room_end(
    make_harness: Callable[..., Harness],
    join_ready: Callable[..., Awaitable[None]],
    live_event: Callable[..., Event],
    clock: FakeClock,
) -> None:
    h = make_harness()
    s = h.session
    await join_ready(s)
    playback = await s.play(tone())
    assert await s.handle_event(live_event("room.end")) is True
    assert s.state is S.ENDED
    assert (await playback.wait()).stopped
    assert "disconnect" in h.adapter.calls
    assert ("leave", THREAD) in h.api.calls
    assert s.rejoin_available_in == 0.0  # no cooldown for a normal end
    rejoin = asyncio.create_task(s.rejoin())
    await _wait_new_adapter(h, 2)
    await _ready(s, live_event)
    await rejoin
    assert s.state is S.READY
    await s.aclose()


async def test_end_before_the_session_joined_anything_is_ignored(
    make_harness: Callable[..., Harness], live_event: Callable[..., Event]
) -> None:
    h = make_harness()
    assert await h.session.handle_event(live_event("room.end")) is False
    assert await h.session.handle_event(live_event("room.kicked")) is False
    assert h.session.state is S.DISCONNECTED


# ===================================================================================== reconnect
async def test_connection_loss_reconnects_with_a_fresh_grant(
    make_harness: Callable[..., Harness],
    join_ready: Callable[..., Awaitable[None]],
    live_event: Callable[..., Event],
    clock: FakeClock,
) -> None:
    h = make_harness()
    s = h.session
    await join_ready(s)
    playback = await s.play(tone())
    first = h.adapter
    first.simulate_disconnect("connection_lost")
    await _wait_new_adapter(h, 2)  # JOINING again, new adapter, waiting for a NEW room.ready
    assert h.adapters[1] is not first
    await _ready(s, live_event)
    for _ in range(100):
        if s.state is S.READY:
            break
        await asyncio.sleep(0)
    assert s.state is S.READY
    assert (await playback.wait()).stopped  # playback is not resumed behind the app's back
    assert h.api.join_count == 2
    assert h.adapters[1].identities[0] != first.identities[0]
    assert "disconnect" in first.calls  # the old connection was released
    assert h.adapters[1].calls == ["connect", "publish"]
    await s.aclose()


async def test_reconnect_backs_off_and_then_fails(
    make_harness: Callable[..., Harness],
    join_ready: Callable[..., Awaitable[None]],
    clock: FakeClock,
    settle: Callable[..., Awaitable[None]],
) -> None:
    bad = {"fail_connect": [RtcConnectionError("down")] * 5}
    h = make_harness(adapter_kwargs=[{}, bad], reconnect_attempts=3)
    s = h.session
    await join_ready(s)
    h.adapter.simulate_disconnect()
    await settle(200)
    assert s.state is S.FAILED
    assert h.api.join_count == 4  # the first join + 3 reconnect attempts
    assert clock.sleeps == [1.0, 2.0]  # exponential, no sleep after the last attempt
    assert len(h.adapters) == 4
    await s.aclose()


async def test_reconnect_delay_is_capped(
    make_harness: Callable[..., Harness],
    join_ready: Callable[..., Awaitable[None]],
    clock: FakeClock,
    settle: Callable[..., Awaitable[None]],
) -> None:
    bad = {"fail_connect": [RtcConnectionError("down")] * 9}
    h = make_harness(
        adapter_kwargs=[{}, bad],
        reconnect_attempts=5,
        reconnect_base_delay=4.0,
        reconnect_max_delay=10.0,
    )
    await join_ready(h.session)
    h.adapter.simulate_disconnect()
    await settle(400)
    assert clock.sleeps == [4.0, 8.0, 10.0, 10.0]
    await h.session.aclose()


async def test_non_retryable_reconnect_errors_fail_immediately(
    make_harness: Callable[..., Harness],
    join_ready: Callable[..., Awaitable[None]],
    clock: FakeClock,
    settle: Callable[..., Awaitable[None]],
) -> None:
    api = MockLiveAPI()
    h = make_harness(api=api)
    await join_ready(h.session)
    api.fail_next_join(api_error(401, "invalid_token"))
    h.adapter.simulate_disconnect()
    await settle(100)
    assert h.session.state is S.FAILED
    assert clock.sleeps == []  # no point retrying bad credentials
    assert api.join_count == 1
    await h.session.aclose()


async def test_a_kick_discovered_while_reconnecting_stops_the_retries(
    make_harness: Callable[..., Harness],
    join_ready: Callable[..., Awaitable[None]],
    settle: Callable[..., Awaitable[None]],
) -> None:
    api = MockLiveAPI()
    h = make_harness(api=api)
    await join_ready(h.session)
    api.fail_next_join(api_error(403, "room_kicked", retry_after="600"))
    h.adapter.simulate_disconnect()
    await settle(100)
    assert h.session.state is S.KICKED
    assert h.session.rejoin_available_in == pytest.approx(600.0)
    assert api.join_count == 1
    await h.session.aclose()


async def test_a_room_that_is_gone_ends_the_session_instead_of_retrying(
    make_harness: Callable[..., Harness],
    join_ready: Callable[..., Awaitable[None]],
    settle: Callable[..., Awaitable[None]],
) -> None:
    api = MockLiveAPI()
    h = make_harness(api=api)
    await join_ready(h.session)
    api.fail_next_join(api_error(404, "room_not_found"))
    h.adapter.simulate_disconnect()
    await settle(100)
    assert h.session.state is S.ENDED
    await h.session.aclose()


async def test_losing_the_connection_while_waiting_for_ready_fails_that_attempt(
    make_harness: Callable[..., Harness], wait_state: Callable[..., Awaitable[None]]
) -> None:
    h = make_harness()
    s = h.session
    task = asyncio.create_task(s.join())
    await wait_state(s, S.WAITING_READY)
    h.adapter.simulate_disconnect("network")
    with pytest.raises(RtcConnectionError, match="lost while waiting"):
        await task
    assert s.state is S.FAILED
    assert ("leave", THREAD) in h.api.calls


async def test_playback_on_an_invalidated_audio_output_triggers_a_reconnect(
    make_harness: Callable[..., Harness],
    join_ready: Callable[..., Awaitable[None]],
    live_event: Callable[..., Event],
) -> None:
    h = make_harness()
    s = h.session
    await join_ready(s)
    sink = h.adapter.sink
    assert isinstance(sink, MockAudioSink)
    sink.fail_next_capture = AudioOutputError("InvalidState")
    playback = await s.play(tone())
    result = await playback.wait()
    assert isinstance(result.error, AudioOutputError)
    await _wait_new_adapter(h, 2)
    await _ready(s, live_event)
    await s.aclose()


# ============================================================================================ leave
async def test_leave_is_idempotent_and_releases_everything(
    make_harness: Callable[..., Harness], join_ready: Callable[..., Awaitable[None]]
) -> None:
    h = make_harness()
    s = h.session
    await join_ready(s)
    await asyncio.gather(s.leave(), s.leave(), s.leave())
    await s.leave()
    assert s.state is S.DISCONNECTED
    assert not s.is_active
    assert [c for c in h.api.calls if c[0] == "leave"] == [("leave", THREAD)]
    assert h.adapter.calls.count("disconnect") == 1
    assert s.player is None


async def test_leave_without_joining_does_nothing(make_harness: Callable[..., Harness]) -> None:
    h = make_harness()
    await h.session.leave()
    assert h.api.calls == []
    assert h.session.state is S.DISCONNECTED


async def test_leave_api_errors_are_swallowed(
    make_harness: Callable[..., Harness], join_ready: Callable[..., Awaitable[None]]
) -> None:
    h = make_harness()
    await join_ready(h.session)
    h.api.leave_error = api_error(404, "room_not_found")
    await h.session.leave()
    assert h.session.state is S.DISCONNECTED
    h2 = make_harness()
    await join_ready(h2.session)
    h2.api.leave_error = RuntimeError("socket exploded")
    await h2.session.leave()
    assert h2.session.state is S.DISCONNECTED


async def test_leave_interrupts_a_join_in_progress(
    make_harness: Callable[..., Harness], wait_state: Callable[..., Awaitable[None]]
) -> None:
    h = make_harness()
    s = h.session
    task = asyncio.create_task(s.join())
    await wait_state(s, S.WAITING_READY)
    await s.leave()
    with pytest.raises(RoomInterruptedError):
        await task
    assert s.state is S.DISCONNECTED
    assert [c for c in h.api.calls if c[0] == "leave"] == [("leave", THREAD)]
    assert h.adapter.calls == ["connect", "disconnect"]


async def test_leave_is_shielded_from_cancellation(
    make_harness: Callable[..., Harness], join_ready: Callable[..., Awaitable[None]]
) -> None:
    gate = asyncio.Event()

    class SlowLeaveAPI(MockLiveAPI):
        async def leave(self, thread_id: str) -> None:
            await gate.wait()
            await super().leave(thread_id)

    api = SlowLeaveAPI()
    h = make_harness(api=api)
    s = h.session
    await join_ready(s)
    waiter = asyncio.create_task(s.leave())
    for _ in range(20):
        await asyncio.sleep(0)
    waiter.cancel()
    with pytest.raises(asyncio.CancelledError):
        await waiter
    gate.set()
    await s.aclose()  # joins the shielded cleanup
    assert s.state is S.DISCONNECTED
    assert ("leave", THREAD) in api.calls
    assert "disconnect" in h.adapter.calls


async def test_cancelling_a_join_cleans_up(
    make_harness: Callable[..., Harness], wait_state: Callable[..., Awaitable[None]]
) -> None:
    h = make_harness()
    s = h.session
    task = asyncio.create_task(s.join())
    await wait_state(s, S.WAITING_READY)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert s.state is S.DISCONNECTED
    assert ("leave", THREAD) in h.api.calls
    assert h.adapter.calls == ["connect", "disconnect"]
    await s.aclose()


async def test_aclose_leaves_no_tasks_behind_and_blocks_further_use(
    make_harness: Callable[..., Harness],
    join_ready: Callable[..., Awaitable[None]],
    settle: Callable[..., Awaitable[None]],
) -> None:
    before = asyncio.all_tasks()
    h = make_harness()
    s = h.session
    await join_ready(s)
    await s.play(tone())
    h.adapter.simulate_disconnect()  # a reconnect is now running in the background
    await s.aclose()
    await s.aclose()
    await settle()
    assert s.closed
    assert asyncio.all_tasks() <= before | {asyncio.current_task()}  # type: ignore[arg-type]
    with pytest.raises(RoomSessionClosedError):
        await s.join()
    with pytest.raises(RoomSessionClosedError):
        await s.play(tone())


async def test_async_context_manager_joins_and_leaves(
    make_harness: Callable[..., Harness],
    live_event: Callable[..., Event],
    wait_state: Callable[..., Awaitable[None]],
) -> None:
    h = make_harness()
    s = h.session

    async def feed() -> None:
        await wait_state(s, S.WAITING_READY)
        await s.handle_event(live_event("room.ready"))

    feeder = asyncio.create_task(feed())
    async with s as joined:
        assert joined is s
        assert s.state is S.READY
    await feeder
    assert s.closed
    assert s.state is S.DISCONNECTED


# ============================================================================================ audio
async def test_play_requires_a_ready_room_and_closes_the_source(
    make_harness: Callable[..., Harness],
) -> None:
    h = make_harness()
    source = tone(0.1)
    with pytest.raises(RoomNotReadyError, match="DISCONNECTED"):
        await h.session.play(source)
    assert await source.read_frame() is None  # the source was closed, not leaked
    for control in (h.session.pause, h.session.resume):
        with pytest.raises(RoomNotReadyError):
            control()
    await h.session.stop_playback()  # harmless without a player


async def test_play_cycle_ready_playing_ready(
    make_harness: Callable[..., Harness],
    join_ready: Callable[..., Awaitable[None]],
    settle: Callable[..., Awaitable[None]],
) -> None:
    h = make_harness()
    s = h.session
    await join_ready(s)
    playback = await s.play(PCMSource(bytes(960 * 2 * 4), sample_rate=RATE))
    assert s.state is S.PLAYING
    result = await playback.wait()
    await settle()
    assert result.completed
    assert result.frames == 4
    assert s.state is S.READY  # back to READY when the track ends
    assert h.adapter.sink is not None
    assert h.adapter.sink.frame_count == 4

    again = await s.play(tone())  # replacing while playing keeps PLAYING
    other = await s.play(tone())
    assert s.state is S.PLAYING
    assert (await again.wait()).stopped
    await s.stop_playback()
    await settle()
    assert (await other.wait()).stopped
    assert s.state is S.READY
    await s.aclose()


async def test_pause_and_resume_pass_through(
    make_harness: Callable[..., Harness], join_ready: Callable[..., Awaitable[None]]
) -> None:
    h = make_harness()
    await join_ready(h.session)
    await h.session.play(tone())
    h.session.pause()
    assert h.session.player is not None
    assert h.session.player.state.value == "paused"
    assert h.adapter.sink is not None
    assert h.adapter.sink.clear_calls == 1
    h.session.resume()
    assert h.session.player.state.value == "playing"
    await h.session.aclose()


async def test_wrong_format_is_refused_and_the_room_stays_ready(
    make_harness: Callable[..., Harness], join_ready: Callable[..., Awaitable[None]]
) -> None:
    from AnarchyBots.live import AudioFormatError

    h = make_harness()
    await join_ready(h.session)
    with pytest.raises(AudioFormatError):
        await h.session.play(ToneSource(440.0, 0.1, sample_rate=16_000))
    assert h.session.state is S.READY
    await h.session.aclose()


async def test_file_source_uses_the_track_format(
    make_harness: Callable[..., Harness], tmp_path: Any
) -> None:
    import wave

    path = tmp_path / "x.wav"
    with wave.open(str(path), "wb") as handle:
        handle.setnchannels(1)
        handle.setsampwidth(2)
        handle.setframerate(RATE)
        handle.writeframes(bytes(960 * 2 * 3))
    h = make_harness()
    source = h.session.file_source(path)
    assert (source.sample_rate, source.channels) == (RATE, 1)
    await source.aclose()


# ======================================================================================== events
async def test_events_of_other_rooms_and_other_bots_are_ignored(
    make_harness: Callable[..., Harness],
    join_ready: Callable[..., Awaitable[None]],
    live_event: Callable[..., Event],
) -> None:
    h = make_harness()
    s = h.session
    await join_ready(s)
    seen: list[Event] = []
    s.add_room_event_listener(seen.append)
    assert await s.handle_event(live_event("room.kicked", thread_id="99999")) is False
    assert (
        await s.handle_event(
            live_event("room.kicked", bot_id="00000000-0000-4000-8000-000000000000")
        )
        is False
    )
    assert (
        await s.handle_event(live_event("message", thread_id=THREAD)) is False
    )  # not a room event
    assert await s.handle_event(live_event("ping")) is False
    assert s.state is S.READY
    assert seen == []
    await s.aclose()


async def test_participant_events_reach_listeners_and_listener_bugs_are_contained(
    make_harness: Callable[..., Harness],
    join_ready: Callable[..., Awaitable[None]],
    live_event: Callable[..., Event],
    caplog: pytest.LogCaptureFixture,
) -> None:
    h = make_harness()
    s = h.session
    await join_ready(s)
    seen: list[str] = []

    def bad(_: Event) -> None:
        raise RuntimeError("listener bug")

    s.add_room_event_listener(bad)
    remove = s.add_room_event_listener(lambda e: seen.append(e.type))
    with caplog.at_level("WARNING", logger="AnarchyBots.live.session"):
        for kind in ("room.join", "room.leave", "room.speaker"):
            assert await s.handle_event(live_event(kind)) is True
    assert seen == ["room.join", "room.leave", "room.speaker"]
    assert "room-event listener failed" in caplog.text
    remove()
    remove()
    await s.handle_event(live_event("room.join"))
    assert len(seen) == 3
    await s.aclose()


async def test_state_listeners_and_metrics(
    make_harness: Callable[..., Harness],
    join_ready: Callable[..., Awaitable[None]],
) -> None:
    from AnarchyBots.observability.labels import live_state_label
    from AnarchyBots.observability.metrics import LIVE_TRANSITIONS, InMemoryMetrics

    metrics = InMemoryMetrics()
    h = make_harness(metrics=metrics)
    changes: list[tuple[str, str]] = []
    h.session.add_state_listener(lambda t: changes.append((t.old.value, t.new.value)))
    await join_ready(h.session)
    assert changes == [
        ("DISCONNECTED", "JOINING"),
        ("JOINING", "CONNECTING"),
        ("CONNECTING", "WAITING_READY"),
        ("WAITING_READY", "READY"),
    ]
    labels = (live_state_label("DISCONNECTED"), live_state_label("JOINING"))
    assert metrics.counter(LIVE_TRANSITIONS, labels) == 1.0
    await h.session.aclose()


def test_expired_grants_are_a_documented_error_type() -> None:
    assert issubclass(GrantExpiredError, LiveRoomError)
