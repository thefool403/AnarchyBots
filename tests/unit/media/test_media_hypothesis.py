"""Property-based tests: nothing here may ever escape as a non-media exception."""

from __future__ import annotations

import contextlib
import io
from typing import TYPE_CHECKING

import pytest
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

from AnarchyBots.exceptions import MediaError
from AnarchyBots.media import (
    SUPPORTED_MIME_TYPES,
    MalformedMediaError,
    MediaCache,
    MediaTooLargeError,
    MediaUrlGuard,
    UnsupportedMediaTypeError,
    UntrustedMediaUrlError,
    probe_image,
    read_media_source,
    sniff_image_type,
)

if TYPE_CHECKING:
    from types import ModuleType

FAST = settings(max_examples=200, deadline=None, suppress_health_check=[HealthCheck.too_slow])
BUILDERS = ["png", "jpeg", "gif", "webp_lossless", "webp_lossy", "webp_extended"]


def valid_images(imgs: ModuleType) -> list[bytes]:
    return [getattr(imgs, name)(5, 4) for name in BUILDERS] + [
        imgs.apng(3),
        imgs.gif(3, 3, frames=4),
        imgs.webp_extended(6, 6, animated_frames=3),
    ]


class TestNeverCrash:
    @FAST
    @given(st.binary(max_size=2048))
    def test_sniff_on_random_bytes(self, data: bytes) -> None:
        result = sniff_image_type(data)
        assert result is None or result in SUPPORTED_MIME_TYPES

    @FAST
    @given(st.binary(max_size=2048))
    def test_probe_on_random_bytes(self, data: bytes) -> None:
        try:
            info = probe_image(data)
        except (UnsupportedMediaTypeError, MalformedMediaError):
            return
        assert info.width > 0
        assert info.height > 0
        assert info.frames >= 1
        assert info.mime in SUPPORTED_MIME_TYPES

    @FAST
    @given(st.data())
    def test_mutated_valid_images(self, imgs: ModuleType, draw: st.DataObject) -> None:
        base = draw.draw(st.sampled_from(valid_images(imgs)))
        buf = bytearray(base)
        for _ in range(draw.draw(st.integers(1, 6))):
            index = draw.draw(st.integers(0, len(buf) - 1))
            buf[index] = draw.draw(st.integers(0, 255))
        cut = draw.draw(st.integers(0, len(buf)))
        candidate = bytes(buf[:cut]) + draw.draw(st.binary(max_size=16))
        with contextlib.suppress(UnsupportedMediaTypeError, MalformedMediaError):
            probe_image(candidate)

    @FAST
    @given(st.binary(max_size=1024))
    def test_read_media_source_on_random_bytes(self, data: bytes) -> None:
        with contextlib.suppress(MediaError):
            read_media_source(data)


class TestRoundTrips:
    @FAST
    @given(st.integers(1, 65535), st.integers(1, 65535))
    def test_png_dimensions(self, imgs: ModuleType, width: int, height: int) -> None:
        info = probe_image(imgs.png(width, height, idat=b"\x00"))
        assert (info.width, info.height) == (width, height)

    @FAST
    @given(st.integers(1, 65535), st.integers(1, 65535))
    def test_jpeg_dimensions(self, imgs: ModuleType, width: int, height: int) -> None:
        info = probe_image(imgs.jpeg(width, height))
        assert (info.width, info.height) == (width, height)

    @FAST
    @given(st.integers(1, 65535), st.integers(1, 65535), st.integers(1, 8))
    def test_gif_dimensions_and_frames(
        self, imgs: ModuleType, width: int, height: int, frames: int
    ) -> None:
        info = probe_image(imgs.gif(width, height, frames=frames))
        assert (info.width, info.height, info.frames) == (width, height, frames)

    @FAST
    @given(st.integers(1, 16384), st.integers(1, 16384))
    def test_webp_lossless_dimensions(self, imgs: ModuleType, width: int, height: int) -> None:
        assert probe_image(imgs.webp_lossless(width, height)).pixels == width * height

    @FAST
    @given(st.integers(1, 16383), st.integers(1, 16383))  # VP8 stores 14-bit dimensions
    def test_webp_lossy_dimensions(self, imgs: ModuleType, width: int, height: int) -> None:
        assert probe_image(imgs.webp_lossy(width, height)).pixels == width * height

    @FAST
    @given(st.integers(1, 1 << 24), st.integers(1, 1 << 24))
    def test_webp_extended_dimensions(self, imgs: ModuleType, width: int, height: int) -> None:
        info = probe_image(imgs.webp_extended(width, height))
        assert (info.width, info.height) == (width, height)

    @FAST
    @given(st.integers(1, 12))
    def test_apng_frames(self, imgs: ModuleType, frames: int) -> None:
        assert probe_image(imgs.apng(frames)).frames == frames


class TestSizeBounds:
    @FAST
    @given(st.integers(0, 600), st.integers(1, 700))
    def test_accepted_iff_within_limit(self, imgs: ModuleType, padding: int, limit: int) -> None:
        data = imgs.png(1, 1, trailing=b"\x00" * padding)
        if len(data) <= limit:
            assert read_media_source(data, max_bytes=limit).size == len(data)
        else:
            with pytest.raises(MediaTooLargeError) as info:
                read_media_source(data, max_bytes=limit)
            assert info.value.limit == limit

    @FAST
    @given(st.integers(0, 600), st.integers(1, 700), st.integers(1, 97))
    def test_stream_reads_never_exceed_limit_plus_one(
        self, imgs: ModuleType, padding: int, limit: int, step: int
    ) -> None:
        data = imgs.png(1, 1, trailing=b"\x00" * padding)

        class Counting(io.RawIOBase):
            def __init__(self) -> None:
                self.served = 0
                self._buf = io.BytesIO(data)

            def readable(self) -> bool:
                return True

            def read(self, size: int = -1) -> bytes:
                chunk = self._buf.read(min(size, step))
                self.served += len(chunk)
                return chunk

        stream = Counting()
        try:
            read_media_source(stream, max_bytes=limit)  # type: ignore[arg-type]
        except MediaTooLargeError:
            assert len(data) > limit
        assert stream.served <= limit + 1


class TestSourceEquivalence:
    @FAST
    @given(st.data())
    def test_every_source_kind_gives_the_same_payload(
        self, imgs: ModuleType, draw: st.DataObject
    ) -> None:
        data = draw.draw(st.sampled_from(valid_images(imgs)))
        reference = read_media_source(data)
        for source in (bytearray(data), memoryview(data), io.BytesIO(data)):
            assert read_media_source(source) == reference


class TestUrlGuardProperties:
    @FAST
    @given(st.text(max_size=200))
    def test_arbitrary_text_is_never_trusted_and_never_crashes(self, text: str) -> None:
        guard = MediaUrlGuard()
        with pytest.raises(UntrustedMediaUrlError):
            guard.check(text)

    @FAST
    @given(st.text(max_size=100))
    def test_register_either_succeeds_or_raises_untrusted(self, text: str) -> None:
        guard = MediaUrlGuard()
        try:
            guard.register(text)
        except UntrustedMediaUrlError:
            assert not guard.is_trusted(text)
        else:
            assert guard.is_trusted(text)

    @FAST
    @given(st.from_regex(r"https://[a-z]{1,10}\.example/[a-zA-Z0-9_./-]{0,40}", fullmatch=True))
    def test_registered_urls_roundtrip(self, url: str) -> None:
        guard = MediaUrlGuard()
        guard.register(url)
        assert guard.check(url) == url


class TestCacheProperties:
    @FAST
    @given(st.lists(st.tuples(st.integers(0, 40), st.integers(0, 3)), max_size=120))
    def test_lru_bound_and_consistency(self, ops: list[tuple[int, int]]) -> None:
        import hashlib

        cache = MediaCache(max_entries=8, ttl=None)
        model: dict[str, str] = {}
        for key_id, op in ops:
            key = hashlib.sha256(str(key_id).encode()).hexdigest()
            if op == 0:
                cache.put(key, f"https://m.example/{key_id}")
                model[key] = f"https://m.example/{key_id}"
            elif op == 1:
                got = cache.get(key)
                assert got is None or got == model[key]
            elif op == 2:
                cache.invalidate(key)
                model.pop(key, None)
            assert len(cache) <= 8
