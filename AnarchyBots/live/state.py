"""The live-room state machine.

States (exactly the ones listed in the design): ``DISCONNECTED``, ``JOINING``, ``CONNECTING``,
``WAITING_READY``, ``READY``, ``PLAYING``, ``LEAVING``, ``KICKED``, ``ENDED``, ``FAILED``.

::

    DISCONNECTED --join--> JOINING --grant--> CONNECTING --connected--> WAITING_READY
                              |                  |                          |
                              |                  |                      room.ready
                              v                  v                          v
                           FAILED  <---------- FAILED                     READY <--> PLAYING
                              ^                                             |          |
    KICKED / ENDED / FAILED --+-- rejoin (JOINING) <-- connection lost -----+----------+
    (KICKED: only after the cooldown)         any active state --leave--> LEAVING --> DISCONNECTED
                                       any active state --room.kicked--> KICKED
                                       any active state --room.end-----> ENDED

The transition table is explicit; any other transition raises
:class:`~AnarchyBots.live.errors.InvalidRoomTransitionError`. Listener exceptions are logged and never
break the machine.
"""

from __future__ import annotations

import logging
from collections import deque
from dataclasses import dataclass
from enum import StrEnum
from types import MappingProxyType
from typing import TYPE_CHECKING, Final

from AnarchyBots.live.errors import InvalidRoomTransitionError
from AnarchyBots.utils.clock import Clock, SystemClock

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping

__all__ = [
    "ACTIVE_STATES",
    "ALLOWED_TRANSITIONS",
    "CONNECTED_STATES",
    "JOINABLE_STATES",
    "RoomState",
    "RoomStateMachine",
    "Transition",
]

_LOGGER: Final = logging.getLogger("AnarchyBots.live.state")


class RoomState(StrEnum):
    """Lifecycle of one bot in one live room."""

    DISCONNECTED = "DISCONNECTED"
    JOINING = "JOINING"
    CONNECTING = "CONNECTING"
    WAITING_READY = "WAITING_READY"
    READY = "READY"
    PLAYING = "PLAYING"
    LEAVING = "LEAVING"
    KICKED = "KICKED"
    ENDED = "ENDED"
    FAILED = "FAILED"


S = RoomState

#: Allowed transitions. ``X -> JOINING`` from a connected state is the reconnect path (always with a
#: fresh grant); from ``KICKED`` it is only reachable after the removal cooldown (the session
#: enforces that before asking the machine).
ALLOWED_TRANSITIONS: Final[Mapping[RoomState, frozenset[RoomState]]] = MappingProxyType(
    {
        S.DISCONNECTED: frozenset({S.JOINING}),
        S.JOINING: frozenset({S.CONNECTING, S.FAILED, S.KICKED, S.ENDED, S.LEAVING}),
        S.CONNECTING: frozenset(
            {S.WAITING_READY, S.FAILED, S.KICKED, S.ENDED, S.LEAVING, S.JOINING}
        ),
        S.WAITING_READY: frozenset({S.READY, S.FAILED, S.KICKED, S.ENDED, S.LEAVING, S.JOINING}),
        S.READY: frozenset({S.PLAYING, S.FAILED, S.KICKED, S.ENDED, S.LEAVING, S.JOINING}),
        S.PLAYING: frozenset({S.READY, S.FAILED, S.KICKED, S.ENDED, S.LEAVING, S.JOINING}),
        S.LEAVING: frozenset({S.DISCONNECTED, S.FAILED}),
        S.KICKED: frozenset({S.JOINING, S.DISCONNECTED}),
        S.ENDED: frozenset({S.JOINING, S.DISCONNECTED}),
        S.FAILED: frozenset({S.JOINING, S.DISCONNECTED}),
    }
)

#: States in which the bot is (or is becoming) a member of the room: they count toward the 3-room cap.
ACTIVE_STATES: Final = frozenset(
    {S.JOINING, S.CONNECTING, S.WAITING_READY, S.READY, S.PLAYING, S.LEAVING}
)
#: States with a live RTC connection (or one being established).
CONNECTED_STATES: Final = frozenset({S.CONNECTING, S.WAITING_READY, S.READY, S.PLAYING})
#: States from which an explicit ``join()`` / ``rejoin()`` is accepted.
JOINABLE_STATES: Final = frozenset({S.DISCONNECTED, S.KICKED, S.ENDED, S.FAILED})


@dataclass(frozen=True, slots=True)
class Transition:
    """One recorded state change."""

    old: RoomState
    new: RoomState
    reason: str | None
    at: float
    """Monotonic timestamp of the injected clock."""


class RoomStateMachine:
    """Validates and records :class:`RoomState` transitions.

    Not thread-safe by design: a session drives it from a single event loop.
    """

    __slots__ = ("_clock", "_history", "_listeners", "_state")

    def __init__(
        self,
        *,
        initial: RoomState = RoomState.DISCONNECTED,
        clock: Clock | None = None,
        history_size: int = 32,
    ) -> None:
        self._state = initial
        self._clock: Clock = clock or SystemClock()
        self._history: deque[Transition] = deque(maxlen=max(1, history_size))
        self._listeners: list[Callable[[Transition], None]] = []

    @property
    def state(self) -> RoomState:
        """The current state."""
        return self._state

    @property
    def history(self) -> tuple[Transition, ...]:
        """The most recent transitions (bounded), oldest first."""
        return tuple(self._history)

    def can_transition(self, new: RoomState) -> bool:
        """Whether ``current -> new`` is in the table."""
        return new in ALLOWED_TRANSITIONS[self._state]

    def add_listener(self, listener: Callable[[Transition], None]) -> Callable[[], None]:
        """Register a state-change callback; returns a function that unregisters it."""
        self._listeners.append(listener)

        def remove() -> None:
            if listener in self._listeners:
                self._listeners.remove(listener)

        return remove

    def transition(self, new: RoomState, *, reason: str | None = None) -> Transition:
        """Move to ``new`` or raise :class:`InvalidRoomTransitionError`."""
        old = self._state
        if new not in ALLOWED_TRANSITIONS[old]:
            raise InvalidRoomTransitionError(old, new)
        self._state = new
        record = Transition(old=old, new=new, reason=reason, at=self._clock.monotonic())
        self._history.append(record)
        for listener in tuple(self._listeners):
            try:
                listener(record)
            except Exception:
                _LOGGER.warning(
                    "live-room state listener failed (%s -> %s)",
                    old.value,
                    new.value,
                    exc_info=True,
                )
        return record

    def __repr__(self) -> str:
        return f"RoomStateMachine(state={self._state.value})"
