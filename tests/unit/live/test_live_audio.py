"""PCM frames and the built-in sources."""

from __future__ import annotations

import asyncio
import math
import struct
import wave
from typing import TYPE_CHECKING

import pytest
from hypothesis import given
from hypothesis import strategies as st

import AnarchyBots.live.ffmpeg as ffmpeg_module
from AnarchyBots.live import (
    AudioFormatError,
    AudioFrame,
    AudioSource,
    AudioSourceError,
    LocalFileSource,
    PCMSource,
    QueueSource,
    SilenceSource,
    ToneSource,
    WavFileSource,
    frame_samples,
    slice_pcm,
)

if TYPE_CHECKING:
    from pathlib import Path

RATE = 8000  # 160 samples per 20 ms frame: keeps the tests tiny


async def drain(source: AudioSource, limit: int = 10_000) -> list[AudioFrame]:
    frames: list[AudioFrame] = []
    while len(frames) < limit:
        frame = await source.read_frame()
        if frame is None:
            break
        frames.append(frame)
    await source.aclose()
    return frames


def write_wav(path: Path, samples: bytes, *, rate: int = RATE, channels: int = 1) -> Path:
    with wave.open(str(path), "wb") as handle:
        handle.setnchannels(channels)
        handle.setsampwidth(2)
        handle.setframerate(rate)
        handle.writeframes(samples)
    return path


# ------------------------------------------------------------------------------------------ frames
def test_frame_samples() -> None:
    assert frame_samples(48_000, 20) == 960
    assert frame_samples(44_100, 20) == 882
    with pytest.raises(AudioFormatError):
        frame_samples(8_000, 0)


def test_audio_frame_validates_geometry_and_hides_bytes() -> None:
    frame = AudioFrame(bytes(320), RATE, 1, 160)
    assert frame.duration == pytest.approx(0.02)
    assert "samples=" not in repr(frame)
    assert AudioFrame(bytearray(320), RATE, 1, 160).samples == bytes(320)  # type: ignore[arg-type]
    for args in (
        (bytes(319), RATE, 1, 160),  # wrong length
        (bytes(320), RATE, 3, 160),  # bad channels
        (bytes(320), 100, 1, 160),  # bad rate
        (bytes(320), RATE, 1, 0),  # no samples
        (bytes(320), True, 1, 160),  # bool is not an int rate
        (bytes(640), RATE, True, 160),
    ):
        with pytest.raises(AudioFormatError):
            AudioFrame(*args)  # type: ignore[arg-type]


@given(
    st.binary(max_size=4000),
    st.sampled_from([1, 2]),
    st.sampled_from([10, 20, 40]),
)
def test_slice_pcm_property(data: bytes, channels: int, frame_ms: int) -> None:
    frames = list(slice_pcm(data, sample_rate=RATE, channels=channels, frame_ms=frame_ms))
    size = frame_samples(RATE, frame_ms) * channels * 2
    assert all(len(f.samples) == size for f in frames)
    joined = b"".join(f.samples for f in frames)
    assert joined[: len(data)] == data
    assert set(joined[len(data) :]) <= {0}  # padding is silence
    assert len(frames) == math.ceil(len(data) / size)


# ----------------------------------------------------------------------------------------- sources
async def test_pcm_source_pads_the_last_frame() -> None:
    data = bytes(range(256)) * 3  # 768 bytes = 2.4 frames of 320
    source = PCMSource(data, sample_rate=RATE)
    frames = await drain(source)
    assert [len(f.samples) for f in frames] == [320, 320, 320]
    assert frames[0].samples + frames[1].samples + frames[2].samples[:128] == data
    assert source.sample_rate == RATE
    assert source.channels == 1
    assert await source.read_frame() is None  # closed


def test_pcm_source_rejects_bad_input() -> None:
    with pytest.raises(AudioSourceError, match="limit"):
        PCMSource(bytes(100), sample_rate=RATE, max_bytes=50)
    with pytest.raises(AudioFormatError, match="whole number"):
        PCMSource(bytes(3), sample_rate=RATE)
    with pytest.raises(AudioFormatError, match="whole number"):
        PCMSource(bytes(6), sample_rate=RATE, channels=2)  # 6 bytes is not a whole stereo sample


async def test_silence_source_finite_and_endless() -> None:
    frames = await drain(SilenceSource(0.1, sample_rate=RATE))
    assert len(frames) == 5
    assert all(set(f.samples) == {0} for f in frames)
    endless = SilenceSource(None, sample_rate=RATE)
    for _ in range(25):
        assert await endless.read_frame() is not None
    await endless.aclose()
    assert await endless.read_frame() is None
    with pytest.raises(AudioSourceError):
        SilenceSource(-1.0, sample_rate=RATE)
    with pytest.raises(AudioSourceError):
        SilenceSource(math.inf, sample_rate=RATE)


async def test_tone_source_is_phase_continuous_and_bounded() -> None:
    frames = await drain(ToneSource(440.0, 0.1, sample_rate=RATE, amplitude=0.5))
    assert len(frames) == 5
    pcm = b"".join(f.samples for f in frames)
    samples = struct.unpack(f"<{len(pcm) // 2}h", pcm)
    assert max(samples) <= 0.5 * 32767
    assert min(samples) >= -0.5 * 32767
    assert max(samples) > 0.45 * 32767  # it is actually a tone, not silence
    expected = [
        int(0.5 * 32767 * math.sin(2 * math.pi * 440 * n / RATE)) for n in range(len(samples))
    ]
    assert list(samples) == expected  # no phase reset between frames


async def test_tone_source_stereo_duplicates_channels() -> None:
    frame = (await drain(ToneSource(300.0, 0.02, sample_rate=RATE, channels=2)))[0]
    pairs = struct.unpack("<" + "hh" * 160, frame.samples)
    assert all(pairs[i] == pairs[i + 1] for i in range(0, len(pairs), 2))


@pytest.mark.parametrize(
    "kwargs",
    [
        {"frequency": 5.0},
        {"frequency": RATE / 2},
        {"frequency": math.nan},
        {"duration": -1.0},
        {"duration": 10_000.0},
        {"amplitude": 0.0},
        {"amplitude": 1.5},
    ],
)
def test_tone_source_validates_arguments(kwargs: dict[str, float]) -> None:
    with pytest.raises(AudioSourceError):
        ToneSource(sample_rate=RATE, **kwargs)  # type: ignore[arg-type]


# ------------------------------------------------------------------------------------ queue source
async def test_queue_source_buffers_partial_frames_and_finishes() -> None:
    source = QueueSource(sample_rate=RATE, max_frames=8)
    await source.feed(bytes(200))  # less than one 320-byte frame: held back
    assert source.queued_frames == 0
    await source.feed(bytes(500))  # 700 bytes -> 2 frames queued, 60 bytes pending
    assert source.queued_frames == 2
    await source.finish()  # pads the 60-byte tail
    await source.finish()  # idempotent
    frames = await drain(source)
    assert len(frames) == 3
    with pytest.raises(AudioSourceError):
        await source.feed(b"x")


async def test_queue_source_applies_backpressure() -> None:
    source = QueueSource(sample_rate=RATE, max_frames=2)
    feeder = asyncio.create_task(source.feed(bytes(320 * 5)))
    await asyncio.sleep(0.01)
    assert not feeder.done()  # blocked: only 2 frames fit
    assert source.queued_frames == 2
    assert await source.read_frame() is not None
    await asyncio.sleep(0.01)
    assert source.queued_frames == 2  # refilled by the waiting feeder
    await source.aclose()  # drains the queue, which unblocks the feeder (and ends it with an error)
    with pytest.raises(AudioSourceError):
        await asyncio.wait_for(feeder, 30)


def test_queue_source_validates() -> None:
    with pytest.raises(AudioSourceError):
        QueueSource(sample_rate=RATE, max_frames=0)


# --------------------------------------------------------------------------------------- wav files
async def test_wav_source_streams_frames(tmp_path: Path) -> None:
    pcm = struct.pack("<800h", *range(800))  # 1600 bytes = 5 frames
    path = write_wav(tmp_path / "a.wav", pcm)
    source = WavFileSource(path, sample_rate=RATE, channels=1)
    frames = await drain(source)
    assert b"".join(f.samples for f in frames) == pcm
    assert len(frames) == 5


async def test_wav_source_pads_tail_and_honours_max_seconds(tmp_path: Path) -> None:
    pcm = bytes(range(256)) * 4  # 1024 bytes = 3.2 frames
    path = write_wav(tmp_path / "a.wav", pcm)
    assert len(await drain(WavFileSource(path, sample_rate=RATE))) == 4
    assert len(await drain(WavFileSource(path, sample_rate=RATE, max_seconds=0.04))) == 2


@pytest.mark.parametrize(
    ("rate", "channels"),
    [(16_000, 1), (RATE, 2)],
)
async def test_wav_source_rejects_a_mismatching_format(
    tmp_path: Path, rate: int, channels: int
) -> None:
    path = write_wav(tmp_path / "a.wav", bytes(640), rate=rate, channels=channels)
    source = WavFileSource(path, sample_rate=RATE, channels=1)
    with pytest.raises(AudioFormatError, match="convert it with FFmpegSource"):
        await source.read_frame()
    await source.aclose()


async def test_wav_source_rejects_non_wav_content(tmp_path: Path) -> None:
    path = tmp_path / "fake.wav"
    path.write_bytes(b"not a wav file at all")
    source = WavFileSource(path, sample_rate=RATE)
    with pytest.raises(AudioFormatError, match="not a readable"):
        await source.read_frame()


async def test_wav_source_empty_file_ends_immediately(tmp_path: Path) -> None:
    path = write_wav(tmp_path / "empty.wav", b"")
    assert await drain(WavFileSource(path, sample_rate=RATE)) == []


def test_wav_source_only_accepts_wav_paths(tmp_path: Path) -> None:
    path = tmp_path / "a.mp3"
    path.write_bytes(b"x")
    with pytest.raises(AudioSourceError, match="type not allowed"):
        WavFileSource(path, sample_rate=RATE)


async def test_wav_source_close_is_idempotent_and_stops_reading(tmp_path: Path) -> None:
    path = write_wav(tmp_path / "a.wav", bytes(3200))
    source = WavFileSource(path, sample_rate=RATE)
    assert await source.read_frame() is not None
    await source.aclose()
    await source.aclose()
    assert await source.read_frame() is None


# --------------------------------------------------------------------------------- local file source
async def test_local_file_source_reads_matching_wav_in_process(tmp_path: Path) -> None:
    path = write_wav(tmp_path / "a.wav", bytes(640))
    source = LocalFileSource(path, sample_rate=RATE)
    assert source.path == path.resolve()
    assert (source.sample_rate, source.channels) == (RATE, 1)
    frames = await drain(source)
    assert len(frames) == 2
    assert await source.read_frame() is None  # closed


async def test_local_file_source_falls_back_to_ffmpeg(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    created: list[dict[str, object]] = []

    class FakeFFmpeg:
        def __init__(self, path: Path, **kwargs: object) -> None:
            created.append({"path": path, **kwargs})
            self.sample_rate = RATE
            self.channels = 1
            self.closed = False

        async def read_frame(self) -> AudioFrame | None:
            return None

        async def aclose(self) -> None:
            self.closed = True

    monkeypatch.setattr(ffmpeg_module, "FFmpegSource", FakeFFmpeg)
    mp3 = tmp_path / "song.mp3"
    mp3.write_bytes(b"ID3")
    mismatched = write_wav(tmp_path / "wrong.wav", bytes(640), rate=16_000)
    forced = write_wav(tmp_path / "forced.wav", bytes(640))
    for path, prefer in ((mp3, False), (mismatched, False), (forced, True)):
        source = LocalFileSource(
            path, sample_rate=RATE, ffmpeg_path="/x/ffmpeg", prefer_ffmpeg=prefer
        )
        assert await source.read_frame() is None
        await source.aclose()
    assert [c["path"] for c in created] == [mp3.resolve(), mismatched.resolve(), forced.resolve()]
    assert created[0]["ffmpeg_path"] == "/x/ffmpeg"
    assert created[0]["sample_rate"] == RATE


def test_local_file_source_validates_the_path_eagerly(tmp_path: Path) -> None:
    with pytest.raises(AudioSourceError):
        LocalFileSource(tmp_path / "missing.wav", sample_rate=RATE)
    with pytest.raises(AudioFormatError):
        LocalFileSource(write_wav(tmp_path / "a.wav", bytes(4)), sample_rate=7)
