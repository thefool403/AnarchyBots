"""Optional audio decoding through an external ``ffmpeg`` executable.

FFmpeg converts any supported local audio file into the exact PCM format of the published track
(``s16le`` at ``LiveConfig.sample_rate`` / ``channels``). It is an *optional* system dependency: the
core SDK and the pure-Python sources work without it, and a missing executable raises
:class:`~AnarchyBots.live.errors.FFmpegNotFoundError` with install hints.

Hardening (each point has a test in ``tests/security/live``):

* **No shell, ever.** The process is started with ``asyncio.create_subprocess_exec`` and an argument
  *list*; nothing is interpolated into a command line.
* **Local files only.** The input must pass :func:`~AnarchyBots.live.audio.validate_local_audio_path`
  (regular file, optional ``base_dir`` confinement, audio-extension allow-list that excludes playlist and
  manifest formats) and ``-protocol_whitelist file,pipe`` keeps FFmpeg from following any network URL a
  file might reference. The SDK never passes a URL, so a chat member cannot make the machine fetch one.
* ``-nostdin``, no video/subtitle/data streams, ``-t`` duration cap, bounded stderr capture, per-frame
  read timeout, ``terminate`` then ``kill`` on close or cancellation.
* The child's environment has tokens/secrets/passwords stripped.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import math
import os
import shutil
from pathlib import Path
from typing import TYPE_CHECKING, Any, Final, Protocol

from AnarchyBots.live.audio import (
    SAMPLE_WIDTH,
    AudioFrame,
    check_format,
    frame_samples,
    validate_local_audio_path,
)
from AnarchyBots.live.errors import AudioSourceError, FFmpegError, FFmpegNotFoundError
from AnarchyBots.utils.aio import wait_within
from AnarchyBots.utils.redact import preview

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Mapping

__all__ = [
    "FFmpegSource",
    "build_ffmpeg_args",
    "find_ffmpeg",
    "reject_text_manifest",
    "safe_child_env",
]

_HEAD_BYTES: Final = 512
_UTF8_BOM: Final = b"\xef\xbb\xbf"
_TEXT_BYTES: Final = frozenset(range(0x20, 0x7F)) | {0x09, 0x0A, 0x0D}
_MANIFEST_PREFIXES: Final = (
    b"#extm3u",  # HLS / M3U
    b"ffconcat",  # the concat demuxer's script
    b"[playlist]",  # PLS
    b"v=0",  # SDP
    b"<?xml",  # DASH / XSPF / ASX
    b"<mpd",
    b"<asx",
    b"<!doctype",
    b"<html",
)

_LOGGER: Final = logging.getLogger("AnarchyBots.live.ffmpeg")
_INSTALL_HINT: Final = (
    "Install FFmpeg (Windows: `winget install Gyan.FFmpeg` or `choco install ffmpeg`; macOS: "
    "`brew install ffmpeg`; Debian/Ubuntu: `apt install ffmpeg`) or set LiveConfig.ffmpeg_path."
)
_SENSITIVE_ENV_PARTS: Final = (
    "TOKEN",
    "SECRET",
    "PASSWORD",
    "PASSWD",
    "API_KEY",
    "APIKEY",
    "CREDENTIAL",
)


class _StreamReader(Protocol):
    async def readexactly(self, n: int) -> bytes: ...
    async def read(self, n: int = -1) -> bytes: ...


class _Process(Protocol):
    stdout: _StreamReader | None
    stderr: _StreamReader | None
    returncode: int | None

    async def wait(self) -> int: ...
    def terminate(self) -> None: ...
    def kill(self) -> None: ...


def find_ffmpeg(configured: str | None = None) -> str:
    """Locate the FFmpeg executable.

    Args:
        configured: Explicit path (``LiveConfig.ffmpeg_path``); must be an existing file. When ``None``
            the executable is looked up on ``PATH``.

    Raises:
        FFmpegNotFoundError: not found (the message tells how to install it).
    """
    if configured is not None:
        candidate = Path(configured)
        if candidate.is_file():
            return str(candidate)
        raise FFmpegNotFoundError(
            f"The configured ffmpeg_path does not point to a file. {_INSTALL_HINT}",
            package="ffmpeg",
        )
    found = shutil.which("ffmpeg")
    if found is None:
        raise FFmpegNotFoundError(
            f"ffmpeg was not found on PATH. {_INSTALL_HINT}", package="ffmpeg"
        )
    return found


def build_ffmpeg_args(
    ffmpeg: str,
    path: str | os.PathLike[str],
    *,
    sample_rate: int,
    channels: int,
    max_duration: float | None = None,
) -> list[str]:
    """The exact argument list used to decode ``path`` (pure function, no I/O).

    ``path`` is passed as an absolute resolved path directly after ``-i``; callers must validate it
    first (:class:`FFmpegSource` does).
    """
    check_format(sample_rate, channels)
    args = [
        ffmpeg,
        "-nostdin",
        "-hide_banner",
        "-nostats",
        "-loglevel",
        "error",
        "-protocol_whitelist",
        "file,pipe",
    ]
    if max_duration is not None:
        if not math.isfinite(max_duration) or max_duration <= 0:
            raise FFmpegError("max_duration must be a positive finite number of seconds")
        args += ["-t", f"{max_duration:.3f}"]
    args += [
        "-i",
        os.fspath(path),
        "-map",
        "0:a:0",
        "-vn",
        "-sn",
        "-dn",
        "-ac",
        str(channels),
        "-ar",
        str(sample_rate),
        "-f",
        "s16le",
        "-acodec",
        "pcm_s16le",
        "pipe:1",
    ]
    return args


def reject_text_manifest(path: str | os.PathLike[str]) -> None:
    """Refuse a file that is a text playlist/manifest rather than audio.

    FFmpeg picks a demuxer by probing the *content*, so a ``.m3u8`` / ``ffconcat`` / SDP manifest renamed
    to ``track.mp3`` passes the extension allow-list and could make a decoder open other local files
    (escaping ``base_dir``) or URLs. Current FFmpeg builds refuse such files themselves, but the SDK does
    not pin a version, so the check is made here, before FFmpeg starts. Real audio containers always have
    binary bytes in their first block; a first block that is plain printable *multi-line* text is a
    manifest, not audio (a few stray ASCII bytes, e.g. a truncated ``ID3`` header, are left to FFmpeg).

    Raises:
        AudioSourceError: the file starts like a known manifest format or is multi-line plain text.
    """
    try:
        with open(path, "rb") as handle:  # a 512-byte read of an already validated path
            head = handle.read(_HEAD_BYTES)
    except OSError as exc:
        raise AudioSourceError("Audio file cannot be read") from exc
    stripped = head.removeprefix(_UTF8_BOM).lstrip(b" \t\r\n\x0b\x0c").lower()
    looks_like_manifest = stripped.startswith(_MANIFEST_PREFIXES)
    body = head.removeprefix(_UTF8_BOM).rstrip(b"\r\n")
    multiline_text = b"\n" in body and all(byte in _TEXT_BYTES for byte in body)
    if looks_like_manifest or multiline_text:
        raise AudioSourceError(
            "Audio file looks like a text playlist/manifest, not audio; refusing to pass it to FFmpeg"
        )


def safe_child_env(environ: Mapping[str, str] | None = None) -> dict[str, str]:
    """A copy of the environment without tokens, secrets or passwords."""
    source = os.environ if environ is None else environ
    return {
        key: value
        for key, value in source.items()
        if not any(part in key.upper() for part in _SENSITIVE_ENV_PARTS)
    }


class FFmpegSource:
    """Decode a local audio file through FFmpeg into frames of the track format."""

    def __init__(
        self,
        path: str | os.PathLike[str],
        *,
        sample_rate: int,
        channels: int = 1,
        frame_ms: int = 20,
        ffmpeg_path: str | None = None,
        base_dir: str | os.PathLike[str] | None = None,
        max_duration: float | None = None,
        frame_timeout: float = 10.0,
        stderr_limit: int = 16 * 1024,
        spawn: Callable[..., Awaitable[Any]] | None = None,
    ) -> None:
        check_format(sample_rate, channels)
        self._path = validate_local_audio_path(path, base_dir=base_dir)
        reject_text_manifest(self._path)
        self._sample_rate = sample_rate
        self._channels = channels
        self._per_channel = frame_samples(sample_rate, frame_ms)
        self._frame_bytes = self._per_channel * channels * SAMPLE_WIDTH
        self._ffmpeg_path = ffmpeg_path
        self._max_duration = max_duration
        self._frame_timeout = frame_timeout
        self._stderr_limit = max(256, stderr_limit)
        self._spawn: Callable[..., Awaitable[Any]] = spawn or asyncio.create_subprocess_exec
        self._proc: _Process | None = None
        self._stderr_task: asyncio.Task[None] | None = None
        self._stderr = bytearray()
        self._started = False
        self._closed = False
        self._frames = 0
        self._max_frames = (
            None
            if max_duration is None
            else math.ceil(max_duration * sample_rate / self._per_channel) + 1
        )

    @property
    def sample_rate(self) -> int:
        return self._sample_rate

    @property
    def channels(self) -> int:
        return self._channels

    @property
    def argv(self) -> list[str]:
        """The command line that will be (or was) executed, for diagnostics and tests."""
        return build_ffmpeg_args(
            self._ffmpeg_path or "ffmpeg",
            self._path,
            sample_rate=self._sample_rate,
            channels=self._channels,
            max_duration=self._max_duration,
        )

    async def start(self) -> None:
        """Spawn FFmpeg (called automatically by the first :meth:`read_frame`)."""
        if self._started or self._closed:
            return
        self._started = True
        exe = find_ffmpeg(self._ffmpeg_path)
        argv = build_ffmpeg_args(
            exe,
            self._path,
            sample_rate=self._sample_rate,
            channels=self._channels,
            max_duration=self._max_duration,
        )
        try:
            proc = await self._spawn(
                *argv,
                stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                env=safe_child_env(),
            )
        except FileNotFoundError as exc:
            raise FFmpegNotFoundError(
                f"ffmpeg could not be started. {_INSTALL_HINT}", package="ffmpeg"
            ) from exc
        except OSError as exc:
            raise FFmpegError(f"ffmpeg could not be started ({type(exc).__name__})") from exc
        self._proc = proc
        if proc.stderr is not None:
            self._stderr_task = asyncio.create_task(
                self._drain_stderr(proc.stderr), name="anarchy-ffmpeg-stderr"
            )

    async def _drain_stderr(self, stream: _StreamReader) -> None:
        """Keep a bounded tail of stderr and discard the rest so the pipe never fills up."""
        with contextlib.suppress(Exception):
            while True:
                chunk = await stream.read(4096)
                if not chunk:
                    return
                self._stderr.extend(chunk)
                overflow = len(self._stderr) - self._stderr_limit
                if overflow > 0:
                    del self._stderr[:overflow]

    def _stderr_text(self) -> str:
        return preview(self._stderr.decode("utf-8", errors="replace").strip(), 500)

    async def read_frame(self) -> AudioFrame | None:
        if self._closed:
            return None
        if not self._started:
            await self.start()
        proc = self._proc
        if proc is None or proc.stdout is None:
            return None
        if self._max_frames is not None and self._frames >= self._max_frames:
            return None
        try:
            data = await wait_within(
                proc.stdout.readexactly(self._frame_bytes), self._frame_timeout
            )
        except asyncio.IncompleteReadError as exc:
            data = bytes(exc.partial)
            if not data:
                await self._finish(proc)
                return None
            data += bytes(self._frame_bytes - len(data))
            self._frames += 1
            return AudioFrame(data, self._sample_rate, self._channels, self._per_channel)
        except TimeoutError as exc:
            await self.aclose()
            raise FFmpegError(
                f"ffmpeg produced no audio for {self._frame_timeout:.0f} s and was stopped"
            ) from exc
        self._frames += 1
        return AudioFrame(data, self._sample_rate, self._channels, self._per_channel)

    async def _finish(self, proc: _Process) -> None:
        """EOF on stdout: check the exit status so a failed decode is not mistaken for the end."""
        try:
            returncode = await wait_within(proc.wait(), 5.0)
        except TimeoutError:
            await self.aclose()
            raise FFmpegError("ffmpeg did not exit after finishing its output") from None
        if self._stderr_task is not None:
            with contextlib.suppress(Exception):
                await wait_within(asyncio.shield(self._stderr_task), 1.0)
        if returncode != 0:
            detail = self._stderr_text()
            await self.aclose()
            raise FFmpegError(
                f"ffmpeg failed to decode {self._path.name} (exit code {returncode})"
                + (f": {detail}" if detail else "")
            )
        if self._frames == 0:
            detail = self._stderr_text()
            raise FFmpegError(
                f"{self._path.name} contains no decodable audio" + (f": {detail}" if detail else "")
            )

    async def aclose(self) -> None:
        """Terminate FFmpeg (then kill it) and release the pipes. Idempotent, cancellation-safe."""
        self._closed = True
        proc, self._proc = self._proc, None
        stderr_task, self._stderr_task = self._stderr_task, None
        if proc is not None and proc.returncode is None:
            with contextlib.suppress(ProcessLookupError):
                proc.terminate()
            try:
                await wait_within(proc.wait(), 2.0)
            except TimeoutError:
                with contextlib.suppress(ProcessLookupError):
                    proc.kill()
                with contextlib.suppress(Exception):
                    await wait_within(proc.wait(), 2.0)
        if stderr_task is not None and not stderr_task.done():
            stderr_task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await stderr_task
