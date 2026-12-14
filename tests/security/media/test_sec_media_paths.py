"""Path safety: traversal, symlink escape, URLs, devices, FIFOs, TOCTOU and Windows oddities."""

from __future__ import annotations

import os
import pathlib
import socket
import stat
import sys

import pytest

from AnarchyBots.media import MediaSourceError, MediaTooLargeError, read_media_source
from AnarchyBots.media.source import validate_path_string

pytestmark = pytest.mark.security

IS_WINDOWS = sys.platform == "win32"


@pytest.fixture
def png_bytes(imgs) -> bytes:
    return imgs.png(3, 3)


@pytest.fixture
def sandbox(tmp_path: pathlib.Path, png_bytes: bytes) -> pathlib.Path:
    """``tmp/uploads`` (allowed) next to ``tmp/secret.png`` (outside)."""
    uploads = tmp_path / "uploads"
    uploads.mkdir()
    (uploads / "ok.png").write_bytes(png_bytes)
    (tmp_path / "secret.png").write_bytes(png_bytes)
    return uploads


class TestTraversal:
    def test_dotdot_escape_is_blocked(self, sandbox: pathlib.Path) -> None:
        with pytest.raises(MediaSourceError, match="escapes"):
            read_media_source(sandbox / ".." / "secret.png", base_dir=sandbox)

    def test_string_dotdot_escape_is_blocked(self, sandbox: pathlib.Path) -> None:
        with pytest.raises(MediaSourceError, match="escapes"):
            read_media_source(f"{sandbox}{os.sep}..{os.sep}secret.png", base_dir=sandbox)

    def test_absolute_path_outside_is_blocked(self, sandbox: pathlib.Path) -> None:
        with pytest.raises(MediaSourceError, match="escapes"):
            read_media_source((sandbox.parent / "secret.png").resolve(), base_dir=sandbox)

    def test_sibling_with_common_prefix_is_blocked(
        self, sandbox: pathlib.Path, png_bytes: bytes
    ) -> None:
        sibling = sandbox.parent / "uploads-evil"
        sibling.mkdir()
        (sibling / "x.png").write_bytes(png_bytes)
        with pytest.raises(MediaSourceError, match="escapes"):
            read_media_source(sibling / "x.png", base_dir=sandbox)

    def test_inside_dotdot_that_stays_inside_is_fine(
        self, sandbox: pathlib.Path, png_bytes: bytes
    ) -> None:
        (sandbox / "sub").mkdir()
        assert (
            read_media_source(sandbox / "sub" / ".." / "ok.png", base_dir=sandbox).data == png_bytes
        )

    def test_error_does_not_leak_directories(self, sandbox: pathlib.Path) -> None:
        with pytest.raises(MediaSourceError) as info:
            read_media_source(sandbox / ".." / "secret.png", base_dir=sandbox)
        assert str(sandbox.parent) not in str(info.value)

    def test_symlink_escape_is_blocked(self, sandbox: pathlib.Path) -> None:
        link = sandbox / "innocent.png"
        try:
            link.symlink_to(sandbox.parent / "secret.png")
        except (OSError, NotImplementedError):
            pytest.skip("cannot create symlinks on this system (privilege)")
        with pytest.raises(MediaSourceError, match="escapes"):
            read_media_source(link, base_dir=sandbox)

    def test_symlink_inside_base_is_allowed(self, sandbox: pathlib.Path, png_bytes: bytes) -> None:
        link = sandbox / "alias.png"
        try:
            link.symlink_to(sandbox / "ok.png")
        except (OSError, NotImplementedError):
            pytest.skip("cannot create symlinks on this system (privilege)")
        assert read_media_source(link, base_dir=sandbox).data == png_bytes

    def test_symlink_loop_is_a_clean_error(self, sandbox: pathlib.Path) -> None:
        a, b = sandbox / "a.png", sandbox / "b.png"
        try:
            a.symlink_to(b)
            b.symlink_to(a)
        except (OSError, NotImplementedError):
            pytest.skip("cannot create symlinks on this system (privilege)")
        with pytest.raises(MediaSourceError):
            read_media_source(a, base_dir=sandbox)

    def test_tilde_is_not_expanded(
        self, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("HOME", str(tmp_path))
        monkeypatch.setenv("USERPROFILE", str(tmp_path))
        with pytest.raises(MediaSourceError, match="not found"):
            read_media_source("~/secret.png")


class TestUrlsAreNeverFetched:
    @pytest.mark.parametrize(
        "text",
        [
            "http://example.com/a.png",
            "https://example.com/a.png",
            "HTTPS://EXAMPLE.COM/a.png",
            " https://example.com/a.png",
            "ftp://example.com/a.png",
            "file:///etc/passwd",
            "file:/etc/passwd",
            "data:image/png;base64,iVBORw0KGgo=",
            "javascript:alert(1)",
            "blob:https://example.com/uuid",
            "ws://example.com/socket",
            "smb://server/share/a.png",
            "s3://bucket/a.png",
            "https://169.254.169.254/latest/meta-data/",
        ],
    )
    def test_url_like_strings_are_refused_without_any_network(
        self, text: str, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        def no_network(*_a: object, **_k: object) -> None:
            raise AssertionError("network access attempted")

        monkeypatch.setattr(socket, "getaddrinfo", no_network)
        monkeypatch.setattr(socket.socket, "connect", no_network)
        with pytest.raises(MediaSourceError, match="URLs are not accepted"):
            read_media_source(text)

    def test_media_package_does_not_load_a_network_client(self) -> None:
        import subprocess

        code = (
            "import sys, AnarchyBots.media; "
            "bad = {'httpx', 'requests', 'aiohttp', 'urllib.request', 'http.client'}; "
            "bad &= set(sys.modules); "
            "sys.exit(1 if bad else 0)"
        )
        assert subprocess.run([sys.executable, "-c", code], check=False).returncode == 0  # noqa: S603


class TestStringValidation:
    @pytest.mark.parametrize("text", ["", " ", "\t\n", "a\x00b.png", "\x00"])
    def test_empty_or_nul(self, text: str) -> None:
        with pytest.raises(MediaSourceError):
            validate_path_string(text)

    @pytest.mark.parametrize(
        "text",
        [
            "\\\\?\\C:\\Windows\\win.ini",
            "\\\\.\\PhysicalDrive0",
            "\\\\.\\COM1",
            "\\\\server\\share\\a.png",
            "//server/share/a.png",
            "\\\\?\\UNC\\server\\share\\a.png",
        ],
    )
    def test_windows_namespaces_and_unc_refused(self, text: str) -> None:
        with pytest.raises(MediaSourceError, match="UNC paths"):
            validate_path_string(text, windows=True)

    @pytest.mark.parametrize(
        "text",
        ["a.png:hidden", "C:\\img\\a.png:stream", "C:\\img\\a.png::$DATA", "dir\\a:b.png"],
    )
    def test_alternate_data_streams_refused(self, text: str) -> None:
        with pytest.raises(MediaSourceError, match="alternate data streams"):
            validate_path_string(text, windows=True)

    @pytest.mark.parametrize(
        "text",
        [
            "NUL",
            "nul.png",
            "CON",
            "con.txt",
            "PRN",
            "AUX.png",
            "COM1",
            "com9.png",
            "LPT1",
            "lpt3.PNG",
            "C:\\images\\NUL.png",
            "images/con",
            "CONIN$",
            "CONOUT$",
            "nul .png",
            "nul..png",
        ],
    )
    def test_reserved_device_names_refused_on_windows(self, text: str) -> None:
        with pytest.raises(MediaSourceError, match="Reserved Windows device"):
            validate_path_string(text, windows=True)

    @pytest.mark.parametrize(
        "text",
        [
            "C:\\images\\a.png",
            "C:/images/a.png",
            "images\\a.png",
            "c:a.png",
            "console.png",
            "nulled.png",
            "com10.png",
        ],
    )
    def test_ordinary_windows_paths_pass(self, text: str) -> None:
        validate_path_string(text, windows=True)

    @pytest.mark.parametrize("text", ["NUL.png", "con", "a:b.png", "\\\\server\\share"])
    def test_windows_rules_do_not_apply_on_posix(self, text: str) -> None:
        validate_path_string(text, windows=False)

    def test_url_check_applies_on_every_platform(self) -> None:
        for windows in (True, False):
            with pytest.raises(MediaSourceError, match="URLs"):
                validate_path_string("https://x.example/a.png", windows=windows)

    def test_names_containing_a_colon_are_not_mistaken_for_urls_on_posix(self) -> None:
        validate_path_string("photo:1.png", windows=False)
        validate_path_string("report:final/a.png", windows=False)


class TestFileTypes:
    def test_directory(self, tmp_path: pathlib.Path) -> None:
        with pytest.raises(MediaSourceError, match="not a regular file"):
            read_media_source(tmp_path)

    def test_null_device(self) -> None:
        with pytest.raises(MediaSourceError):
            read_media_source(os.devnull)

    @pytest.mark.skipif(IS_WINDOWS, reason="needs /dev")
    def test_infinite_device_is_refused_before_reading(self) -> None:
        with pytest.raises(MediaSourceError, match="not a regular file"):
            read_media_source("/dev/zero")

    @pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="POSIX FIFOs only")
    @pytest.mark.timeout(10)
    def test_fifo_is_never_opened(self, tmp_path: pathlib.Path) -> None:
        fifo = tmp_path / "pipe.png"
        os.mkfifo(fifo)  # opening this for reading would block forever
        with pytest.raises(MediaSourceError, match="not a regular file"):
            read_media_source(fifo)

    def test_oversized_file_is_never_opened_or_read(
        self, tmp_path: pathlib.Path, imgs, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        path = tmp_path / "huge.png"
        path.write_bytes(imgs.png(trailing=b"\x00" * 10_000))

        def forbidden(*_a: object, **_k: object) -> int:
            raise AssertionError("an oversize file must be rejected from its stat, before open()")

        monkeypatch.setattr(os, "open", forbidden)
        with pytest.raises(MediaTooLargeError):
            read_media_source(path, max_bytes=1000)

    def test_file_that_grows_after_stat_is_still_bounded(
        self, tmp_path: pathlib.Path, imgs, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """stat() says small, but the file is huge by the time it is read: reading stays bounded."""
        path = tmp_path / "grows.png"
        path.write_bytes(imgs.png())
        real_stat = pathlib.Path.stat

        def lying_stat(self: pathlib.Path, *a: object, **k: object) -> os.stat_result:
            result = real_stat(self, *a, **k)
            if self.name == "grows.png":
                fields = list(result)
                fields[stat.ST_SIZE] = 10
                return os.stat_result(fields)
            return result

        path.write_bytes(imgs.png(trailing=b"\x00" * 50_000))
        monkeypatch.setattr(pathlib.Path, "stat", lying_stat)
        with pytest.raises(MediaTooLargeError):
            read_media_source(path, max_bytes=2000)

    def test_swapped_inode_between_stat_and_open_is_detected(
        self, tmp_path: pathlib.Path, png_bytes: bytes, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        path = tmp_path / "swap.png"
        path.write_bytes(png_bytes)
        if not path.stat().st_ino:
            pytest.skip("filesystem does not report inode numbers")
        real_fstat = os.fstat

        def swapped(fd: int) -> os.stat_result:
            result = real_fstat(fd)
            fields = list(result)
            fields[stat.ST_INO] = (
                result.st_ino + 1
            )  # a different file than the one that was stat-ed
            return os.stat_result(fields)

        monkeypatch.setattr(os, "fstat", swapped)
        with pytest.raises(MediaSourceError, match="changed while being opened"):
            read_media_source(path)

    def test_path_replaced_by_a_non_regular_file_is_detected(
        self, tmp_path: pathlib.Path, png_bytes: bytes, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        path = tmp_path / "swap2.png"
        path.write_bytes(png_bytes)
        real_fstat = os.fstat

        def as_directory(fd: int) -> os.stat_result:
            fields = list(real_fstat(fd))
            fields[stat.ST_MODE] = stat.S_IFDIR | 0o755
            return os.stat_result(fields)

        monkeypatch.setattr(os, "fstat", as_directory)
        with pytest.raises(MediaSourceError, match="changed while being opened"):
            read_media_source(path)

    def test_descriptor_is_closed_even_when_validation_fails(
        self, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        path = tmp_path / "text.png"
        path.write_bytes(b"not an image at all")
        opened: list[int] = []
        closed: list[int] = []
        real_open, real_close = os.open, os.close

        def spy_open(*a: object, **k: object) -> int:
            fd = real_open(*a, **k)  # type: ignore[arg-type]
            opened.append(fd)
            return fd

        def spy_close(fd: int) -> None:
            closed.append(fd)
            real_close(fd)

        monkeypatch.setattr(os, "open", spy_open)
        monkeypatch.setattr(os, "close", spy_close)
        with pytest.raises(Exception, match="Not a PNG"):
            read_media_source(path)
        assert opened
        assert set(opened) <= set(closed)


@pytest.mark.skipif(not IS_WINDOWS, reason="Windows-only path forms")
class TestRealWindowsPaths:
    def test_reserved_device_names(self) -> None:
        for name in ("NUL", "con", "COM1", "nul.png"):
            with pytest.raises(MediaSourceError):
                read_media_source(name)

    def test_extended_length_and_device_prefixes(self) -> None:
        for name in ("\\\\?\\C:\\Windows\\win.ini", "\\\\.\\C:", "\\\\localhost\\c$\\a.png"):
            with pytest.raises(MediaSourceError):
                read_media_source(name)

    def test_junction_escape_is_blocked(self, sandbox: pathlib.Path, png_bytes: bytes) -> None:
        """Directory junctions need no privilege and are followed like symlinks."""
        import subprocess

        outside = sandbox.parent / "outside"
        outside.mkdir()
        (outside / "loot.png").write_bytes(png_bytes)
        junction = sandbox / "innocent-dir"
        made = subprocess.run(  # noqa: S603
            ["cmd", "/c", "mklink", "/J", str(junction), str(outside)],  # noqa: S607
            capture_output=True,
            check=False,
        )
        if made.returncode != 0:
            pytest.skip("cannot create a junction here")
        with pytest.raises(MediaSourceError, match="escapes"):
            read_media_source(junction / "loot.png", base_dir=sandbox)
        # Without confinement the same path is readable: confinement is what protects.
        assert read_media_source(junction / "loot.png").data == png_bytes

    def test_alternate_data_stream(self, tmp_path: pathlib.Path, png_bytes: bytes) -> None:
        host = tmp_path / "plain.png"
        host.write_bytes(png_bytes)
        with pytest.raises(MediaSourceError):
            read_media_source(f"{host}:hidden")
