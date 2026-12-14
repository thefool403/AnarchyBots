"""In-memory fakes for the live subsystem: use them in your own tests and for dry runs.

* :class:`MockRtcAdapter` / :class:`MockAudioSink` implement :class:`~AnarchyBots.live.adapter.RtcAdapter`
  without any network or LiveKit. Every call is recorded in ``adapter.calls`` (ordered), so tests can
  assert that nothing is published before ``room.ready``.
* :class:`MockLiveAPI` implements :class:`~AnarchyBots.live.adapter.LiveAPI`: it hands out synthetic
  grants (``anb``-free, obviously fake) and can be scripted to fail.

None of the fakes logs or records grant tokens (only their ``identity``).
"""

from __future__ import annotations

import asyncio
from collections import deque
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Final

from pydantic import SecretStr

from AnarchyBots.live.errors import AudioOutputError, RtcConnectionError
from AnarchyBots.models.live import LiveGrant, LiveRoom

if TYPE_CHECKING:
    from collections.abc import Callable

    from AnarchyBots.live.adapter import DisconnectCallback
    from AnarchyBots.live.audio import AudioFrame

__all__ = ["MockAudioSink", "MockLiveAPI", "MockRtcAdapter"]

# An obviously fake placeholder, not a credential: the mock never talks to LiveKit.
_FAKE_JWT: Final = "mock-token-not-a-real-jwt"


class MockAudioSink:
    """Records frames instead of transmitting them. Not paced (the player sleeps on its clock)."""

    def __init__(
        self,
        sample_rate: int,
        channels: int,
        *,
        paced: bool = False,
        max_recorded_frames: int = 10_000,
    ) -> None:
        self._sample_rate = sample_rate
        self._channels = channels
        self._paced = paced
        self.frames: deque[AudioFrame] = deque(maxlen=max_recorded_frames)
        self.frame_count = 0
        self.clear_calls = 0
        self.playout_waits = 0
        self.closed = False
        self.fail_next_capture: BaseException | None = None
        self.capture_hook: Callable[[AudioFrame], None] | None = None

    @property
    def sample_rate(self) -> int:
        return self._sample_rate

    @property
    def channels(self) -> int:
        return self._channels

    @property
    def paced(self) -> bool:
        return self._paced

    async def capture_frame(self, frame: AudioFrame) -> None:
        if self.closed:
            raise AudioOutputError("The mock audio sink is closed")
        if self.fail_next_capture is not None:
            exc, self.fail_next_capture = self.fail_next_capture, None
            raise exc
        self.frames.append(frame)
        self.frame_count += 1
        if self.capture_hook is not None:
            self.capture_hook(frame)
        await asyncio.sleep(0)

    def clear_queue(self) -> None:
        self.clear_calls += 1

    async def wait_for_playout(self) -> None:
        self.playout_waits += 1

    async def aclose(self) -> None:
        self.closed = True


class MockRtcAdapter:
    """A scriptable RTC backend.

    Args:
        fail_connect: Raised by :meth:`connect` (once per entry; pass a list for several failures).
        publish_failures: Number of initial ``publish_audio`` calls that fail (models the short window in
            which Anarchy has not enabled publishing yet).
        connect_delay: Seconds ``connect`` takes (real ``asyncio.sleep``).
        paced_sink: Whether the sinks it creates claim back-pressure.
    """

    def __init__(
        self,
        *,
        fail_connect: BaseException | list[BaseException] | None = None,
        publish_failures: int = 0,
        connect_delay: float = 0.0,
        paced_sink: bool = False,
    ) -> None:
        self.calls: list[str] = []
        self.identities: list[str] = []
        self.sinks: list[MockAudioSink] = []
        self._fail_connect: list[BaseException] = (
            []
            if fail_connect is None
            else fail_connect
            if isinstance(fail_connect, list)
            else [fail_connect]
        )
        self._publish_failures = publish_failures
        self._connect_delay = connect_delay
        self._paced = paced_sink
        self._callback: DisconnectCallback | None = None
        self._connected = False
        self._published = False
        self._connect_attempted = False
        self._disconnect_recorded = False

    @property
    def connected(self) -> bool:
        return self._connected

    @property
    def sink(self) -> MockAudioSink | None:
        """The most recently published sink."""
        return self.sinks[-1] if self.sinks else None

    def set_disconnect_callback(self, callback: DisconnectCallback | None) -> None:
        self._callback = callback

    async def connect(self, grant: LiveGrant) -> None:
        self.calls.append("connect")
        self._connect_attempted = True
        self.identities.append(grant.identity)
        if self._connect_delay:
            await asyncio.sleep(self._connect_delay)
        if self._fail_connect:
            raise self._fail_connect.pop(0)
        self._connected = True

    async def publish_audio(self, *, sample_rate: int, channels: int) -> MockAudioSink:
        self.calls.append("publish")
        if not self._connected:
            raise RtcConnectionError("Not connected")
        if self._publish_failures > 0:
            self._publish_failures -= 1
            raise RtcConnectionError("Publishing is not enabled yet")
        sink = MockAudioSink(sample_rate, channels, paced=self._paced)
        self.sinks.append(sink)
        self._published = True
        return sink

    async def unpublish(self) -> None:
        if self._published:
            self.calls.append("unpublish")
            self._published = False

    async def disconnect(self) -> None:
        # Recorded once per adapter, even if the connection had already been lost: tests need to see
        # that the session released it.
        if self._connect_attempted and not self._disconnect_recorded:
            self.calls.append("disconnect")
            self._disconnect_recorded = True
        self._connected = False

    def simulate_disconnect(self, reason: str | None = "mock") -> None:
        """Pretend the connection dropped unexpectedly (invokes the registered callback)."""
        self._connected = False
        self.calls.append("lost")
        if self._callback is not None:
            self._callback(reason)


def _fresh_grant(identity: str) -> LiveGrant:
    return LiveGrant(
        url="wss://livekit.invalid/mock",
        token=SecretStr(_FAKE_JWT),
        identity=identity,
        received_at=datetime.now(UTC),
    )


class MockLiveAPI:
    """A fake ``client.live`` (list/join/leave) with scriptable failures.

    Args:
        bot_id: Used to build grant identities like the real ones (``bot:<id>:<n>``).
        rooms: The rooms ``list_rooms`` returns.
    """

    def __init__(self, bot_id: str = "bot-1", rooms: list[LiveRoom] | None = None) -> None:
        self._bot_id = bot_id
        self.rooms: list[LiveRoom] = list(rooms or [])
        self.calls: list[tuple[str, str | None]] = []
        self.join_count = 0
        self._join_errors: deque[BaseException] = deque()
        self.leave_error: BaseException | None = None
        self.join_delay = 0.0

    def fail_next_join(self, *errors: BaseException) -> None:
        """Make the next ``join`` calls raise ``errors`` in order."""
        self._join_errors.extend(errors)

    async def list_rooms(self) -> list[LiveRoom]:
        self.calls.append(("list_rooms", None))
        return list(self.rooms)

    async def join(self, thread_id: str) -> LiveGrant:
        self.calls.append(("join", thread_id))
        if self.join_delay:
            await asyncio.sleep(self.join_delay)
        if self._join_errors:
            raise self._join_errors.popleft()
        self.join_count += 1
        return _fresh_grant(f"bot:{self._bot_id}:{self.join_count:012x}")

    async def leave(self, thread_id: str) -> None:
        self.calls.append(("leave", thread_id))
        if self.leave_error is not None:
            raise self.leave_error
