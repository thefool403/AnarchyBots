"""LiveKitAdapter against a fake ``livekit.rtc`` (no network) plus a guard on the real API surface."""

from __future__ import annotations

import inspect
import sys
from types import SimpleNamespace
from typing import Any, ClassVar

import pytest

from AnarchyBots.exceptions import MissingDependencyError
from AnarchyBots.live import (
    AudioFrame,
    AudioOutputError,
    LiveKitAdapter,
    RtcAdapter,
    RtcConnectionError,
)
from AnarchyBots.live.mock_adapter import _fresh_grant

RATE = 48_000
SECRET = "mock-token-not-a-real-jwt"


def make_rtc(
    *, fail_connect: BaseException | None = None, fail_publish: BaseException | None = None
):  # type: ignore[no-untyped-def]
    """A minimal stand-in for ``livekit.rtc`` recording how it is used."""
    log: list[Any] = []

    class RoomOptions:
        def __init__(self, **kwargs: Any) -> None:
            self.kwargs = kwargs

    class Participant:
        async def publish_track(self, track: Any, options: Any) -> Any:
            if fail_publish is not None:
                raise fail_publish
            log.append(("publish", track, options))
            return SimpleNamespace(sid="TR_1")

        async def unpublish_track(self, sid: str) -> None:
            log.append(("unpublish", sid))

    class Room:
        instances: ClassVar[list[Room]] = []

        def __init__(self) -> None:
            self.handlers: dict[str, Any] = {}
            self.local_participant = Participant()
            self.disconnected = 0
            self.connect_args: tuple[Any, ...] | None = None
            Room.instances.append(self)

        def on(self, event: str, callback: Any) -> None:
            self.handlers[event] = callback

        async def connect(self, url: str, token: str, options: Any) -> None:
            self.connect_args = (url, token, options)
            if fail_connect is not None:
                raise fail_connect

        async def disconnect(self) -> None:
            self.disconnected += 1

    class AudioSource:
        def __init__(self, sample_rate: int, num_channels: int, queue_size_ms: int = 1000) -> None:
            self.args = (sample_rate, num_channels, queue_size_ms)
            self.frames: list[Any] = []
            self.cleared = 0
            self.playouts = 0
            self.closed = 0
            self.capture_error: BaseException | None = None

        async def capture_frame(self, frame: Any) -> None:
            if self.capture_error is not None:
                raise self.capture_error
            self.frames.append(frame)

        def clear_queue(self) -> None:
            self.cleared += 1

        async def wait_for_playout(self) -> None:
            self.playouts += 1

        async def aclose(self) -> None:
            self.closed += 1

    class FakeAudioFrame:
        def __init__(
            self, data: bytes, sample_rate: int, num_channels: int, samples_per_channel: int
        ):
            self.data, self.sample_rate = data, sample_rate
            self.num_channels, self.samples_per_channel = num_channels, samples_per_channel

    class LocalAudioTrack:
        @staticmethod
        def create_audio_track(name: str, source: Any) -> Any:
            return SimpleNamespace(name=name, source=source)

    class DisconnectReason:
        @staticmethod
        def Name(value: Any) -> str:
            return {1: "CLIENT_INITIATED", 4: "ROOM_DELETED"}[value]

    rtc = SimpleNamespace(
        Room=Room,
        RoomOptions=RoomOptions,
        AudioSource=AudioSource,
        AudioFrame=FakeAudioFrame,
        LocalAudioTrack=LocalAudioTrack,
        TrackPublishOptions=lambda source=None: SimpleNamespace(source=source),
        TrackSource=SimpleNamespace(SOURCE_MICROPHONE="SOURCE_MICROPHONE"),
        DisconnectReason=DisconnectReason,
    )
    return rtc, Room, log


async def connected(adapter: LiveKitAdapter) -> None:
    await adapter.connect(_fresh_grant("bot:x:1"))


def pcm_frame() -> AudioFrame:
    return AudioFrame(bytes(1920), RATE, 1, 960)


# --------------------------------------------------------------------------------------- connect
async def test_connect_never_subscribes_and_reveals_the_token_only_to_livekit() -> None:
    rtc, room_cls, _ = make_rtc()
    adapter = LiveKitAdapter(rtc_module=rtc)
    assert isinstance(adapter, RtcAdapter)
    assert not adapter.connected
    await connected(adapter)
    assert adapter.connected
    room = room_cls.instances[0]
    url, token, options = room.connect_args  # type: ignore[misc]
    assert url == "wss://livekit.invalid/mock"
    assert token == SECRET
    assert options.kwargs == {"auto_subscribe": False, "dynacast": False}  # no remote audio, ever
    assert SECRET not in repr(adapter)
    assert "disconnected" in room.handlers


async def test_connect_failure_is_wrapped_without_leaking_the_token() -> None:
    rtc, room_cls, _ = make_rtc(fail_connect=RuntimeError(f"auth failed for {SECRET}"))
    adapter = LiveKitAdapter(rtc_module=rtc)
    with pytest.raises(RtcConnectionError) as info:
        await connected(adapter)
    assert SECRET not in str(info.value)
    assert "RuntimeError" in str(info.value)
    assert not adapter.connected
    assert room_cls.instances[0].disconnected == 1  # no half-open room left behind


async def test_connect_twice_on_one_adapter_is_refused() -> None:
    rtc, _, _ = make_rtc()
    adapter = LiveKitAdapter(rtc_module=rtc)
    await connected(adapter)
    with pytest.raises(RtcConnectionError, match="already"):
        await connected(adapter)


# --------------------------------------------------------------------------------------- publish
async def test_publishes_exactly_one_microphone_track() -> None:
    rtc, _, log = make_rtc()
    adapter = LiveKitAdapter(rtc_module=rtc, queue_ms=500)
    await connected(adapter)
    sink = await adapter.publish_audio(sample_rate=RATE, channels=1)
    publications = [entry for entry in log if entry[0] == "publish"]
    assert len(publications) == 1
    _, track, options = publications[0]
    assert options.source == "SOURCE_MICROPHONE"
    assert track.name == "anarchy-bot-audio"
    assert track.source.args == (RATE, 1, 500)
    assert (sink.sample_rate, sink.channels, sink.paced) == (RATE, 1, True)
    with pytest.raises(RtcConnectionError, match="already published"):
        await adapter.publish_audio(sample_rate=RATE, channels=1)


async def test_publish_requires_a_connection() -> None:
    adapter = LiveKitAdapter(rtc_module=make_rtc()[0])
    with pytest.raises(RtcConnectionError, match="Not connected"):
        await adapter.publish_audio(sample_rate=RATE, channels=1)


async def test_refused_publish_closes_the_source_and_allows_a_retry() -> None:
    rtc, _, _ = make_rtc(fail_publish=PermissionError("cannot publish yet"))
    adapter = LiveKitAdapter(rtc_module=rtc)
    await connected(adapter)
    with pytest.raises(RtcConnectionError, match="PermissionError"):
        await adapter.publish_audio(sample_rate=RATE, channels=1)
    assert adapter._sink is None


# ------------------------------------------------------------------------------------------ sink
async def test_sink_converts_frames_and_maps_a_disposed_source() -> None:
    rtc, _, _ = make_rtc()
    adapter = LiveKitAdapter(rtc_module=rtc)
    await connected(adapter)
    sink = await adapter.publish_audio(sample_rate=RATE, channels=1)
    source = adapter._sink._source  # type: ignore[union-attr]
    await sink.capture_frame(pcm_frame())
    sent = source.frames[0]
    assert (sent.sample_rate, sent.num_channels, sent.samples_per_channel) == (RATE, 1, 960)
    assert sent.data == bytes(1920)
    sink.clear_queue()
    await sink.wait_for_playout()
    assert (source.cleared, source.playouts) == (1, 1)

    source.capture_error = RuntimeError("InvalidState: failed to capture frame")
    with pytest.raises(AudioOutputError, match="re-joined"):
        await sink.capture_frame(pcm_frame())
    source.capture_error = ValueError("something else")
    with pytest.raises(ValueError, match="something else"):
        await sink.capture_frame(pcm_frame())

    await sink.aclose()
    await sink.aclose()
    assert source.closed == 1
    sink.clear_queue()  # no-ops after close
    await sink.wait_for_playout()
    with pytest.raises(AudioOutputError, match="closed"):
        await sink.capture_frame(pcm_frame())


async def test_sink_tolerates_a_failing_clear_queue() -> None:
    rtc, _, _ = make_rtc()
    adapter = LiveKitAdapter(rtc_module=rtc)
    await connected(adapter)
    sink = await adapter.publish_audio(sample_rate=RATE, channels=1)
    source = adapter._sink._source  # type: ignore[union-attr]

    def boom() -> None:
        raise RuntimeError("native error")

    source.clear_queue = boom
    sink.clear_queue()  # must not raise


# ------------------------------------------------------------------------------------ disconnects
async def test_unexpected_disconnect_invokes_the_callback_once() -> None:
    rtc, room_cls, _ = make_rtc()
    adapter = LiveKitAdapter(rtc_module=rtc)
    reasons: list[str | None] = []
    adapter.set_disconnect_callback(reasons.append)
    await connected(adapter)
    handler = room_cls.instances[0].handlers["disconnected"]
    handler(4)
    handler(4)  # a duplicate native notification
    assert reasons == ["room_deleted"]
    assert not adapter.connected


async def test_requested_disconnect_does_not_invoke_the_callback_and_is_idempotent() -> None:
    rtc, room_cls, log = make_rtc()
    adapter = LiveKitAdapter(rtc_module=rtc)
    reasons: list[str | None] = []
    adapter.set_disconnect_callback(reasons.append)
    await connected(adapter)
    await adapter.publish_audio(sample_rate=RATE, channels=1)
    await adapter.disconnect()
    room_cls.instances[0].handlers["disconnected"](1)  # LiveKit confirms our own disconnect
    await adapter.disconnect()
    assert reasons == []
    assert ("unpublish", "TR_1") in log
    assert room_cls.instances[0].disconnected == 1


async def test_disconnect_callback_failures_are_contained(caplog: pytest.LogCaptureFixture) -> None:
    rtc, room_cls, _ = make_rtc()
    adapter = LiveKitAdapter(rtc_module=rtc)

    def bad(_: str | None) -> None:
        raise RuntimeError("callback bug")

    adapter.set_disconnect_callback(bad)
    await connected(adapter)
    with caplog.at_level("WARNING", logger="AnarchyBots.live.livekit"):
        room_cls.instances[0].handlers["disconnected"](4)
    assert "disconnect callback failed" in caplog.text


async def test_unknown_disconnect_reason_gets_a_safe_tag() -> None:
    rtc, room_cls, _ = make_rtc()
    adapter = LiveKitAdapter(rtc_module=rtc)
    tags: list[str | None] = []
    adapter.set_disconnect_callback(tags.append)
    await connected(adapter)
    room_cls.instances[0].handlers["disconnected"](99)  # the fake enum raises KeyError
    assert tags == ["int"]


async def test_disconnect_before_connect_is_a_noop() -> None:
    adapter = LiveKitAdapter(rtc_module=make_rtc()[0])
    await adapter.disconnect()
    await adapter.unpublish()


# ------------------------------------------------------------------------------------ dependency
def test_missing_livekit_gives_an_actionable_error(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setitem(sys.modules, "livekit.rtc", None)
    monkeypatch.setitem(sys.modules, "livekit", None)
    with pytest.raises(MissingDependencyError) as info:
        LiveKitAdapter()
    assert info.value.extra == "live"
    assert 'pip install "AnarchyBots[live]"' in str(info.value)


def test_importing_the_live_package_does_not_import_livekit() -> None:
    import subprocess

    code = (
        "import sys, AnarchyBots.live; "
        "print(any(m == 'livekit' or m.startswith('livekit.') for m in sys.modules))"
    )
    out = subprocess.run(  # noqa: S603 - fixed argv, no untrusted input
        [sys.executable, "-I", "-c", code], capture_output=True, text=True, check=True
    )
    assert out.stdout.strip() == "False"


# --------------------------------------------------------------------- real LiveKit API surface
def test_real_livekit_api_still_has_everything_the_adapter_uses() -> None:
    rtc = pytest.importorskip("livekit.rtc")
    for name in (
        "Room",
        "RoomOptions",
        "AudioSource",
        "AudioFrame",
        "LocalAudioTrack",
        "TrackPublishOptions",
        "TrackSource",
        "DisconnectReason",
    ):
        assert hasattr(rtc, name), name
    assert {"auto_subscribe", "dynacast"} <= set(inspect.signature(rtc.RoomOptions).parameters)
    assert "queue_size_ms" in inspect.signature(rtc.AudioSource.__init__).parameters
    assert {"url", "token", "options"} <= set(inspect.signature(rtc.Room.connect).parameters)
    for method in ("capture_frame", "clear_queue", "wait_for_playout", "aclose"):
        assert hasattr(rtc.AudioSource, method), method
    assert hasattr(rtc.LocalAudioTrack, "create_audio_track")
    assert hasattr(rtc.TrackSource, "SOURCE_MICROPHONE")
    assert {"data", "sample_rate", "num_channels", "samples_per_channel"} <= set(
        inspect.signature(rtc.AudioFrame.__init__).parameters
    )
    assert hasattr(rtc.Room, "on")
    assert hasattr(rtc.Room, "disconnect")
    assert {"publish_track", "unpublish_track"} <= set(dir(rtc.LocalParticipant))
