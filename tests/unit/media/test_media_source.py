"""``read_media_source`` / ``aread_media_source``: normalisation, bounds and payload facts."""

from __future__ import annotations

import array
import hashlib
import io
import pathlib

import pytest

from AnarchyBots.constants import Limits
from AnarchyBots.exceptions import MediaError, ValidationError
from AnarchyBots.media import (
    MIME_GIF,
    MIME_JPEG,
    MIME_PNG,
    MalformedMediaError,
    MediaPayload,
    MediaSourceError,
    MediaTooLargeError,
    UnsupportedMediaTypeError,
    aread_media_source,
    read_media_source,
)


@pytest.fixture
def png_bytes(imgs) -> bytes:
    return imgs.png(4, 3)


class TestBytesLike:
    def test_bytes(self, png_bytes: bytes) -> None:
        payload = read_media_source(png_bytes)
        assert payload.data == png_bytes
        assert payload.mime == MIME_PNG
        assert (payload.width, payload.height, payload.frames) == (4, 3, 1)
        assert payload.sha256 == hashlib.sha256(png_bytes).hexdigest()
        assert payload.size == len(png_bytes)
        assert payload.declared_mismatch is False

    def test_bytearray_is_copied_to_immutable_bytes(self, png_bytes: bytes) -> None:
        source = bytearray(png_bytes)
        payload = read_media_source(source)
        source[0] = 0
        assert isinstance(payload.data, bytes)
        assert payload.data == png_bytes

    def test_memoryview(self, png_bytes: bytes) -> None:
        assert read_media_source(memoryview(png_bytes)).data == png_bytes

    def test_non_contiguous_memoryview(self, png_bytes: bytes) -> None:
        interleaved = bytearray(len(png_bytes) * 2)
        interleaved[::2] = png_bytes
        view = memoryview(interleaved)[::2]
        assert read_media_source(view).data == png_bytes

    def test_memoryview_of_wider_items_uses_byte_size(self, png_bytes: bytes) -> None:
        padded = png_bytes + b"\x00" * (-len(png_bytes) % 8)
        arr = array.array("I")
        arr.frombytes(padded)
        view = memoryview(arr)
        assert view.nbytes == len(padded)  # len(view) would be the item count, not the bytes
        assert read_media_source(view).mime == MIME_PNG
        with pytest.raises(MediaTooLargeError):
            read_media_source(view, max_bytes=len(padded) - 1)

    def test_exact_limit_is_accepted_and_one_over_is_not(self, png_bytes: bytes) -> None:
        assert read_media_source(png_bytes, max_bytes=len(png_bytes)).size == len(png_bytes)
        with pytest.raises(MediaTooLargeError) as info:
            read_media_source(png_bytes, max_bytes=len(png_bytes) - 1)
        assert info.value.size == len(png_bytes)
        assert info.value.limit == len(png_bytes) - 1

    def test_default_limit_is_upstream_512_kib(self, imgs) -> None:
        pad = imgs.png(1, 1, trailing=b"\x00" * Limits.IMAGE_MAX_BYTES)
        with pytest.raises(MediaTooLargeError) as info:
            read_media_source(pad)
        assert info.value.limit == 512 * 1024

    def test_oversize_memoryview_not_copied_before_check(self) -> None:
        view = memoryview(bytes(2048))
        with pytest.raises(MediaTooLargeError):
            read_media_source(view, max_bytes=1024)

    @pytest.mark.parametrize("bad", [0, -1, True, 1.5, "10", None])
    def test_max_bytes_validated(self, png_bytes: bytes, bad: object) -> None:
        with pytest.raises(ValidationError) as info:
            read_media_source(png_bytes, max_bytes=bad)  # type: ignore[arg-type]
        assert info.value.field == "max_bytes"

    def test_not_an_image(self) -> None:
        with pytest.raises(UnsupportedMediaTypeError):
            read_media_source(b"hello")

    def test_malformed_image(self, imgs) -> None:
        with pytest.raises(MalformedMediaError):
            read_media_source(imgs.png(iend=False))

    @pytest.mark.parametrize("junk", [123, 4.5, None, object(), ["a"], {"a": 1}])
    def test_unsupported_source_types(self, junk: object) -> None:
        with pytest.raises(MediaSourceError, match="Unsupported media source type"):
            read_media_source(junk)  # type: ignore[arg-type]

    def test_payload_repr_never_contains_the_bytes(self, png_bytes: bytes) -> None:
        text = repr(read_media_source(png_bytes))
        assert "data=" not in text
        assert len(text) < 300

    def test_payload_is_immutable(self, png_bytes: bytes) -> None:
        payload = read_media_source(png_bytes)
        with pytest.raises(AttributeError):
            payload.mime = "image/gif"  # type: ignore[misc]


class TestDeclaredType:
    def test_declared_mime_never_overrides(self, imgs) -> None:
        payload = read_media_source(imgs.jpeg(), declared_mime="image/png")
        assert payload.mime == MIME_JPEG
        assert payload.declared_mismatch is True

    def test_declared_matching_mime_is_not_a_mismatch(self, imgs) -> None:
        payload = read_media_source(imgs.gif(), declared_mime="IMAGE/GIF; foo=bar")
        assert payload.mime == MIME_GIF
        assert payload.declared_mismatch is False

    def test_declared_non_image_mime_cannot_make_bytes_acceptable(self) -> None:
        with pytest.raises(UnsupportedMediaTypeError):
            read_media_source(b"<html></html>", declared_mime="image/png")

    def test_extension_mismatch_is_flagged_not_trusted(self, tmp_path: pathlib.Path, imgs) -> None:
        path = tmp_path / "photo.png"
        path.write_bytes(imgs.jpeg())
        payload = read_media_source(path)
        assert payload.mime == MIME_JPEG
        assert payload.declared_mismatch is True

    def test_matching_extension(self, tmp_path: pathlib.Path, png_bytes: bytes) -> None:
        path = tmp_path / "ok.PNG"
        path.write_bytes(png_bytes)
        assert read_media_source(path).declared_mismatch is False

    def test_unknown_extension_is_no_mismatch(
        self, tmp_path: pathlib.Path, png_bytes: bytes
    ) -> None:
        path = tmp_path / "data.bin"
        path.write_bytes(png_bytes)
        assert read_media_source(path).declared_mismatch is False


class TestFiles:
    def test_path_object(self, tmp_path: pathlib.Path, png_bytes: bytes) -> None:
        path = tmp_path / "a.png"
        path.write_bytes(png_bytes)
        assert read_media_source(path).data == png_bytes

    def test_str_path(self, tmp_path: pathlib.Path, png_bytes: bytes) -> None:
        path = tmp_path / "a.png"
        path.write_bytes(png_bytes)
        assert read_media_source(str(path)).data == png_bytes

    def test_relative_path_uses_cwd(
        self, tmp_path: pathlib.Path, png_bytes: bytes, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        (tmp_path / "rel.png").write_bytes(png_bytes)
        monkeypatch.chdir(tmp_path)
        assert read_media_source("rel.png").data == png_bytes

    def test_missing_file_names_only_the_basename(self, tmp_path: pathlib.Path) -> None:
        with pytest.raises(MediaSourceError) as info:
            read_media_source(tmp_path / "nope.png")
        assert "nope.png" in str(info.value)
        assert str(tmp_path) not in str(info.value)

    def test_directory_refused(self, tmp_path: pathlib.Path) -> None:
        with pytest.raises(MediaSourceError, match="not a regular file"):
            read_media_source(tmp_path)

    def test_oversize_file_rejected_from_stat_before_reading(
        self, tmp_path: pathlib.Path, imgs
    ) -> None:
        path = tmp_path / "big.png"
        path.write_bytes(imgs.png(trailing=b"\x00" * 5000))
        with pytest.raises(MediaTooLargeError) as info:
            read_media_source(path, max_bytes=1000)
        assert info.value.size == path.stat().st_size

    def test_base_dir_allows_inside(self, tmp_path: pathlib.Path, png_bytes: bytes) -> None:
        sub = tmp_path / "uploads"
        sub.mkdir()
        (sub / "a.png").write_bytes(png_bytes)
        assert read_media_source(sub / "a.png", base_dir=tmp_path).mime == MIME_PNG

    def test_base_dir_missing(self, tmp_path: pathlib.Path, png_bytes: bytes) -> None:
        (tmp_path / "a.png").write_bytes(png_bytes)
        with pytest.raises(MediaSourceError, match="base_dir"):
            read_media_source(tmp_path / "a.png", base_dir=tmp_path / "missing")

    def test_bytes_source_ignores_base_dir(self, png_bytes: bytes, tmp_path: pathlib.Path) -> None:
        assert read_media_source(png_bytes, base_dir=tmp_path).mime == MIME_PNG

    def test_bytes_path_like(self, tmp_path: pathlib.Path, png_bytes: bytes) -> None:
        class BytesPath:
            def __init__(self, raw: bytes) -> None:
                self.raw = raw

            def __fspath__(self) -> bytes:
                return self.raw

        path = tmp_path / "b.png"
        path.write_bytes(png_bytes)
        import os

        assert read_media_source(BytesPath(os.fsencode(path))).data == png_bytes  # type: ignore[arg-type]

    def test_pathlike_returning_garbage(self) -> None:
        class Weird:
            def __fspath__(self) -> int:  # type: ignore[override]
                return 5

        with pytest.raises((MediaSourceError, TypeError)):
            read_media_source(Weird())  # type: ignore[arg-type]

    @pytest.mark.parametrize(
        "error", [RuntimeError("Symlink loop"), OSError("denied"), ValueError("bad")]
    )
    def test_unresolvable_paths_are_a_media_error(
        self, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, error: Exception
    ) -> None:
        def broken(self: pathlib.Path, *a: object, **k: object) -> pathlib.Path:
            raise error

        monkeypatch.setattr(pathlib.Path, "resolve", broken)
        with pytest.raises(MediaSourceError, match="could not be resolved"):
            read_media_source(tmp_path / "x.png")

    def test_bytes_like_guard_rejects_other_objects(self) -> None:
        from AnarchyBots.media.source import _read_bytes_like

        with pytest.raises(MediaSourceError, match="Not a bytes-like object"):
            _read_bytes_like(12345, 10)

    def test_open_failure_is_a_media_error(
        self, tmp_path: pathlib.Path, png_bytes: bytes, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        path = tmp_path / "a.png"
        path.write_bytes(png_bytes)

        def boom(*_a: object, **_k: object) -> int:
            raise PermissionError("denied")

        monkeypatch.setattr("os.open", boom)
        with pytest.raises(MediaSourceError, match="cannot be opened"):
            read_media_source(path)

    def test_stat_failure_is_a_media_error(
        self, tmp_path: pathlib.Path, png_bytes: bytes, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        path = tmp_path / "a.png"
        path.write_bytes(png_bytes)
        original = pathlib.Path.stat

        def flaky(self: pathlib.Path, *a: object, **k: object):  # type: ignore[no-untyped-def]
            if self.name == "a.png":
                raise OSError("stat failed")
            return original(self, *a, **k)

        monkeypatch.setattr(pathlib.Path, "stat", flaky)
        with pytest.raises(MediaSourceError, match="cannot be inspected"):
            read_media_source(path)


class TestStreams:
    def test_bytes_io(self, png_bytes: bytes) -> None:
        assert read_media_source(io.BytesIO(png_bytes)).data == png_bytes

    def test_reads_from_current_position_and_leaves_stream_open(self, png_bytes: bytes) -> None:
        stream = io.BytesIO(b"JUNK" + png_bytes)
        stream.seek(4)
        assert read_media_source(stream).data == png_bytes
        assert not stream.closed

    def test_real_file_object(self, tmp_path: pathlib.Path, png_bytes: bytes) -> None:
        path = tmp_path / "s.png"
        path.write_bytes(png_bytes)
        with path.open("rb") as handle:
            payload = read_media_source(handle)
        assert payload.data == png_bytes
        assert payload.declared_mismatch is False

    def test_stream_name_extension_mismatch_flagged(self, tmp_path: pathlib.Path, imgs) -> None:
        path = tmp_path / "wrong.gif"
        path.write_bytes(imgs.png())
        with path.open("rb") as handle:
            assert read_media_source(handle).declared_mismatch is True

    def test_text_mode_stream_rejected(self) -> None:
        with pytest.raises(MediaSourceError, match="binary mode"):
            read_media_source(io.StringIO("not binary"))  # type: ignore[arg-type]

    def test_stream_exactly_at_limit(self, png_bytes: bytes) -> None:
        payload = read_media_source(io.BytesIO(png_bytes), max_bytes=len(png_bytes))
        assert payload.size == len(png_bytes)

    def test_stream_one_over_limit(self, png_bytes: bytes) -> None:
        with pytest.raises(MediaTooLargeError):
            read_media_source(io.BytesIO(png_bytes), max_bytes=len(png_bytes) - 1)

    def test_short_reads_are_assembled(self, png_bytes: bytes) -> None:
        class Trickle(io.RawIOBase):
            def __init__(self, data: bytes) -> None:
                self._buf = io.BytesIO(data)

            def readable(self) -> bool:
                return True

            def read(self, size: int = -1) -> bytes:
                return self._buf.read(min(size, 7))

        assert read_media_source(Trickle(png_bytes)).data == png_bytes  # type: ignore[arg-type]

    def test_stream_read_error(self) -> None:
        class Broken:
            def read(self, _n: int) -> bytes:
                raise OSError("device gone")

        with pytest.raises(MediaSourceError, match="Could not read"):
            read_media_source(Broken())  # type: ignore[arg-type]

    def test_stream_returning_none(self) -> None:
        class NonBlocking:
            def read(self, _n: int) -> None:
                return None

        with pytest.raises(MediaSourceError, match="Non-blocking"):
            read_media_source(NonBlocking())  # type: ignore[arg-type]

    def test_stream_returning_weird_type(self) -> None:
        class Weird:
            def read(self, _n: int) -> int:
                return 5

        with pytest.raises(MediaSourceError, match="must return bytes"):
            read_media_source(Weird())  # type: ignore[arg-type]

    def test_stream_returning_memoryview(self, png_bytes: bytes) -> None:
        class Viewy:
            def __init__(self) -> None:
                self._buf = io.BytesIO(png_bytes)

            def read(self, n: int) -> memoryview:
                return memoryview(self._buf.read(n))

        assert read_media_source(Viewy()).data == png_bytes  # type: ignore[arg-type]

    def test_async_file_object_rejected(self) -> None:
        class AsyncFile:
            async def read(self, _n: int) -> bytes:
                return b""

        with pytest.raises(MediaSourceError, match="Async file objects"):
            read_media_source(AsyncFile())  # type: ignore[arg-type]


class TestAsync:
    async def test_bytes_inline(self, png_bytes: bytes) -> None:
        assert (await aread_media_source(png_bytes)).data == png_bytes

    async def test_path_in_thread(self, tmp_path: pathlib.Path, png_bytes: bytes) -> None:
        path = tmp_path / "a.png"
        path.write_bytes(png_bytes)
        payload = await aread_media_source(path)
        assert isinstance(payload, MediaPayload)
        assert payload.data == png_bytes

    async def test_stream(self, png_bytes: bytes) -> None:
        assert (await aread_media_source(io.BytesIO(png_bytes))).mime == MIME_PNG

    async def test_errors_propagate(self) -> None:
        with pytest.raises(MediaError):
            await aread_media_source(b"nope")

    async def test_max_bytes_validated(self, png_bytes: bytes) -> None:
        with pytest.raises(ValidationError):
            await aread_media_source(png_bytes, max_bytes=0)
