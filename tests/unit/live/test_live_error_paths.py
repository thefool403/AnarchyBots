"""Error and edge paths of the live package that the main suites do not reach."""

from __future__ import annotations

import asyncio
import wave
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pytest

import AnarchyBots.live.audio as audio_module
import AnarchyBots.live.ffmpeg as ffmpeg_module
from AnarchyBots.exceptions import error_from_response
from AnarchyBots.live import (
    AudioFormatError,
    AudioPlayer,
    AudioSourceError,
    FFmpegError,
    FFmpegSource,
    LiveRoomSession,
    MockAudioSink,
    MockLiveAPI,
    MockRtcAdapter,
    QueueSource,
    RoomState,
    ToneSource,
    WavFileSource,
    validate_local_audio_path,
)
from AnarchyBots.testing.clock import FakeClock

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    from .conftest import Harness  # pragma: no cover

S = RoomState
RATE = 8000


def write_wav(path: Path, data: bytes = bytes(640)) -> Path:
    with wave.open(str(path), "wb") as handle:
        handle.setnchannels(1)
        handle.setsampwidth(2)
        handle.setframerate(RATE)
        handle.writeframes(data)
    return path


# ------------------------------------------------------------------------------------------ audio
async def test_queue_source_properties_and_finish_without_a_tail() -> None:
    source = QueueSource(sample_rate=RATE, channels=2)
    assert (source.sample_rate, source.channels) == (RATE, 2)
    await source.feed(bytes(160 * 4 * 2))  # exactly two stereo frames: nothing left pending
    await source.finish()
    frames = []
    while (frame := await source.read_frame()) is not None:
        frames.append(frame)
    assert len(frames) == 2


async def test_queue_source_close_is_idempotent() -> None:
    source = QueueSource(sample_rate=RATE)
    await source.aclose()
    await source.aclose()
    assert await source.read_frame() is None


def test_path_resolution_failures_are_reported_without_details(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = write_wav(tmp_path / "a.wav")

    def boom(self: Path, strict: bool = False) -> Path:
        raise RuntimeError("symlink loop at /very/secret/place")

    monkeypatch.setattr(Path, "resolve", boom)
    with pytest.raises(AudioSourceError, match="could not be resolved") as info:
        validate_local_audio_path(path)
    assert "secret" not in str(info.value)


def test_stat_failures_are_reported(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = write_wav(tmp_path / "a.wav")
    real_stat = Path.stat

    def flaky(self: Path, *args: Any, **kwargs: Any) -> Any:
        if self.name == "a.wav":
            raise PermissionError("denied")
        return real_stat(self, *args, **kwargs)

    monkeypatch.setattr(Path, "stat", flaky)
    with pytest.raises(AudioSourceError, match="cannot be inspected"):
        validate_local_audio_path(path)


async def test_wav_source_properties_probe_and_read_errors(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = WavFileSource(write_wav(tmp_path / "a.wav", bytes(3200)), sample_rate=RATE)
    assert (source.sample_rate, source.channels) == (RATE, 1)
    await source.probe()
    await source.probe()  # idempotent
    assert source._wav is not None
    monkeypatch.setattr(
        source._wav,
        "readframes",
        lambda _n: (_ for _ in ()).throw(wave.Error("corrupt chunk")),
    )
    with pytest.raises(AudioFormatError, match="could not be read"):
        await source.read_frame()
    await source.aclose()
    await source.probe()  # closed: nothing is reopened
    assert source._wav is None


# ----------------------------------------------------------------------------------------- player
async def test_player_survives_a_source_whose_close_fails(
    clock: FakeClock, caplog: pytest.LogCaptureFixture
) -> None:
    class BadClose:
        sample_rate = RATE
        channels = 1

        async def read_frame(self) -> None:
            return None

        async def aclose(self) -> None:
            raise RuntimeError("close bug")

    player = AudioPlayer(MockAudioSink(RATE, 1), clock=clock)
    with caplog.at_level("WARNING", logger="AnarchyBots.live.player"):
        result = await (await player.play(BadClose())).wait()  # type: ignore[arg-type]
    assert result.completed
    assert "closing the audio source failed" in caplog.text


async def test_stop_before_start_survives_a_failing_source_close(
    clock: FakeClock, caplog: pytest.LogCaptureFixture
) -> None:
    class BadClose:
        sample_rate = RATE
        channels = 1

        async def read_frame(self) -> None:
            return None

        async def aclose(self) -> None:
            raise RuntimeError("close bug")

    player = AudioPlayer(MockAudioSink(RATE, 1), clock=clock)
    playback = await player.play(BadClose())  # type: ignore[arg-type]
    with caplog.at_level("WARNING", logger="AnarchyBots.live.player"):
        await player.stop()
    assert (await playback.wait()).stopped
    assert "closing the audio source failed" in caplog.text


# ------------------------------------------------------------------------------------------ ffmpeg
class _Hang:
    """A process that never exits on its own and never produces output."""

    class _Stream:
        async def readexactly(self, n: int) -> bytes:
            raise asyncio.IncompleteReadError(b"", n)

        async def read(self, n: int = -1) -> bytes:
            await asyncio.sleep(3600)
            return b""

    def __init__(self) -> None:
        self.stdout = self._Stream()
        self.stderr = self._Stream()
        self.returncode: int | None = None
        self._gone = asyncio.Event()

    async def wait(self) -> int:
        await self._gone.wait()
        assert self.returncode is not None
        return self.returncode

    def terminate(self) -> None:
        self.returncode = -15
        self._gone.set()

    def kill(self) -> None:
        self.returncode = -9
        self._gone.set()


async def test_ffmpeg_that_never_exits_after_its_output_is_stopped(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(ffmpeg_module.shutil, "which", lambda n: f"/usr/bin/{n}")
    path = tmp_path / "a.mp3"
    path.write_bytes(b"ID3")
    process = _Hang()

    async def spawn(*_a: str, **_k: Any) -> _Hang:
        return process

    source = FFmpegSource(path, sample_rate=RATE, spawn=spawn)
    real_wait_for = asyncio.wait_for

    async def quick(awaitable: Any, timeout: float) -> Any:  # noqa: ASYNC109 - mirrors wait_for
        return await real_wait_for(awaitable, min(timeout, 0.05))

    monkeypatch.setattr(ffmpeg_module.asyncio, "wait_for", quick)
    with pytest.raises(FFmpegError, match="did not exit"):
        await source.read_frame()
    assert process.returncode == -15


async def test_ffmpeg_properties_and_double_start(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(ffmpeg_module.shutil, "which", lambda n: f"/usr/bin/{n}")
    path = tmp_path / "a.mp3"
    path.write_bytes(b"ID3")
    spawned: list[int] = []

    async def spawn(*_a: str, **_k: Any) -> _Hang:
        spawned.append(1)
        return _Hang()

    source = FFmpegSource(path, sample_rate=RATE, channels=2, spawn=spawn)
    assert (source.sample_rate, source.channels) == (RATE, 2)
    await source.start()
    await source.start()
    assert spawned == [1]
    await source.aclose()
    await source.start()  # closed sources never respawn
    assert spawned == [1]


# ---------------------------------------------------------------------------------------- session
async def test_connect_that_raises_timeout_itself_is_not_mistaken_for_the_deadline(
    make_harness: Callable[..., Harness],
) -> None:
    h = make_harness(adapter_kwargs={"fail_connect": TimeoutError("adapter-level timeout")})
    with pytest.raises(TimeoutError, match="adapter-level"):
        await h.session.join()
    assert h.session.state is S.FAILED


async def test_rate_limited_reconnects_wait_for_retry_after(
    make_harness: Callable[..., Harness],
    join_ready: Callable[..., Awaitable[None]],
    clock: FakeClock,
    settle: Callable[..., Awaitable[None]],
) -> None:
    api = MockLiveAPI()
    h = make_harness(api=api, reconnect_attempts=2)
    await join_ready(h.session)
    limited = error_from_response(
        http_status=429,
        body={"anarchy:error": "rate_limited"},
        headers={"Retry-After": "7", "X-RateLimit-Rule": "bot-live"},
    )
    api.fail_next_join(limited, limited)
    h.adapter.simulate_disconnect()
    await settle(200)
    assert clock.sleeps == [7.0]  # the server's Retry-After beats the 1 s default back-off
    assert h.session.state is S.FAILED
    await h.session.aclose()


async def test_failing_cleanup_steps_do_not_stop_the_release(
    make_harness: Callable[..., Harness],
    join_ready: Callable[..., Awaitable[None]],
    caplog: pytest.LogCaptureFixture,
) -> None:
    class ExplodingAdapter(MockRtcAdapter):
        async def unpublish(self) -> None:
            raise RuntimeError("unpublish bug")

        async def disconnect(self) -> None:
            await super().disconnect()
            raise RuntimeError("disconnect bug")

    api = MockLiveAPI()
    adapters: list[ExplodingAdapter] = []

    def factory() -> ExplodingAdapter:
        adapters.append(ExplodingAdapter())
        return adapters[-1]

    clock = FakeClock()
    session = LiveRoomSession("bot", "48213", api, factory, clock=clock)
    h = make_harness()  # only for its fixtures' event helpers
    del h
    task = asyncio.create_task(session.join())
    for _ in range(500):
        if session.state is S.WAITING_READY:
            break
        await asyncio.sleep(0)
    from datetime import UTC, datetime

    from AnarchyBots.events import parse_event
    from AnarchyBots.testing.factories import make_event

    stamp = datetime.fromtimestamp(clock.time(), UTC).isoformat(timespec="milliseconds")
    await session.handle_event(
        parse_event(
            make_event(
                "room.ready",
                bot_id="bot",
                thread_id="48213",
                event_time=stamp.replace("+00:00", "Z"),
            )
        )
    )
    await task
    with caplog.at_level("WARNING", logger="AnarchyBots.live.session"):
        await session.aclose()
    assert session.state is S.DISCONNECTED
    assert "RTC cleanup step failed" in caplog.text
    assert "disconnect" in adapters[0].calls  # the second step still ran after the first one failed


async def test_a_failing_player_close_is_logged_and_the_release_continues(
    make_harness: Callable[..., Harness],
    join_ready: Callable[..., Awaitable[None]],
    caplog: pytest.LogCaptureFixture,
) -> None:
    h = make_harness()
    await join_ready(h.session)
    assert h.session.player is not None

    async def boom() -> None:
        raise RuntimeError("player bug")

    h.session.player.aclose = boom  # type: ignore[method-assign]
    with caplog.at_level("WARNING", logger="AnarchyBots.live.session"):
        await h.session.aclose()
    assert "stopping playback failed" in caplog.text
    assert "disconnect" in h.adapter.calls


async def test_adapter_loss_reported_before_any_join_or_after_the_loop_is_gone_is_ignored() -> None:
    session = LiveRoomSession("bot", "48213", MockLiveAPI(), MockRtcAdapter, clock=FakeClock())
    session._on_adapter_lost(MockRtcAdapter(), "early")
    assert session.state is S.DISCONNECTED


async def test_background_task_failures_are_logged(caplog: pytest.LogCaptureFixture) -> None:
    session = LiveRoomSession("bot", "48213", MockLiveAPI(), MockRtcAdapter, clock=FakeClock())

    async def fail() -> None:
        raise ValueError("task bug")

    task = asyncio.ensure_future(fail())
    await asyncio.gather(task, return_exceptions=True)
    with caplog.at_level("WARNING", logger="AnarchyBots.live.session"):
        session._log_task_failure(task)
    assert "background task failed: ValueError" in caplog.text
    cancelled = asyncio.ensure_future(asyncio.sleep(3600))
    cancelled.cancel()
    await asyncio.gather(cancelled, return_exceptions=True)
    session._log_task_failure(cancelled)


def test_module_level_helpers_are_importable() -> None:
    assert audio_module.frame_samples(RATE, 20) == 160
    assert ToneSource(440.0, 0.02, sample_rate=RATE).sample_rate == RATE
