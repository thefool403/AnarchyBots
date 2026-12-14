"""Errors raised by the community live-room / audio subsystem.

Every class derives from :class:`AnarchyBots.exceptions.LiveRoomError` so an application can catch
``LiveRoomError`` to handle all local live-room problems (and, because the API-level causes
``room_not_found`` / ``room_kicked`` / ``too_many_rooms`` / ``live_unavailable`` also derive from it,
the server-reported ones too).

None of these messages contain LiveKit grants, tokens or full file-system paths.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from AnarchyBots.exceptions import LiveRoomError, MissingDependencyError

if TYPE_CHECKING:
    from AnarchyBots.live.state import RoomState

__all__ = [
    "AudioFormatError",
    "AudioOutputError",
    "AudioSourceError",
    "FFmpegError",
    "FFmpegNotFoundError",
    "GrantExpiredError",
    "InvalidRoomTransitionError",
    "PlaylistFullError",
    "RejoinCooldownError",
    "RoomInterruptedError",
    "RoomLimitError",
    "RoomNotReadyError",
    "RoomReadyTimeoutError",
    "RoomSessionClosedError",
    "RtcConnectionError",
]


class InvalidRoomTransitionError(LiveRoomError):
    """The room state machine was asked to make a transition the table does not allow."""

    from_state: RoomState
    to_state: RoomState

    def __init__(self, from_state: RoomState, to_state: RoomState) -> None:
        super().__init__(f"Invalid live-room transition {from_state.value} -> {to_state.value}")
        self.from_state = from_state
        self.to_state = to_state


class RoomNotReadyError(LiveRoomError):
    """Audio was requested before the documented ``room.ready`` event authorised publishing."""


class RoomReadyTimeoutError(LiveRoomError):
    """``room.ready`` did not arrive within :attr:`LiveConfig.ready_timeout`."""


class RoomInterruptedError(LiveRoomError):
    """An in-flight join/reconnect was interrupted (kicked, room ended, left or closed)."""


class RoomSessionClosedError(LiveRoomError):
    """The session was used after :meth:`LiveRoomSession.aclose`."""


class RoomLimitError(LiveRoomError):
    """The local cap on concurrent rooms (``LiveConfig.max_rooms``, upstream: 3) was reached.

    The server enforces the same limit and answers ``too_many_rooms`` (see
    :class:`AnarchyBots.exceptions.TooManyRoomsError`); this error is raised *before* any request.
    """


class RejoinCooldownError(LiveRoomError):
    """The bot was removed by the host and may not return yet (upstream: 30 minutes).

    Attributes:
        thread_id: The room the bot was removed from.
        remaining: Seconds until rejoining is allowed again.
    """

    thread_id: str
    remaining: float

    def __init__(self, thread_id: str, remaining: float) -> None:
        super().__init__(
            f"The host removed the bot from room {thread_id}; it cannot rejoin for "
            f"another {max(remaining, 0.0):.0f} s."
        )
        self.thread_id = thread_id
        self.remaining = max(remaining, 0.0)


class GrantExpiredError(LiveRoomError):
    """A LiveKit grant was expired or had already been used (grants are single-use, 60 s)."""


class RtcConnectionError(LiveRoomError):
    """Connecting to / publishing through the RTC backend failed."""


class AudioOutputError(LiveRoomError):
    """The RTC audio output became invalid (e.g. a disposed LiveKit source): reconnect needed."""


class AudioSourceError(LiveRoomError):
    """An audio source is unusable or unsafe (URL, device, outside ``base_dir``, bad file...)."""


class AudioFormatError(AudioSourceError):
    """An audio source does not match the published track format (rate/channels/sample width)."""


class FFmpegError(AudioSourceError):
    """FFmpeg failed to decode an input, produced no audio, stalled or exited abnormally."""


class FFmpegNotFoundError(MissingDependencyError, LiveRoomError):
    """The FFmpeg executable is not installed / not found (optional dependency)."""


class PlaylistFullError(LiveRoomError):
    """The bounded playback queue is full."""
