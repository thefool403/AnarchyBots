"""PCM audio frames and provider-agnostic audio sources.

Everything published to a room is **16-bit little-endian signed PCM** in fixed-size frames
(:class:`AudioFrame`, 20 ms by default) at the sample rate / channel count of
:class:`~AnarchyBots.config.LiveConfig`. An :class:`AudioSource` is anything with
``sample_rate``, ``channels``, ``read_frame()`` and ``aclose()``; the SDK ships no music provider.

Safety (every item has a test in ``tests/security/live``):

* Local files only. A path that looks like a URL (``http:``, ``file:``, ``scheme://`` ...), a UNC path,
  a Windows device name or an alternate data stream is refused; the target must be a **regular file**
  (never a directory, FIFO or device) and, with ``base_dir``, must stay inside that directory after
  symlinks are resolved. The SDK never fetches anything from the network on behalf of a chat message.
* Bounded memory: in-memory and queued sources have hard size/depth limits.
* Cancellation-safe: ``aclose()`` is idempotent and every source can be abandoned at any ``await``.

Residual risk: the check-then-open window between validating a path and opening it (a local attacker who
can swap files in the audio directory) - keep the directory private.
"""

from __future__ import annotations

import array
import asyncio
import math
import os
import stat
import sys
import wave
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Final, Protocol, runtime_checkable

from AnarchyBots.live.errors import AudioFormatError, AudioSourceError
from AnarchyBots.media.errors import MediaSourceError
from AnarchyBots.media.source import validate_path_string

if TYPE_CHECKING:
    from collections.abc import Iterable, Iterator

__all__ = [
    "AudioFrame",
    "AudioSink",
    "AudioSource",
    "LocalFileSource",
    "PCMSource",
    "QueueSource",
    "SilenceSource",
    "ToneSource",
    "WavFileSource",
    "frame_samples",
    "slice_pcm",
    "validate_local_audio_path",
]

SAMPLE_WIDTH: Final = 2
"""Bytes per sample (int16)."""
MIN_SAMPLE_RATE: Final = 8_000
MAX_SAMPLE_RATE: Final = 192_000
DEFAULT_MAX_PCM_BYTES: Final = 256 * 1024 * 1024
"""Upper bound of an in-memory :class:`PCMSource` (about 25 minutes of 48 kHz mono)."""
_WAV_READ_AHEAD_S: Final = 1.0


def frame_samples(sample_rate: int, frame_ms: int) -> int:
    """Samples per channel in one frame of ``frame_ms`` milliseconds."""
    samples = sample_rate * frame_ms // 1000
    if samples < 1:
        msg = f"A {frame_ms} ms frame at {sample_rate} Hz holds no samples"
        raise AudioFormatError(msg)
    return samples


def check_format(sample_rate: object, channels: object) -> None:
    if type(sample_rate) is not int:  # also rejects bool
        raise AudioFormatError("sample_rate must be an integer")
    if not MIN_SAMPLE_RATE <= sample_rate <= MAX_SAMPLE_RATE:
        msg = f"sample_rate must be between {MIN_SAMPLE_RATE} and {MAX_SAMPLE_RATE} Hz"
        raise AudioFormatError(msg)
    if type(channels) is not int or channels not in (1, 2):
        raise AudioFormatError("channels must be 1 or 2")


@dataclass(frozen=True, slots=True)
class AudioFrame:
    """One block of interleaved int16 little-endian PCM.

    ``len(samples) == samples_per_channel * channels * 2`` is enforced. The raw bytes are excluded
    from ``repr``.
    """

    samples: bytes = field(repr=False)
    sample_rate: int
    channels: int
    samples_per_channel: int

    def __post_init__(self) -> None:
        check_format(self.sample_rate, self.channels)
        object.__setattr__(self, "samples", bytes(self.samples))  # accept bytearray/memoryview
        if self.samples_per_channel < 1:
            raise AudioFormatError("samples_per_channel must be positive")
        expected = self.samples_per_channel * self.channels * SAMPLE_WIDTH
        if len(self.samples) != expected:
            msg = f"Frame holds {len(self.samples)} bytes, expected {expected}"
            raise AudioFormatError(msg)

    @property
    def duration(self) -> float:
        """Playback time of the frame in seconds."""
        return self.samples_per_channel / self.sample_rate


@runtime_checkable
class AudioSource(Protocol):
    """Anything that yields PCM frames. ``read_frame`` returns ``None`` at the end of the stream."""

    @property
    def sample_rate(self) -> int:
        """Sample rate in Hz of every frame."""
        ...

    @property
    def channels(self) -> int:
        """Channel count (1 or 2) of every frame."""
        ...

    async def read_frame(self) -> AudioFrame | None:
        """The next frame, or ``None`` when the source is exhausted."""
        ...

    async def aclose(self) -> None:
        """Release resources; idempotent and safe to call at any time."""
        ...


@runtime_checkable
class AudioSink(Protocol):
    """The published RTC track as seen by the player (one per session)."""

    @property
    def sample_rate(self) -> int:
        """Sample rate in Hz the track was created with."""
        ...

    @property
    def channels(self) -> int:
        """Channel count the track was created with."""
        ...

    @property
    def paced(self) -> bool:
        """``True`` if ``capture_frame`` applies real-time back-pressure (the LiveKit source does);
        otherwise the player sleeps one frame duration per frame."""
        ...

    async def capture_frame(self, frame: AudioFrame) -> None:
        """Queue ``frame`` for transmission (may wait while the sink's buffer is full)."""
        ...

    def clear_queue(self) -> None:
        """Drop everything not yet transmitted (used by pause/stop)."""
        ...

    async def wait_for_playout(self) -> None:
        """Wait until everything queued has been played."""
        ...

    async def aclose(self) -> None:
        """Dispose of the sink; idempotent."""
        ...


# --------------------------------------------------------------------------------------------- helpers
def slice_pcm(
    data: bytes | bytearray | memoryview,
    *,
    sample_rate: int,
    channels: int = 1,
    frame_ms: int = 20,
) -> Iterator[AudioFrame]:
    """Cut raw PCM into frames; the last partial frame is padded with silence."""
    check_format(sample_rate, channels)
    per_channel = frame_samples(sample_rate, frame_ms)
    size = per_channel * channels * SAMPLE_WIDTH
    view = memoryview(data).cast("B")
    for start in range(0, len(view), size):
        chunk = bytes(view[start : start + size])
        if len(chunk) < size:
            chunk = chunk + bytes(size - len(chunk))
        yield AudioFrame(chunk, sample_rate, channels, per_channel)


class _FrameIterSource:
    """Shared plumbing of the synchronous in-memory sources."""

    def __init__(self, frames: Iterable[AudioFrame], sample_rate: int, channels: int) -> None:
        self._frames: Iterator[AudioFrame] | None = iter(frames)
        self._sample_rate = sample_rate
        self._channels = channels

    @property
    def sample_rate(self) -> int:
        return self._sample_rate

    @property
    def channels(self) -> int:
        return self._channels

    async def read_frame(self) -> AudioFrame | None:
        if self._frames is None:
            return None
        frame = next(self._frames, None)
        if frame is None:
            self._frames = None
        else:
            await asyncio.sleep(0)  # never monopolise the loop while pulling frames
        return frame

    async def aclose(self) -> None:
        self._frames = None


class PCMSource(_FrameIterSource):
    """Raw int16 little-endian PCM held in memory (bounded by ``max_bytes``)."""

    def __init__(
        self,
        data: bytes | bytearray | memoryview,
        *,
        sample_rate: int,
        channels: int = 1,
        frame_ms: int = 20,
        max_bytes: int = DEFAULT_MAX_PCM_BYTES,
    ) -> None:
        check_format(sample_rate, channels)
        view = memoryview(data)
        if view.nbytes > max_bytes:
            msg = f"PCM data is larger than the {max_bytes}-byte limit"
            raise AudioSourceError(msg)
        if view.nbytes % (SAMPLE_WIDTH * channels):
            raise AudioFormatError("PCM data is not a whole number of samples")
        super().__init__(
            slice_pcm(bytes(view), sample_rate=sample_rate, channels=channels, frame_ms=frame_ms),
            sample_rate,
            channels,
        )


class SilenceSource(_FrameIterSource):
    """Silence for ``duration`` seconds (``None`` = endless; stop it with ``aclose()``)."""

    def __init__(
        self,
        duration: float | None = 1.0,
        *,
        sample_rate: int,
        channels: int = 1,
        frame_ms: int = 20,
    ) -> None:
        check_format(sample_rate, channels)
        per_channel = frame_samples(sample_rate, frame_ms)
        if duration is not None and (not math.isfinite(duration) or duration < 0):
            raise AudioSourceError("duration must be a non-negative finite number")
        silent = bytes(per_channel * channels * SAMPLE_WIDTH)
        total = None if duration is None else math.ceil(duration * sample_rate / per_channel)

        def generate() -> Iterator[AudioFrame]:
            produced = 0
            while total is None or produced < total:
                yield AudioFrame(silent, sample_rate, channels, per_channel)
                produced += 1

        super().__init__(generate(), sample_rate, channels)


class ToneSource(_FrameIterSource):
    """A phase-continuous sine tone (handy for tests, connectivity checks and "beep" cues)."""

    MAX_DURATION_S: Final = 3600.0

    def __init__(
        self,
        frequency: float = 440.0,
        duration: float = 1.0,
        *,
        sample_rate: int,
        channels: int = 1,
        frame_ms: int = 20,
        amplitude: float = 0.3,
    ) -> None:
        check_format(sample_rate, channels)
        per_channel = frame_samples(sample_rate, frame_ms)
        if not (math.isfinite(frequency) and 20.0 <= frequency < sample_rate / 2):
            raise AudioSourceError("frequency must be between 20 Hz and the Nyquist frequency")
        if not (math.isfinite(duration) and 0 <= duration <= self.MAX_DURATION_S):
            msg = f"duration must be between 0 and {self.MAX_DURATION_S:.0f} seconds"
            raise AudioSourceError(msg)
        if not (math.isfinite(amplitude) and 0.0 < amplitude <= 1.0):
            raise AudioSourceError("amplitude must be in (0, 1]")
        total = math.ceil(duration * sample_rate / per_channel)
        step = 2.0 * math.pi * frequency / sample_rate
        peak = amplitude * 32767.0

        def generate() -> Iterator[AudioFrame]:
            index = 0
            for _ in range(total):
                block = array.array("h")
                for n in range(per_channel):
                    value = int(peak * math.sin(step * (index + n)))
                    block.extend([value] * channels)
                index += per_channel
                if sys.byteorder == "big":  # pragma: no cover - platform specific
                    block.byteswap()
                yield AudioFrame(block.tobytes(), sample_rate, channels, per_channel)

        super().__init__(generate(), sample_rate, channels)


class QueueSource:
    """A push-based source: feed PCM from a producer (decoder, TTS engine ...) with back-pressure.

    ``feed`` awaits while ``max_frames`` frames are already waiting, so memory stays bounded;
    ``finish`` marks the end of the stream (queued frames are still delivered).
    """

    def __init__(
        self,
        *,
        sample_rate: int,
        channels: int = 1,
        frame_ms: int = 20,
        max_frames: int = 256,
    ) -> None:
        check_format(sample_rate, channels)
        if max_frames < 1:
            raise AudioSourceError("max_frames must be at least 1")
        self._sample_rate = sample_rate
        self._channels = channels
        self._per_channel = frame_samples(sample_rate, frame_ms)
        self._frame_bytes = self._per_channel * channels * SAMPLE_WIDTH
        self._queue: asyncio.Queue[AudioFrame | None] = asyncio.Queue(maxsize=max_frames)
        self._pending = bytearray()
        self._finished = False
        self._closed = False

    @property
    def sample_rate(self) -> int:
        return self._sample_rate

    @property
    def channels(self) -> int:
        return self._channels

    @property
    def queued_frames(self) -> int:
        """Frames currently waiting to be read."""
        return self._queue.qsize()

    async def feed(self, pcm: bytes | bytearray | memoryview) -> None:
        """Append PCM (any length); waits while the queue is full."""
        if self._closed or self._finished:
            raise AudioSourceError("The queue source is closed")
        self._pending.extend(pcm)
        while len(self._pending) >= self._frame_bytes:
            chunk = bytes(self._pending[: self._frame_bytes])
            del self._pending[: self._frame_bytes]
            await self._queue.put(
                AudioFrame(chunk, self._sample_rate, self._channels, self._per_channel)
            )
            if self._closed:
                raise AudioSourceError("The queue source was closed while feeding")

    async def finish(self) -> None:
        """Flush the partial tail (padded with silence) and mark the end of the stream."""
        if self._finished or self._closed:
            return
        self._finished = True
        if self._pending:
            chunk = bytes(self._pending) + bytes(self._frame_bytes - len(self._pending))
            self._pending.clear()
            await self._queue.put(
                AudioFrame(chunk, self._sample_rate, self._channels, self._per_channel)
            )
        await self._queue.put(None)

    async def read_frame(self) -> AudioFrame | None:
        if self._closed:
            return None
        frame = await self._queue.get()
        if frame is None:
            self._closed = True
        return frame

    async def aclose(self) -> None:
        if self._closed and self._queue.empty():
            return
        self._closed = True
        self._pending.clear()
        while not self._queue.empty():  # unblock producers waiting in put()
            self._queue.get_nowait()


# ------------------------------------------------------------------------------------- local files
#: Extensions a *local* audio file may have. Playlist/manifest formats (``.m3u8``, ``.ffconcat``,
#: ``.sdp`` ...) are deliberately absent: they can make a demuxer open other files or URLs.
DEFAULT_AUDIO_EXTENSIONS: Final = frozenset(
    {
        ".wav",
        ".mp3",
        ".flac",
        ".ogg",
        ".oga",
        ".opus",
        ".m4a",
        ".aac",
        ".wma",
        ".webm",
        ".mka",
        ".aif",
        ".aiff",
        ".mp4",
    }
)


def validate_local_audio_path(
    path: str | os.PathLike[str],
    *,
    base_dir: str | os.PathLike[str] | None = None,
    extensions: Iterable[str] | None = DEFAULT_AUDIO_EXTENSIONS,
) -> Path:
    """Return the resolved path of a safe local audio file or raise :class:`AudioSourceError`.

    Rejects URLs, ``file:`` forms, UNC paths, Windows device namespaces/reserved names, alternate data
    streams, anything that is not a *regular file*, files outside ``base_dir`` (symlinks resolved), and
    extensions outside ``extensions`` (pass ``None`` to skip the extension check).
    """
    try:
        text = os.fsdecode(path)
    except TypeError as exc:
        raise AudioSourceError("Audio path must be a str or os.PathLike") from exc
    if isinstance(path, bytes | bytearray):
        raise AudioSourceError("Audio path must be a str or os.PathLike")
    try:
        validate_path_string(text)
    except MediaSourceError as exc:
        reason = str(exc).split(":", 1)[0].replace("media sources", "audio sources")
        raise AudioSourceError(f"Audio path rejected: {reason}") from exc
    try:
        resolved = Path(text).resolve(strict=True)
    except FileNotFoundError as exc:
        raise AudioSourceError(f"Audio file not found: {Path(text).name or '<path>'}") from exc
    except (OSError, RuntimeError, ValueError) as exc:
        raise AudioSourceError("Audio path could not be resolved") from exc
    if base_dir is not None:
        try:
            base = Path(os.fspath(base_dir)).resolve(strict=True)
        except (OSError, RuntimeError, ValueError) as exc:
            raise AudioSourceError("base_dir does not exist or cannot be resolved") from exc
        if not resolved.is_relative_to(base):
            raise AudioSourceError(
                f"Audio path escapes the allowed base directory: {resolved.name}"
            )
    try:
        mode = resolved.stat().st_mode
    except OSError as exc:
        raise AudioSourceError(f"Audio file cannot be inspected: {resolved.name}") from exc
    if not stat.S_ISREG(mode):
        raise AudioSourceError(f"Audio path is not a regular file: {resolved.name}")
    if extensions is not None:
        allowed = {e.lower() for e in extensions}
        if resolved.suffix.lower() not in allowed:
            raise AudioSourceError(f"Audio file type not allowed: {resolved.suffix or '(none)'}")
    return resolved


class WavFileSource:
    """A 16-bit PCM ``.wav`` file read with the standard library (no extra dependencies).

    The file must already match the published format (``sample_rate`` / ``channels``); for anything
    else use :class:`~AnarchyBots.live.ffmpeg.FFmpegSource`, which converts. Reads are done in a worker
    thread in ~1 s blocks, so the event loop is never blocked by disk I/O.
    """

    def __init__(
        self,
        path: str | os.PathLike[str],
        *,
        sample_rate: int,
        channels: int = 1,
        frame_ms: int = 20,
        base_dir: str | os.PathLike[str] | None = None,
        max_seconds: float | None = None,
    ) -> None:
        check_format(sample_rate, channels)
        self._path = validate_local_audio_path(path, base_dir=base_dir, extensions={".wav"})
        self._sample_rate = sample_rate
        self._channels = channels
        self._per_channel = frame_samples(sample_rate, frame_ms)
        self._frame_bytes = self._per_channel * channels * SAMPLE_WIDTH
        self._max_frames = (
            None
            if max_seconds is None
            else math.ceil(max_seconds * sample_rate / self._per_channel)
        )
        self._wav: wave.Wave_read | None = None
        self._buffer = bytearray()
        self._eof = False
        self._closed = False
        self._emitted = 0

    @property
    def sample_rate(self) -> int:
        return self._sample_rate

    @property
    def channels(self) -> int:
        return self._channels

    def _open_blocking(self) -> None:
        try:
            wav = wave.open(str(self._path), "rb")  # noqa: SIM115 - closed in aclose()
        except (wave.Error, EOFError, OSError) as exc:
            raise AudioFormatError(
                f"{self._path.name} is not a readable 16-bit PCM WAV file; use FFmpegSource"
            ) from exc
        if (
            wav.getsampwidth() != SAMPLE_WIDTH
            or wav.getnchannels() != self._channels
            or wav.getframerate() != self._sample_rate
        ):
            found = (wav.getframerate(), wav.getnchannels(), wav.getsampwidth() * 8)
            wav.close()
            raise AudioFormatError(
                f"{self._path.name} is {found[0]} Hz / {found[1]} ch / {found[2]}-bit but the track "
                f"is {self._sample_rate} Hz / {self._channels} ch / 16-bit; convert it with FFmpegSource"
            )
        self._wav = wav

    async def probe(self) -> None:
        """Open the file and validate its header (idempotent); raises :class:`AudioFormatError`."""
        if self._wav is None and not self._closed:
            await asyncio.to_thread(self._open_blocking)

    def _read_block(self) -> bytes:
        wav = self._wav
        if wav is None:
            return b""
        try:
            return wav.readframes(int(self._sample_rate * _WAV_READ_AHEAD_S))
        except (wave.Error, EOFError, OSError) as exc:
            raise AudioFormatError(f"{self._path.name} could not be read") from exc

    async def read_frame(self) -> AudioFrame | None:
        if self._closed:
            return None
        if self._wav is None and not self._eof:
            await self.probe()
        if self._max_frames is not None and self._emitted >= self._max_frames:
            return None
        if len(self._buffer) < self._frame_bytes and not self._eof:
            block = await asyncio.to_thread(self._read_block)
            if block:
                self._buffer.extend(block)
            else:
                self._eof = True
        if not self._buffer:
            return None
        chunk = bytes(self._buffer[: self._frame_bytes])
        del self._buffer[: self._frame_bytes]
        if len(chunk) < self._frame_bytes:
            chunk += bytes(self._frame_bytes - len(chunk))
        self._emitted += 1
        return AudioFrame(chunk, self._sample_rate, self._channels, self._per_channel)

    async def aclose(self) -> None:
        self._closed = True
        wav, self._wav = self._wav, None
        self._buffer.clear()
        if wav is not None:
            await asyncio.to_thread(wav.close)


class LocalFileSource:
    """A local audio file of any supported type, safely.

    ``.wav`` files that already match the track format are decoded in-process; everything else (and
    mismatching WAVs) goes through FFmpeg (:mod:`AnarchyBots.live.ffmpeg`), which is only looked up when
    needed. The path is validated immediately (:func:`validate_local_audio_path`); nothing is opened until
    the first frame is read.
    """

    def __init__(
        self,
        path: str | os.PathLike[str],
        *,
        sample_rate: int,
        channels: int = 1,
        frame_ms: int = 20,
        base_dir: str | os.PathLike[str] | None = None,
        ffmpeg_path: str | None = None,
        prefer_ffmpeg: bool = False,
        max_seconds: float | None = None,
    ) -> None:
        check_format(sample_rate, channels)
        self._path = validate_local_audio_path(path, base_dir=base_dir)
        self._sample_rate = sample_rate
        self._channels = channels
        self._frame_ms = frame_ms
        self._base_dir = base_dir
        self._ffmpeg_path = ffmpeg_path
        self._prefer_ffmpeg = prefer_ffmpeg
        self._max_seconds = max_seconds
        self._inner: AudioSource | None = None
        self._closed = False

    @property
    def path(self) -> Path:
        """The validated, resolved file path."""
        return self._path

    @property
    def sample_rate(self) -> int:
        return self._sample_rate

    @property
    def channels(self) -> int:
        return self._channels

    async def _choose(self) -> AudioSource:
        from AnarchyBots.live.ffmpeg import FFmpegSource

        if self._path.suffix.lower() == ".wav" and not self._prefer_ffmpeg:
            wav = WavFileSource(
                self._path,
                sample_rate=self._sample_rate,
                channels=self._channels,
                frame_ms=self._frame_ms,
                base_dir=self._base_dir,
                max_seconds=self._max_seconds,
            )
            try:
                await wav.probe()
            except AudioFormatError:
                await wav.aclose()
            else:
                return wav
        return FFmpegSource(
            self._path,
            sample_rate=self._sample_rate,
            channels=self._channels,
            frame_ms=self._frame_ms,
            ffmpeg_path=self._ffmpeg_path,
            base_dir=self._base_dir,
            max_duration=self._max_seconds,
        )

    async def read_frame(self) -> AudioFrame | None:
        if self._closed:
            return None
        if self._inner is None:
            self._inner = await self._choose()
        return await self._inner.read_frame()

    async def aclose(self) -> None:
        self._closed = True
        inner, self._inner = self._inner, None
        if inner is not None:
            await inner.aclose()
