"""SB-03: FFmpeg chooses a demuxer by *content*, not by extension.

``validate_local_audio_path`` only checks the extension, so ``evil.m3u8`` renamed to ``evil.mp3`` passes it.
Current FFmpeg builds refuse the dangerous demuxers for such files on their own (verified against FFmpeg
9.0.2: "Not detecting m3u8/hls with non standard extension", "Unsafe file name"), but the SDK does not pin
an FFmpeg version, and a playlist/concat manifest is the classic way to make a decoder open *other* local
files (escaping ``base_dir``) or URLs. The SDK therefore refuses any file that looks like a text manifest
before FFmpeg ever sees it, independent of the installed FFmpeg.
"""

from __future__ import annotations

import shutil
from typing import TYPE_CHECKING, Any

import pytest

from AnarchyBots.live.errors import AudioSourceError
from AnarchyBots.live.ffmpeg import FFmpegSource

if TYPE_CHECKING:
    from pathlib import Path

RATE = 48_000
MANIFESTS = {
    "hls": "#EXTM3U\n#EXT-X-VERSION:3\n#EXTINF:1.0,\n../secret/other.wav\n#EXT-X-ENDLIST\n",
    "hls_bom_and_spaces": chr(0xFEFF) + "  \r\n#extm3u\n#EXTINF:1,\nfile:///etc/hostname\n",
    "concat": "ffconcat version 1.0\nfile '/etc/hostname'\n",
    "concat_upper": "FFCONCAT version 1.0\nfile 'x.wav'\n",
    "sdp": "v=0\no=- 0 0 IN IP4 127.0.0.1\ns=x\nm=audio 5004 RTP/AVP 0\n",
    "pls": "[playlist]\nFile1=http://169.254.169.254/\n",
    "xml": "<?xml version='1.0'?><MPD><Period/></MPD>",
    "html": "<!DOCTYPE html><html></html>",
    "plain_text": "just some words in a file, nothing binary at all\n" * 5,
}


async def _never_spawn(*argv: str, **kwargs: Any) -> Any:  # pragma: no cover - must not run
    raise AssertionError("ffmpeg must not be started for a manifest")


@pytest.mark.parametrize("name", sorted(MANIFESTS))
async def test_text_manifests_renamed_to_audio_are_refused_before_ffmpeg_runs(
    tmp_path: Path, name: str
) -> None:
    path = tmp_path / "track.mp3"
    path.write_text(MANIFESTS[name], encoding="utf-8")
    with pytest.raises(AudioSourceError, match="playlist/manifest"):
        FFmpegSource(path, sample_rate=RATE, spawn=_never_spawn)  # refused at construction


async def test_empty_and_binary_audio_headers_are_not_mistaken_for_text(tmp_path: Path) -> None:
    """Real containers always carry binary bytes in their first block."""
    headers = {
        "wav": b"RIFF\x24\x00\x00\x00WAVEfmt \x10\x00\x00\x00\x01\x00\x01\x00",
        "mp3_id3": b"ID3\x03\x00\x00\x00\x00\x00\x00" + bytes(200),
        "mp3_sync": b"\xff\xfb\x90\x00" + bytes(200),
        "ogg": b"OggS\x00\x02" + bytes(100),
        "flac": b"fLaC\x00\x00\x00\x22" + bytes(50),
        "m4a": b"\x00\x00\x00\x20ftypM4A \x00\x00\x00\x00",
    }
    for name, head in headers.items():
        path = tmp_path / f"{name}.mp3"
        path.write_bytes(head)
        # construction must succeed (decoding is ffmpeg's job); only manifests are refused here
        FFmpegSource(path, sample_rate=RATE, spawn=_never_spawn)


@pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="needs a real ffmpeg")
async def test_a_manifest_cannot_pull_in_a_file_outside_base_dir_with_real_ffmpeg(
    tmp_path: Path,
) -> None:
    import math
    import struct
    import wave

    base, secret = tmp_path / "base", tmp_path / "secret"
    base.mkdir()
    secret.mkdir()
    other = secret / "other.wav"
    with wave.open(str(other), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(RATE)
        w.writeframes(
            b"".join(struct.pack("<h", int(8000 * math.sin(i / 20))) for i in range(RATE // 2))
        )
    evil = base / "evil.mp3"
    evil.write_text(MANIFESTS["hls"], encoding="utf-8")
    with pytest.raises(AudioSourceError):
        FFmpegSource(evil, sample_rate=RATE, base_dir=base)
