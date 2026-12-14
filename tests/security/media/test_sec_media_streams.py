"""Hostile and endless streams: reads stay bounded and failures are clean."""

from __future__ import annotations

import io

import pytest

from AnarchyBots.constants import Limits
from AnarchyBots.media import (
    MediaSourceError,
    MediaTooLargeError,
    UnsupportedMediaTypeError,
    aread_media_source,
    read_media_source,
)

pytestmark = pytest.mark.security


class Endless:
    """A stream that never ends and records how much was demanded and served."""

    def __init__(self, fill: bytes = b"A") -> None:
        self.fill = fill
        self.served = 0
        self.calls = 0

    def read(self, size: int = -1) -> bytes:
        assert size is not None
        assert size > 0, "an unbounded read(-1) must never be issued"
        self.calls += 1
        self.served += size
        return (self.fill * (size // len(self.fill) + 1))[:size]


class TestBoundedReads:
    def test_endless_stream_is_cut_at_the_limit_plus_one(self) -> None:
        stream = Endless()
        with pytest.raises(MediaTooLargeError) as info:
            read_media_source(stream)  # type: ignore[arg-type]
        assert Limits.IMAGE_MAX_BYTES < stream.served <= Limits.IMAGE_MAX_BYTES + 1
        assert info.value.limit == Limits.IMAGE_MAX_BYTES
        assert info.value.size is None  # real size unknown: only "more than the limit"

    @pytest.mark.parametrize("limit", [1, 10, 1000, 65_536, 70_000])
    def test_any_limit(self, limit: int) -> None:
        stream = Endless()
        with pytest.raises(MediaTooLargeError):
            read_media_source(stream, max_bytes=limit)  # type: ignore[arg-type]
        assert stream.served == limit + 1

    def test_read_is_always_called_with_a_positive_bound(self) -> None:
        stream = Endless()
        with pytest.raises(MediaTooLargeError):
            read_media_source(stream, max_bytes=300_000)  # type: ignore[arg-type]
        assert stream.calls >= 5  # chunked, never one giant read

    def test_huge_in_memory_stream_is_not_slurped(self) -> None:
        stream = io.BytesIO(b"\x00" * (32 * 1024 * 1024))
        with pytest.raises(MediaTooLargeError):
            read_media_source(stream)
        assert stream.tell() == Limits.IMAGE_MAX_BYTES + 1

    def test_huge_file_is_not_slurped(self, tmp_path, imgs) -> None:
        path = tmp_path / "big.png"
        with path.open("wb") as handle:
            handle.write(imgs.png())
            handle.truncate(20 * 1024 * 1024)  # sparse where supported
        with pytest.raises(MediaTooLargeError):
            read_media_source(path)

    async def test_async_path_is_bounded_too(self) -> None:
        stream = Endless()
        with pytest.raises(MediaTooLargeError):
            await aread_media_source(stream)  # type: ignore[arg-type]
        assert stream.served == Limits.IMAGE_MAX_BYTES + 1

    def test_endless_non_image_is_still_a_size_error_not_a_hang(self) -> None:
        with pytest.raises(MediaTooLargeError):
            read_media_source(Endless(b"<script>"))  # type: ignore[arg-type]


class TestMisbehavingStreams:
    def test_stream_returning_more_than_requested_is_refused(self) -> None:
        class Greedy:
            def read(self, size: int = -1) -> bytes:
                return b"X" * (size * 1000)

        with pytest.raises(MediaSourceError, match="more data than requested"):
            read_media_source(Greedy())  # type: ignore[arg-type]

    def test_stream_ignoring_size_and_returning_everything(self) -> None:
        payload = b"Z" * 1_000_000

        class Ignores:
            def read(self, _size: int = -1) -> bytes:
                return payload

        with pytest.raises(MediaSourceError, match="more data than requested"):
            read_media_source(Ignores())  # type: ignore[arg-type]

    def test_text_stream(self) -> None:
        with pytest.raises(MediaSourceError, match="binary mode"):
            read_media_source(io.StringIO("x" * 10))  # type: ignore[arg-type]

    def test_exception_in_read_is_wrapped(self) -> None:
        class Explodes:
            def read(self, _size: int = -1) -> bytes:
                raise ValueError("I/O operation on closed file")

        with pytest.raises(MediaSourceError, match="Could not read"):
            read_media_source(Explodes())  # type: ignore[arg-type]

    def test_closed_file_is_a_clean_error(self) -> None:
        stream = io.BytesIO(b"abc")
        stream.close()
        with pytest.raises(MediaSourceError, match="Could not read"):
            read_media_source(stream)

    def test_stream_is_not_closed_by_the_sdk(self, imgs) -> None:
        stream = io.BytesIO(imgs.png())
        read_media_source(stream)
        assert not stream.closed

    def test_stream_of_a_wrong_type_does_not_crash(self) -> None:
        with pytest.raises(UnsupportedMediaTypeError):
            read_media_source(io.BytesIO(b"GIF89"))
