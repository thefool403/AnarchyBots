"""LiveKit implementation of :class:`~AnarchyBots.live.adapter.RtcAdapter` (optional ``[live]`` extra).

``pip install "AnarchyBots[live]"`` installs the ``livekit`` package (``livekit.rtc``). The import is
lazy: importing this module never imports LiveKit, only *constructing* :class:`LiveKitAdapter` does, and
a missing package raises :class:`~AnarchyBots.exceptions.MissingDependencyError` with the exact pip
command (before any grant is requested).

What the adapter does - and deliberately does not do:

* connects with ``auto_subscribe=False``: **no remote track is ever subscribed**, so no user audio is
  received, decoded or recorded; no data channel is used;
* publishes exactly **one** local audio track with source ``SOURCE_MICROPHONE`` (the only thing the
  upstream grant allows);
* never reconnects by itself: a lost connection is reported through the disconnect callback and the
  session re-joins through the REST API for a **fresh** grant;
* never logs or stringifies the grant; error messages carry the exception *type* only.

Native-library note: ``livekit`` ships a Rust FFI library (prebuilt wheels for Windows, macOS and
Linux on the supported CPython versions; no wheel for exotic platforms such as musl/Alpine on some
releases). Audio needs no sound card: the track is fed from memory.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from typing import TYPE_CHECKING, Any, Final
from urllib.parse import urlsplit

from AnarchyBots.live.errors import AudioOutputError, RtcConnectionError
from AnarchyBots.utils.optional import require

if TYPE_CHECKING:
    from AnarchyBots.live.adapter import DisconnectCallback
    from AnarchyBots.live.audio import AudioFrame, AudioSink
    from AnarchyBots.models.live import LiveGrant

__all__ = ["LiveKitAdapter", "LiveKitAudioSink", "check_grant_url"]

_LOGGER: Final = logging.getLogger("AnarchyBots.live.livekit")
_TRACK_NAME: Final = "anarchy-bot-audio"
_MAX_URL_CHARS: Final = 2048


def _grant_url_problem(url: str, *, allow_insecure_ws: bool) -> str | None:
    """Why ``url`` is unacceptable, or ``None`` when it is fine."""
    if not url or len(url) > _MAX_URL_CHARS or any(ord(c) <= 0x20 or ord(c) == 0x7F for c in url):
        return "malformed"
    try:
        parts = urlsplit(url)
        host = parts.hostname
        has_userinfo = parts.username is not None or "@" in parts.netloc
    except ValueError:
        return "malformed"
    allowed = {"wss", "ws"} if allow_insecure_ws else {"wss"}
    if parts.scheme.lower() not in allowed:
        return "scheme is not wss"
    if not host:
        return "no host"
    if has_userinfo:
        return "embedded credentials"
    return None


def check_grant_url(url: str, *, allow_insecure_ws: bool = False) -> None:
    """Refuse a LiveKit URL that is not a plain ``wss://host[:port][/path]`` (``ws://`` only on opt-in).

    The URL arrives in the server's join answer. It is only as trustworthy as that answer, so before the
    SDK dials it: right scheme, a host, no embedded credentials, no whitespace/control characters, bounded
    length. Nothing about the URL (it may carry credentials) is echoed in the error.

    Raises:
        RtcConnectionError: the URL is not acceptable.
    """
    problem = _grant_url_problem(url, allow_insecure_ws=allow_insecure_ws)
    if problem is not None:
        raise RtcConnectionError(f"Refusing the LiveKit URL from the join answer ({problem})")


_QUEUE_MS: Final = 1000


def _is_invalid_source(exc: BaseException) -> bool:
    """LiveKit invalidates an audio source after a reconnect/dispose: the track must be re-published."""
    text = str(exc).casefold()
    return "invalidstate" in text or "failed to capture frame" in text


class LiveKitAudioSink:
    """Wraps a ``livekit.rtc.AudioSource``: ``capture_frame`` applies real-time back-pressure."""

    def __init__(self, rtc: Any, source: Any, sample_rate: int, channels: int) -> None:
        self._rtc = rtc
        self._source = source
        self._sample_rate = sample_rate
        self._channels = channels
        self._closed = False

    @property
    def sample_rate(self) -> int:
        return self._sample_rate

    @property
    def channels(self) -> int:
        return self._channels

    @property
    def paced(self) -> bool:
        return True

    async def capture_frame(self, frame: AudioFrame) -> None:
        if self._closed:
            raise AudioOutputError("The LiveKit audio source is closed")
        rtc_frame = self._rtc.AudioFrame(
            frame.samples, frame.sample_rate, frame.channels, frame.samples_per_channel
        )
        try:
            await self._source.capture_frame(rtc_frame)
        except Exception as exc:
            if _is_invalid_source(exc):
                raise AudioOutputError(
                    "LiveKit invalidated the audio source; the room must be re-joined"
                ) from exc
            raise

    def clear_queue(self) -> None:
        if not self._closed:
            with contextlib.suppress(Exception):
                self._source.clear_queue()

    async def wait_for_playout(self) -> None:
        if not self._closed:
            await self._source.wait_for_playout()

    async def aclose(self) -> None:
        if self._closed:
            return
        self._closed = True
        with contextlib.suppress(Exception):
            await self._source.aclose()


class LiveKitAdapter:
    """One LiveKit room connection (create a new adapter per connection attempt).

    Args:
        rtc_module: The ``livekit.rtc`` module; only for tests (defaults to a lazy import).
        queue_ms: Size of the LiveKit audio source buffer in milliseconds.
        allow_insecure_ws: Also accept a plain ``ws://`` grant URL (local development against your own
            LiveKit server only). The default accepts ``wss://`` only.
    """

    def __init__(
        self,
        *,
        rtc_module: Any | None = None,
        queue_ms: int = _QUEUE_MS,
        allow_insecure_ws: bool = False,
    ) -> None:
        self._rtc: Any = rtc_module or require("livekit.rtc", extra="live", package="livekit")
        self._queue_ms = queue_ms
        self._allow_insecure_ws = allow_insecure_ws
        self._room: Any | None = None
        self._publication: Any | None = None
        self._sink: LiveKitAudioSink | None = None
        self._callback: DisconnectCallback | None = None
        self._connected = False
        self._closing = False

    @property
    def connected(self) -> bool:
        return self._connected

    def set_disconnect_callback(self, callback: DisconnectCallback | None) -> None:
        self._callback = callback

    def _on_disconnected(self, reason: Any = None) -> None:
        was_connected, self._connected = self._connected, False
        if self._closing or not was_connected:
            return
        callback = self._callback
        if callback is None:
            return
        try:
            callback(self._reason_tag(reason))
        except Exception:
            _LOGGER.warning("disconnect callback failed", exc_info=True)

    def _reason_tag(self, reason: Any) -> str | None:
        if reason is None:
            return None
        try:
            return str(self._rtc.DisconnectReason.Name(reason)).lower()
        except Exception:
            return type(reason).__name__.lower()

    async def connect(self, grant: LiveGrant) -> None:
        if self._room is not None:
            raise RtcConnectionError("This adapter already has a connection; create a new one")
        check_grant_url(grant.url, allow_insecure_ws=self._allow_insecure_ws)
        room = self._rtc.Room()
        room.on("disconnected", self._on_disconnected)
        options = self._rtc.RoomOptions(auto_subscribe=False, dynacast=False)
        self._room = room
        try:
            await room.connect(grant.url, grant.reveal_token(), options)
        except asyncio.CancelledError:
            await self._safe_disconnect()
            raise
        except Exception as exc:
            await self._safe_disconnect()
            raise RtcConnectionError(
                f"Could not connect to the LiveKit room ({type(exc).__name__})"
            ) from exc
        self._connected = True

    async def publish_audio(self, *, sample_rate: int, channels: int) -> AudioSink:
        room = self._room
        if room is None or not self._connected:
            raise RtcConnectionError("Not connected to a LiveKit room")
        if self._sink is not None:
            raise RtcConnectionError("An audio track is already published")
        rtc = self._rtc
        source = rtc.AudioSource(sample_rate, channels, queue_size_ms=self._queue_ms)
        track = rtc.LocalAudioTrack.create_audio_track(_TRACK_NAME, source)
        options = rtc.TrackPublishOptions(source=rtc.TrackSource.SOURCE_MICROPHONE)
        try:
            self._publication = await room.local_participant.publish_track(track, options)
        except Exception as exc:
            with contextlib.suppress(Exception):
                await source.aclose()
            raise RtcConnectionError(
                f"Publishing the audio track was refused ({type(exc).__name__})"
            ) from exc
        self._sink = LiveKitAudioSink(rtc, source, sample_rate, channels)
        return self._sink

    async def unpublish(self) -> None:
        sink, self._sink = self._sink, None
        publication, self._publication = self._publication, None
        if sink is not None:
            await sink.aclose()
        room = self._room
        if room is not None and publication is not None:
            with contextlib.suppress(Exception):
                await room.local_participant.unpublish_track(publication.sid)

    async def disconnect(self) -> None:
        self._closing = True
        await self.unpublish()
        await self._safe_disconnect()

    async def _safe_disconnect(self) -> None:
        self._closing = True
        room, self._room = self._room, None
        self._connected = False
        if room is not None:
            with contextlib.suppress(Exception):
                await room.disconnect()
