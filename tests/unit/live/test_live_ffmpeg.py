"""FFmpeg decoding: argument construction, process handling (fake process) and a real-ffmpeg check."""

from __future__ import annotations

import asyncio
import math
import shutil
import struct
import wave
from typing import TYPE_CHECKING, Any

import pytest

import AnarchyBots.live.ffmpeg as ffmpeg_module
from AnarchyBots.exceptions import MissingDependencyError
from AnarchyBots.live import (
    AudioSourceError,
    FFmpegError,
    FFmpegNotFoundError,
    FFmpegSource,
    build_ffmpeg_args,
    find_ffmpeg,
)
from AnarchyBots.live.errors import AudioFormatError
from AnarchyBots.live.ffmpeg import safe_child_env

if TYPE_CHECKING:
    from pathlib import Path

RATE = 8000
FRAME = 320  # bytes in a 20 ms mono int16 frame at 8 kHz


class FakeStream:
    def __init__(self, data: bytes = b"", *, stall: bool = False) -> None:
        self._buf = bytearray(data)
        self._stall = stall

    async def readexactly(self, n: int) -> bytes:
        if self._stall:
            await asyncio.sleep(3600)
        if len(self._buf) >= n:
            out = bytes(self._buf[:n])
            del self._buf[:n]
            return out
        partial = bytes(self._buf)
        self._buf.clear()
        raise asyncio.IncompleteReadError(partial, n)

    async def read(self, n: int = -1) -> bytes:
        size = len(self._buf) if n < 0 else min(n, len(self._buf))
        out = bytes(self._buf[:size])
        del self._buf[:size]
        return out


class FakeProcess:
    """mode: ``exit`` (exits by itself), ``hang`` (ends on terminate), ``stubborn`` (needs kill)."""

    def __init__(
        self,
        stdout: bytes = b"",
        stderr: bytes = b"",
        *,
        exit_code: int = 0,
        mode: str = "exit",
        stall: bool = False,
    ) -> None:
        self.stdout = FakeStream(stdout, stall=stall)
        self.stderr = FakeStream(stderr)
        self.returncode: int | None = None
        self._exit_code = exit_code
        self._mode = mode
        self._done = asyncio.Event()
        self.terminated = 0
        self.killed = 0

    async def wait(self) -> int:
        if self.returncode is None and self._mode == "exit":
            self.returncode = self._exit_code
        if self.returncode is None:
            await self._done.wait()
        assert self.returncode is not None
        return self.returncode

    def terminate(self) -> None:
        self.terminated += 1
        if self._mode != "stubborn":
            self.returncode = -15
            self._done.set()

    def kill(self) -> None:
        self.killed += 1
        self.returncode = -9
        self._done.set()


class Spawner:
    def __init__(self, process: FakeProcess | BaseException) -> None:
        self.process = process
        self.calls: list[tuple[tuple[str, ...], dict[str, Any]]] = []

    async def __call__(self, *argv: str, **kwargs: Any) -> FakeProcess:
        self.calls.append((argv, kwargs))
        if isinstance(self.process, BaseException):
            raise self.process
        return self.process


@pytest.fixture
def audio_file(tmp_path: Path) -> Path:
    path = tmp_path / "song.mp3"
    path.write_bytes(b"ID3 not really an mp3")
    return path


@pytest.fixture(autouse=True)
def fake_ffmpeg_exe(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(ffmpeg_module.shutil, "which", lambda name: f"/usr/bin/{name}")


def make(
    path: Path, process: FakeProcess | BaseException, **kwargs: Any
) -> tuple[FFmpegSource, Spawner]:
    spawner = Spawner(process)
    kwargs.setdefault("sample_rate", RATE)
    return FFmpegSource(path, spawn=spawner, **kwargs), spawner


# -------------------------------------------------------------------------------------- arguments
def test_build_args_is_an_exact_argument_list(tmp_path: Path) -> None:
    args = build_ffmpeg_args("/bin/ffmpeg", tmp_path / "a.mp3", sample_rate=48_000, channels=2)
    assert args[0] == "/bin/ffmpeg"
    assert args[1:8] == [
        "-nostdin",
        "-hide_banner",
        "-nostats",
        "-loglevel",
        "error",
        "-protocol_whitelist",
        "file,pipe",
    ]
    i = args.index("-i")
    assert args[i + 1] == str(tmp_path / "a.mp3")
    assert args[args.index("-ac") + 1] == "2"
    assert args[args.index("-ar") + 1] == "48000"
    assert args[args.index("-f") + 1] == "s16le"
    assert args[-1] == "pipe:1"
    assert {"-vn", "-sn", "-dn"} <= set(args)
    assert "-t" not in args
    assert all(isinstance(a, str) for a in args)


def test_build_args_duration_cap_and_validation(tmp_path: Path) -> None:
    args = build_ffmpeg_args(
        "ffmpeg", tmp_path / "a.mp3", sample_rate=RATE, channels=1, max_duration=12.5
    )
    assert args[args.index("-t") + 1] == "12.500"
    assert args.index("-t") < args.index("-i")  # input option, applied to the input
    for bad in (0.0, -1.0, math.inf, math.nan):
        with pytest.raises(FFmpegError):
            build_ffmpeg_args("ffmpeg", "x.mp3", sample_rate=RATE, channels=1, max_duration=bad)
    with pytest.raises(AudioFormatError):
        build_ffmpeg_args("ffmpeg", "x.mp3", sample_rate=1, channels=1)


def test_source_argv_property(audio_file: Path) -> None:
    source, _ = make(audio_file, FakeProcess(), channels=1, ffmpeg_path=None)
    assert source.argv[0] == "ffmpeg"
    assert str(audio_file.resolve()) in source.argv


# -------------------------------------------------------------------------------------- discovery
def test_find_ffmpeg_prefers_the_configured_file(tmp_path: Path) -> None:
    exe = tmp_path / "myffmpeg"
    exe.write_bytes(b"")
    assert find_ffmpeg(str(exe)) == str(exe)


def test_find_ffmpeg_missing_configured_file_explains_how_to_fix(tmp_path: Path) -> None:
    with pytest.raises(FFmpegNotFoundError) as info:
        find_ffmpeg(str(tmp_path / "nope"))
    assert "ffmpeg_path" in str(info.value)
    assert isinstance(info.value, MissingDependencyError)


def test_find_ffmpeg_uses_path_and_gives_install_hints(monkeypatch: pytest.MonkeyPatch) -> None:
    assert find_ffmpeg() == "/usr/bin/ffmpeg"
    monkeypatch.setattr(ffmpeg_module.shutil, "which", lambda _n: None)
    with pytest.raises(FFmpegNotFoundError) as info:
        find_ffmpeg()
    text = str(info.value)
    for hint in ("winget", "brew install ffmpeg", "apt install ffmpeg", "ffmpeg_path"):
        assert hint in text


def test_child_environment_drops_secrets() -> None:
    env = safe_child_env(
        {
            "PATH": "/bin",
            "ANARCHY_BOT_TOKEN": "t",
            "ANARCHY_WEBHOOK_SECRET": "s",
            "DB_PASSWORD": "p",
            "MY_API_KEY": "k",
            "HOME": "/h",
        }
    )
    assert env == {"PATH": "/bin", "HOME": "/h"}


# ----------------------------------------------------------------------------------- decoding
async def test_decodes_frames_and_cleans_up(audio_file: Path) -> None:
    process = FakeProcess(bytes(FRAME * 3))
    source, spawner = make(audio_file, process, channels=1)
    frames = []
    while (frame := await source.read_frame()) is not None:
        frames.append(frame)
    assert len(frames) == 3
    assert all(len(f.samples) == FRAME for f in frames)
    argv, kwargs = spawner.calls[0]
    assert argv[0] == "/usr/bin/ffmpeg"
    assert kwargs["stdin"] is asyncio.subprocess.DEVNULL
    await source.aclose()
    await source.aclose()  # idempotent
    assert await source.read_frame() is None


async def test_partial_last_frame_is_padded(audio_file: Path) -> None:
    source, _ = make(audio_file, FakeProcess(bytes(FRAME + 100)))
    assert len([f async for f in _frames(source)]) == 2
    await source.aclose()


async def _frames(source: FFmpegSource):  # type: ignore[no-untyped-def]
    while (frame := await source.read_frame()) is not None:
        yield frame


async def test_nonzero_exit_is_an_error_with_stderr_detail(audio_file: Path) -> None:
    source, _ = make(
        audio_file, FakeProcess(b"", b"Invalid data found when processing input\n", exit_code=1)
    )
    with pytest.raises(FFmpegError, match=r"exit code 1.*Invalid data"):
        await source.read_frame()
    assert await source.read_frame() is None  # closed after the failure


async def test_no_audio_at_all_is_an_error(audio_file: Path) -> None:
    source, _ = make(audio_file, FakeProcess(b"", b"", exit_code=0))
    with pytest.raises(FFmpegError, match="no decodable audio"):
        await source.read_frame()
    await source.aclose()


async def test_stalled_ffmpeg_is_stopped_after_the_frame_timeout(audio_file: Path) -> None:
    process = FakeProcess(b"", stall=True)
    source, _ = make(audio_file, process, frame_timeout=0.05)
    with pytest.raises(FFmpegError, match="no audio for"):
        await source.read_frame()
    assert process.terminated == 1
    assert process.returncode == -15


async def test_close_terminates_then_kills_a_stubborn_process(
    audio_file: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    process = FakeProcess(bytes(FRAME * 100), mode="stubborn")
    source, _ = make(audio_file, process)
    assert await source.read_frame() is not None

    real_wait_for = asyncio.wait_for

    async def quick_wait_for(awaitable: Any, timeout: float) -> Any:  # noqa: ASYNC109 - mirrors wait_for
        return await real_wait_for(awaitable, min(timeout, 0.05))

    monkeypatch.setattr(ffmpeg_module.asyncio, "wait_for", quick_wait_for)
    await source.aclose()
    assert process.terminated == 1
    assert process.killed == 1
    assert process.returncode == -9


async def test_cancelling_a_read_then_closing_leaves_no_running_process(audio_file: Path) -> None:
    process = FakeProcess(b"", stall=True, mode="hang")
    source, _ = make(audio_file, process, frame_timeout=60.0)
    reader = asyncio.create_task(source.read_frame())
    await asyncio.sleep(0.02)
    reader.cancel()
    with pytest.raises(asyncio.CancelledError):
        await reader
    await source.aclose()
    assert process.returncode is not None


async def test_stderr_capture_is_bounded(audio_file: Path) -> None:
    noisy = b"x" * 1_000_000
    process = FakeProcess(bytes(FRAME), noisy, exit_code=0)
    source, _ = make(audio_file, process, stderr_limit=1024)
    while await source.read_frame() is not None:
        pass
    assert len(source._stderr) <= 1024
    await source.aclose()


async def test_max_duration_stops_reading_even_if_ffmpeg_keeps_going(audio_file: Path) -> None:
    process = FakeProcess(bytes(FRAME * 1000))
    source, spawner = make(audio_file, process, max_duration=0.1)  # 5 frames (+1 slack)
    count = 0
    while await source.read_frame() is not None:
        count += 1
    assert count == 6
    assert "-t" in spawner.calls[0][0]
    await source.aclose()


async def test_missing_executable_is_reported_helpfully(audio_file: Path) -> None:
    source, _ = make(audio_file, FileNotFoundError("ffmpeg"))
    with pytest.raises(FFmpegNotFoundError, match="winget"):
        await source.read_frame()


async def test_spawn_failure_is_wrapped(audio_file: Path) -> None:
    source, _ = make(audio_file, PermissionError("denied"))
    with pytest.raises(FFmpegError, match="PermissionError"):
        await source.read_frame()


def test_constructor_validates_the_path_before_anything_runs(tmp_path: Path) -> None:
    with pytest.raises(AudioSourceError):
        FFmpegSource(tmp_path / "missing.mp3", sample_rate=RATE)
    playlist = tmp_path / "list.m3u8"
    playlist.write_text("#EXTM3U")
    with pytest.raises(AudioSourceError, match="type not allowed"):
        FFmpegSource(playlist, sample_rate=RATE)


# ------------------------------------------------------------------------------ real ffmpeg binary
pytestmark_real = pytest.mark.skipif(
    shutil.which("ffmpeg") is None, reason="ffmpeg is not installed"
)


def _tone_wav(path: Path, *, rate: int, channels: int, seconds: float) -> None:
    count = int(rate * seconds)
    frames = bytearray()
    for n in range(count):
        value = int(10_000 * math.sin(2 * math.pi * 440 * n / rate))
        frames += struct.pack("<h", value) * channels
    with wave.open(str(path), "wb") as handle:
        handle.setnchannels(channels)
        handle.setsampwidth(2)
        handle.setframerate(rate)
        handle.writeframes(bytes(frames))


@pytestmark_real
@pytest.mark.parametrize(("src_rate", "src_channels"), [(22_050, 1), (44_100, 2)])
async def test_real_ffmpeg_converts_to_the_track_format(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, src_rate: int, src_channels: int
) -> None:
    monkeypatch.undo()  # use the real PATH lookup, not the autouse fake
    path = tmp_path / "tone.wav"
    _tone_wav(path, rate=src_rate, channels=src_channels, seconds=0.5)
    source = FFmpegSource(path, sample_rate=48_000, channels=1)
    total = bytearray()
    count = 0
    while (frame := await source.read_frame()) is not None:
        assert (frame.sample_rate, frame.channels, frame.samples_per_channel) == (48_000, 1, 960)
        total += frame.samples
        count += 1
    await source.aclose()
    assert 24 <= count <= 27  # 0.5 s / 20 ms, plus resampler padding
    samples = struct.unpack(f"<{len(total) // 2}h", bytes(total))
    assert max(samples) > 5_000  # the tone survived the conversion


@pytestmark_real
async def test_real_ffmpeg_reports_a_corrupt_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.undo()
    path = tmp_path / "broken.mp3"
    path.write_bytes(b"this is definitely not an mp3 file" * 20)
    source = FFmpegSource(path, sample_rate=48_000)
    with pytest.raises(FFmpegError):
        await source.read_frame()
    await source.aclose()
