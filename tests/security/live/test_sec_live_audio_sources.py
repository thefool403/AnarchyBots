"""Audio sources must never reach the network, a shell, a device or a file the app did not choose."""

from __future__ import annotations

import asyncio
import os
import re
import socket
import subprocess
import sys
import wave
from pathlib import Path
from typing import Any

import pytest

import AnarchyBots.live as live_package
from AnarchyBots.live import (
    AudioSourceError,
    FFmpegSource,
    LocalFileSource,
    PCMSource,
    WavFileSource,
    build_ffmpeg_args,
    validate_local_audio_path,
)

RATE = 8000
IS_WINDOWS = os.name == "nt"


def make_wav(path: Path) -> Path:
    with wave.open(str(path), "wb") as handle:
        handle.setnchannels(1)
        handle.setsampwidth(2)
        handle.setframerate(RATE)
        handle.writeframes(bytes(640))
    return path


# ----------------------------------------------------------------------------------- no URLs
URLS = [
    "http://169.254.169.254/latest/meta-data/iam/security-credentials/",
    "https://example.com/song.mp3",
    "HTTP://EXAMPLE.COM/A.MP3",
    "file:///etc/passwd",
    "file:C:/Windows/win.ini",
    "ftp://host/a.mp3",
    "rtmp://host/live/stream",
    "data:audio/mpeg;base64,AAAA",
    "concat:a.mp3|b.mp3",
    "  https://example.com/a.mp3",
    "javascript:alert(1)",
    "gopher://host/a.mp3",
]


@pytest.mark.parametrize("url", URLS)
def test_urls_are_never_accepted_as_audio_paths(url: str) -> None:
    with pytest.raises(AudioSourceError):
        validate_local_audio_path(url)
    for factory in (
        lambda: LocalFileSource(url, sample_rate=RATE),
        lambda: WavFileSource(url, sample_rate=RATE),
        lambda: FFmpegSource(url, sample_rate=RATE),
    ):
        with pytest.raises(AudioSourceError):
            factory()


@pytest.mark.parametrize(
    "bad",
    [
        "",
        "   ",
        "a.mp3\x00.txt",
        "\x00",
        "NUL",
        "CON.mp3",
        "COM1",
        "\\\\.\\pipe\\x",
        "\\\\host\\share\\a.mp3",
        "a.mp3:evil",
    ],
)
def test_empty_nul_device_unc_and_stream_paths_are_rejected(bad: str) -> None:
    with pytest.raises(AudioSourceError):
        validate_local_audio_path(bad)


@pytest.mark.parametrize("bad", [b"a.mp3", bytearray(b"a.mp3"), 123, None, 1.5, ["a.mp3"]])
def test_only_str_and_pathlike_are_accepted(bad: Any) -> None:
    with pytest.raises((AudioSourceError, TypeError)):
        validate_local_audio_path(bad)


async def test_the_sources_never_open_a_socket(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def forbidden(*_: Any, **__: Any) -> None:
        raise AssertionError("an audio source tried to use the network")

    # The event loop already exists (asyncio itself uses a socketpair on Windows), so the guard only
    # sees what the sources do.
    monkeypatch.setattr(socket.socket, "connect", forbidden)
    monkeypatch.setattr(socket, "getaddrinfo", forbidden)
    wav = make_wav(tmp_path / "a.wav")
    for source in (
        WavFileSource(wav, sample_rate=RATE),
        LocalFileSource(wav, sample_rate=RATE),
        PCMSource(bytes(640), sample_rate=RATE),
    ):
        while await source.read_frame() is not None:
            pass
        await source.aclose()


# ------------------------------------------------------------------------- files and traversal
def test_directories_are_not_audio_files(tmp_path: Path) -> None:
    with pytest.raises(AudioSourceError, match="not a regular file"):
        validate_local_audio_path(tmp_path)


@pytest.mark.skipif(IS_WINDOWS, reason="named pipes via mkfifo are POSIX only")
def test_fifos_are_never_opened(tmp_path: Path) -> None:
    fifo = tmp_path / "pipe.wav"
    os.mkfifo(fifo)
    with pytest.raises(AudioSourceError, match="not a regular file"):
        validate_local_audio_path(fifo)
    with pytest.raises(AudioSourceError):
        WavFileSource(fifo, sample_rate=RATE)  # would block forever if it were opened


def test_missing_files_do_not_leak_directory_layout(tmp_path: Path) -> None:
    secret_dir = tmp_path / "very-secret-dir"
    secret_dir.mkdir()
    with pytest.raises(AudioSourceError) as info:
        validate_local_audio_path(secret_dir / "nope.mp3")
    assert "very-secret-dir" not in str(info.value)
    assert "nope.mp3" in str(info.value)


def test_base_dir_blocks_traversal_and_absolute_escapes(tmp_path: Path) -> None:
    library = tmp_path / "library"
    library.mkdir()
    inside = make_wav(library / "ok.wav")
    outside = make_wav(tmp_path / "outside.wav")
    assert validate_local_audio_path(inside, base_dir=library) == inside.resolve()
    for attempt in (
        outside,
        library / ".." / "outside.wav",
        str(library) + os.sep + ".." + os.sep + "outside.wav",
    ):
        with pytest.raises(AudioSourceError, match="escapes"):
            validate_local_audio_path(attempt, base_dir=library)
    with pytest.raises(AudioSourceError, match="escapes"):
        WavFileSource(outside, sample_rate=RATE, base_dir=library)
    with pytest.raises(AudioSourceError, match="escapes"):
        FFmpegSource(library / ".." / "outside.wav", sample_rate=RATE, base_dir=library)


def test_base_dir_blocks_symlink_escapes(tmp_path: Path) -> None:
    library = tmp_path / "library"
    library.mkdir()
    outside = make_wav(tmp_path / "outside.wav")
    link = library / "innocent.wav"
    try:
        link.symlink_to(outside)
    except (OSError, NotImplementedError):
        pytest.skip("symlinks are not permitted here")
    with pytest.raises(AudioSourceError, match="escapes"):
        validate_local_audio_path(link, base_dir=library)
    # without a base_dir the app chose the path itself, so it resolves as usual
    assert validate_local_audio_path(link) == outside.resolve()


def test_base_dir_must_exist(tmp_path: Path) -> None:
    wav = make_wav(tmp_path / "a.wav")
    with pytest.raises(AudioSourceError, match="base_dir"):
        validate_local_audio_path(wav, base_dir=tmp_path / "missing")


@pytest.mark.parametrize(
    "name",
    [
        "list.m3u8",
        "list.m3u",
        "x.ffconcat",
        "x.txt",
        "stream.sdp",
        "tool.exe",
        "noext",
        "a.mp3.txt",
        "a.wav.bak",
    ],
)
def test_manifest_and_unknown_extensions_are_rejected(tmp_path: Path, name: str) -> None:
    path = tmp_path / name
    path.write_bytes(b"#EXTM3U\nfile:///etc/passwd\n")
    with pytest.raises(AudioSourceError, match="type not allowed"):
        validate_local_audio_path(path)
    with pytest.raises(AudioSourceError, match="type not allowed"):
        FFmpegSource(path, sample_rate=RATE)


def test_the_extension_check_is_case_insensitive_and_can_be_relaxed(tmp_path: Path) -> None:
    path = tmp_path / "SONG.MP3"
    path.write_bytes(b"ID3")
    assert validate_local_audio_path(path) == path.resolve()
    odd = tmp_path / "x.custom"
    odd.write_bytes(b"x")
    assert validate_local_audio_path(odd, extensions=None) == odd.resolve()
    assert validate_local_audio_path(odd, extensions=[".CUSTOM"]) == odd.resolve()


# --------------------------------------------------------------------------- FFmpeg isolation
def test_ffmpeg_uses_an_argument_list_with_a_closed_protocol_set(tmp_path: Path) -> None:
    path = tmp_path / "a b;c&d.mp3"
    path.write_bytes(b"ID3")
    args = FFmpegSource(path, sample_rate=RATE).argv
    assert isinstance(args, list)
    assert all(isinstance(a, str) for a in args)
    assert args.count(str(path.resolve())) == 1  # one argv element, never split or interpolated
    assert args[args.index("-protocol_whitelist") + 1] == "file,pipe"
    assert args.index("-protocol_whitelist") < args.index("-i")  # applies to the input
    assert "-nostdin" in args
    assert not {"-f lavfi", "lavfi", "concat", "-safe"} & set(args)
    assert not any(re.match(r"^\w+://", a) for a in args)


def test_a_file_named_like_an_option_cannot_become_one(tmp_path: Path) -> None:
    evil = tmp_path / "-i evil.mp3"
    evil.write_bytes(b"ID3")
    args = FFmpegSource(evil, sample_rate=RATE).argv
    value = args[args.index("-i") + 1]
    assert os.path.isabs(value)
    assert not value.startswith("-")
    assert args.count("-i") == 1


def test_ffmpeg_is_started_without_a_shell_and_without_secrets(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("ANARCHY_BOT_TOKEN", "anb_super_secret_token")
    monkeypatch.setenv("ANARCHY_WEBHOOK_SECRET", "whsec_hidden")
    monkeypatch.setenv("DATABASE_PASSWORD", "hunter2")
    monkeypatch.setenv("PATH", os.environ.get("PATH", ""))
    path = tmp_path / "ok.mp3"
    path.write_bytes(b"ID3")
    seen: dict[str, Any] = {}

    class Proc:
        stdout = None
        stderr = None
        returncode = 0

        async def wait(self) -> int:
            return 0

        def terminate(self) -> None: ...

        def kill(self) -> None: ...

    async def spawn(*argv: str, **kwargs: Any) -> Proc:
        seen["argv"], seen["kwargs"] = argv, kwargs
        return Proc()

    def no_shell(*_: Any, **__: Any) -> None:
        raise AssertionError("a shell was used")

    monkeypatch.setattr(asyncio, "create_subprocess_shell", no_shell)
    monkeypatch.setattr(subprocess, "getoutput", no_shell)
    monkeypatch.setattr(os, "system", no_shell)
    import AnarchyBots.live.ffmpeg as ffmpeg_module

    monkeypatch.setattr(ffmpeg_module.shutil, "which", lambda _n: "/usr/bin/ffmpeg")
    source = FFmpegSource(path, sample_rate=RATE, spawn=spawn)
    asyncio.run(source.start())
    assert all(isinstance(a, str) for a in seen["argv"])
    env = seen["kwargs"]["env"]
    assert "ANARCHY_BOT_TOKEN" not in env
    assert "ANARCHY_WEBHOOK_SECRET" not in env
    assert "DATABASE_PASSWORD" not in env
    assert "anb_super_secret_token" not in repr(seen)
    assert seen["kwargs"]["stdin"] is asyncio.subprocess.DEVNULL
    assert "shell" not in seen["kwargs"]
    assert FFmpegSource(path, sample_rate=RATE)._spawn is asyncio.create_subprocess_exec


def test_build_args_rejects_nonsense_even_if_called_directly() -> None:
    from AnarchyBots.live import FFmpegError

    with pytest.raises(FFmpegError):
        build_ffmpeg_args(
            "ffmpeg", "x.mp3", sample_rate=RATE, channels=1, max_duration=float("nan")
        )


# ------------------------------------------------------------------------------ source scan
FORBIDDEN = [
    (r"shell\s*=\s*True", "shell=True"),
    (r"create_subprocess_shell", "create_subprocess_shell"),
    (r"\bos\.system\b", "os.system"),
    (r"\bos\.popen\b", "os.popen"),
    (r"\bsubprocess\.getoutput\b", "subprocess.getoutput"),
    (r"(?<![\w.])eval\(", "eval("),
    (r"(?<![\w.])exec\(", "exec("),
    (r"\bpickle\b", "pickle"),
    (r"\bmarshal\b", "marshal"),
    (r"\bimport\s+requests\b|\burllib\.request\b|\burlopen\(|\bhttpx\b", "an HTTP client"),
]


def test_live_package_source_has_no_shell_eval_pickle_or_http_client() -> None:
    root = Path(live_package.__file__).parent
    offenders: list[str] = []
    for path in sorted(root.glob("*.py")):
        text = path.read_text(encoding="utf-8")
        for pattern, label in FORBIDDEN:
            if re.search(pattern, text):
                offenders.append(f"{path.name}: {label}")
    assert offenders == []


def test_importing_live_loads_no_network_client(tmp_path: Path) -> None:
    code = (
        "import sys, AnarchyBots.live; "
        "bad = [m for m in ('requests', 'aiohttp', 'urllib.request', 'livekit') if m in sys.modules]; "
        "print(bad)"
    )
    out = subprocess.run(  # noqa: S603 - fixed argv, no untrusted input
        [sys.executable, "-I", "-c", code], capture_output=True, text=True, check=True
    )
    assert out.stdout.strip() == "[]"
