"""The room state machine: exact states, explicit transition table, listeners."""

from __future__ import annotations

import itertools

import pytest
from hypothesis import given
from hypothesis import strategies as st

from AnarchyBots.live import (
    ACTIVE_STATES,
    ALLOWED_TRANSITIONS,
    CONNECTED_STATES,
    JOINABLE_STATES,
    InvalidRoomTransitionError,
    RoomState,
    RoomStateMachine,
)
from AnarchyBots.live.errors import InvalidRoomTransitionError as DirectError
from AnarchyBots.testing.clock import FakeClock

S = RoomState


def test_states_are_exactly_the_designed_ten() -> None:
    assert [s.name for s in RoomState] == [
        "DISCONNECTED",
        "JOINING",
        "CONNECTING",
        "WAITING_READY",
        "READY",
        "PLAYING",
        "LEAVING",
        "KICKED",
        "ENDED",
        "FAILED",
    ]
    assert all(s.value == s.name for s in RoomState)
    assert InvalidRoomTransitionError is DirectError


def test_table_covers_every_state() -> None:
    assert set(ALLOWED_TRANSITIONS) == set(RoomState)
    # nothing transitions to itself
    assert all(s not in targets for s, targets in ALLOWED_TRANSITIONS.items())


def test_state_groups() -> None:
    assert S.DISCONNECTED not in ACTIVE_STATES
    assert S.KICKED not in ACTIVE_STATES  # a removed bot no longer holds a room slot
    assert {S.READY, S.PLAYING, S.JOINING, S.LEAVING} <= ACTIVE_STATES
    assert {S.CONNECTING, S.WAITING_READY, S.READY, S.PLAYING} == CONNECTED_STATES
    assert {S.DISCONNECTED, S.KICKED, S.ENDED, S.FAILED} == JOINABLE_STATES


@pytest.mark.parametrize(
    ("old", "new"),
    [(o, n) for o, n in itertools.product(RoomState, RoomState)],
    ids=lambda s: s.name,
)
def test_every_pair_matches_the_table(old: RoomState, new: RoomState) -> None:
    machine = RoomStateMachine(initial=old)
    allowed = new in ALLOWED_TRANSITIONS[old]
    assert machine.can_transition(new) is allowed
    if allowed:
        record = machine.transition(new, reason="x")
        assert (record.old, record.new, record.reason) == (old, new, "x")
        assert machine.state is new
    else:
        with pytest.raises(InvalidRoomTransitionError) as info:
            machine.transition(new)
        assert info.value.from_state is old
        assert info.value.to_state is new
        assert machine.state is old  # unchanged on error


def test_happy_path_and_history_is_bounded() -> None:
    clock = FakeClock()
    machine = RoomStateMachine(clock=clock, history_size=3)
    for state in (S.JOINING, S.CONNECTING, S.WAITING_READY, S.READY, S.PLAYING):
        clock.advance(1)
        machine.transition(state)
    assert [t.new for t in machine.history] == [S.WAITING_READY, S.READY, S.PLAYING]
    assert [t.at for t in machine.history] == [3.0, 4.0, 5.0]
    assert repr(machine) == "RoomStateMachine(state=PLAYING)"


def test_kicked_cannot_play_or_become_ready() -> None:
    machine = RoomStateMachine(initial=S.KICKED)
    for bad in (S.READY, S.PLAYING, S.CONNECTING, S.WAITING_READY):
        assert not machine.can_transition(bad)


def test_listeners_are_notified_and_failures_do_not_break_the_machine(
    caplog: pytest.LogCaptureFixture,
) -> None:
    machine = RoomStateMachine()
    seen: list[tuple[RoomState, RoomState]] = []

    def good(t: object) -> None:
        seen.append((t.old, t.new))  # type: ignore[attr-defined]

    def bad(_: object) -> None:
        raise RuntimeError("listener bug")

    machine.add_listener(bad)
    remove = machine.add_listener(good)
    with caplog.at_level("WARNING", logger="AnarchyBots.live.state"):
        machine.transition(S.JOINING)
    assert seen == [(S.DISCONNECTED, S.JOINING)]
    assert "state listener failed" in caplog.text
    remove()
    remove()  # idempotent
    machine.transition(S.CONNECTING)
    assert len(seen) == 1


@given(st.lists(st.sampled_from(list(RoomState)), max_size=60))
def test_random_walks_never_leave_the_table(targets: list[RoomState]) -> None:
    machine = RoomStateMachine()
    for target in targets:
        before = machine.state
        try:
            machine.transition(target)
        except InvalidRoomTransitionError:
            assert target not in ALLOWED_TRANSITIONS[before]
            assert machine.state is before
        else:
            assert target in ALLOWED_TRANSITIONS[before]
            assert machine.state is target
