"""Property test: arbitrary event/action sequences can never break the session's safety invariants."""

from __future__ import annotations

import asyncio
import contextlib
from datetime import UTC, datetime
from typing import Any

from hypothesis import HealthCheck, example, given, settings
from hypothesis import strategies as st

from AnarchyBots.config import LiveConfig
from AnarchyBots.events import parse_event
from AnarchyBots.exceptions import LiveRoomError
from AnarchyBots.live import (
    LiveRoomSession,
    MockLiveAPI,
    MockRtcAdapter,
    RejoinCooldownError,
    RoomState,
    ToneSource,
)
from AnarchyBots.testing.clock import FakeClock
from AnarchyBots.testing.factories import SAMPLE_BOT_ID, make_event

THREAD = "48213"
KINDS = [
    "room.ready",
    "room.kicked",
    "room.end",
    "room.join",
    "room.leave",
    "room.speaker",
    "message",
    "ping",
]
TARGETS = ["mine", "other_thread", "other_bot"]
AGES = [0.0, 5.0, 3600.0]
ACTIONS = [
    "event",
    "event",
    "event",
    "join_ready",
    "join_ready",
    "join_ready",
    "advance",
    "disconnect",
    "leave",
    "play",
    "join",
    "rejoin",
    "pause",
]

step = st.tuples(
    st.sampled_from(ACTIONS),
    st.sampled_from(KINDS),
    st.sampled_from(TARGETS),
    st.sampled_from(AGES),
    st.sampled_from([1.0, 59.0, 900.0, 1801.0]),
)


async def scenario(steps: list[tuple[str, str, str, float, float]]) -> None:
    clock = FakeClock()
    api = MockLiveAPI(bot_id=SAMPLE_BOT_ID)
    adapters: list[MockRtcAdapter] = []

    def factory() -> MockRtcAdapter:
        adapter = MockRtcAdapter()
        adapters.append(adapter)
        return adapter

    session = LiveRoomSession(
        SAMPLE_BOT_ID,
        THREAD,
        api,
        factory,
        LiveConfig(ready_timeout=0.02),
        clock=clock,
        reconnect_attempts=2,
    )
    ready_accepted = 0
    cooldown_until = 0.0
    tasks_before = asyncio.all_tasks()

    def build(kind: str, target: str, age: float) -> Any:
        stamp = datetime.fromtimestamp(clock.time() - age, UTC).isoformat(timespec="milliseconds")
        other_bot = "00000000-0000-4000-8000-0000000000cc"
        return parse_event(
            make_event(
                kind,
                bot_id=other_bot if target == "other_bot" else SAMPLE_BOT_ID,
                thread_id="99999" if target == "other_thread" else THREAD,
                event_time=stamp.replace("+00:00", "Z"),
            )
        )

    for action, kind, target, age, seconds in steps:
        if action == "event":
            accepted = await asyncio.wait_for(session.handle_event(build(kind, target, age)), 3)
            if accepted and kind == "room.ready":
                ready_accepted += 1
            if accepted and kind == "room.kicked":
                cooldown_until = max(cooldown_until, clock.monotonic() + 1800.0)
        elif action == "advance":
            clock.advance(seconds)
        elif action == "disconnect" and adapters:
            adapters[-1].simulate_disconnect("fuzz")
            await asyncio.sleep(0)
        elif action == "leave":
            await asyncio.wait_for(session.leave(), 3)
        elif action == "play":
            with contextlib.suppress(LiveRoomError):
                await session.play(ToneSource(440.0, 0.2, sample_rate=48_000, channels=1))
        elif action == "pause":
            with contextlib.suppress(LiveRoomError):
                session.pause()
        elif action == "join_ready":
            # a join that is sent room.ready as soon as it waits for it (the normal happy path)
            task = asyncio.ensure_future(session.join())
            for _ in range(200):
                if task.done() or session.state is RoomState.WAITING_READY:
                    break
                await asyncio.sleep(0)
            if session.state is RoomState.WAITING_READY and await session.handle_event(
                build("room.ready", "mine", 0.0)
            ):
                ready_accepted += 1
            try:
                await asyncio.wait_for(task, 30)
            except RejoinCooldownError:
                assert clock.monotonic() < cooldown_until
            except LiveRoomError:
                pass
            else:
                assert clock.monotonic() >= cooldown_until
        elif action in ("join", "rejoin"):
            try:
                await asyncio.wait_for(getattr(session, action)(), 3)
            except RejoinCooldownError:
                assert clock.monotonic() < cooldown_until  # only ever refused inside the cooldown
            except LiveRoomError:
                pass
            else:
                # a join may only succeed once the removal cooldown is over
                assert clock.monotonic() >= cooldown_until
        # invariants after every step
        assert isinstance(session.state, RoomState)
        if session.state in (RoomState.READY, RoomState.PLAYING):
            assert session.player is not None
        if ready_accepted == 0:
            assert all("publish" not in a.calls for a in adapters)  # never before room.ready
        for adapter in adapters:
            assert adapter.calls.count("connect") <= 1  # grants are single-use
        identities = [i for a in adapters for i in a.identities]
        assert len(identities) == len(set(identities))

    await session.aclose()
    assert session.state is RoomState.DISCONNECTED
    assert not session.is_active
    for _ in range(5):
        await asyncio.sleep(0)
    assert asyncio.all_tasks() <= tasks_before | {asyncio.current_task()}  # type: ignore[arg-type]
    assert all("disconnect" in a.calls for a in adapters if "connect" in a.calls)


HAPPY_PATH = [
    ("join_ready", "room.ready", "mine", 0.0, 1.0),
    ("play", "room.ready", "mine", 0.0, 1.0),
    ("event", "room.kicked", "mine", 0.0, 1.0),
    ("join_ready", "room.ready", "mine", 0.0, 1.0),  # refused: cooldown
    ("advance", "room.ready", "mine", 0.0, 900.0),
    ("join_ready", "room.ready", "mine", 0.0, 1.0),  # still refused
    ("advance", "room.ready", "mine", 0.0, 1801.0),
    ("join_ready", "room.ready", "mine", 0.0, 1.0),  # allowed again
    ("play", "room.ready", "mine", 0.0, 1.0),
    ("disconnect", "room.ready", "mine", 0.0, 1.0),  # reconnect path
    ("event", "room.end", "mine", 0.0, 1.0),
    ("leave", "room.ready", "mine", 0.0, 1.0),
]
SPOOFS = [
    ("join_ready", "room.ready", "mine", 0.0, 1.0),
    ("event", "room.kicked", "other_bot", 0.0, 1.0),
    ("event", "room.end", "other_thread", 0.0, 1.0),
    ("event", "room.kicked", "mine", 3600.0, 1.0),  # stale
    ("play", "room.ready", "mine", 0.0, 1.0),
]


@settings(
    max_examples=120,
    deadline=None,
    suppress_health_check=[HealthCheck.too_slow, HealthCheck.function_scoped_fixture],
)
@example(HAPPY_PATH)
@example(SPOOFS)
@given(st.lists(step, max_size=14))
def test_arbitrary_sequences_keep_the_safety_invariants(
    steps: list[tuple[str, str, str, float, float]],
) -> None:
    asyncio.run(scenario(steps))
