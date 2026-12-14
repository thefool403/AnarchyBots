"""Decompression bombs and algorithmic-complexity attacks are stopped before pixels are decoded."""

from __future__ import annotations

import struct
import time

import pytest

from AnarchyBots.media import (
    MediaTooLargeError,
    fit_image,
    probe_image,
    read_media_source,
)

pytestmark = pytest.mark.security

PIL = pytest.importorskip("PIL")
from PIL import Image  # noqa: E402


@pytest.fixture
def pillow_must_not_decode(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fail the test if Pillow is ever asked to open an image."""

    def forbidden(*_a: object, **_k: object) -> None:
        raise AssertionError("Pillow was asked to decode an over-limit image")

    monkeypatch.setattr(Image, "open", forbidden)


class TestHeaderClaimsAreCheckedBeforeDecoding:
    """The file is tiny, the *claimed* canvas is enormous."""

    def test_png_65535_squared(self, imgs, pillow_must_not_decode) -> None:
        data = imgs.png(65535, 65535)
        assert len(data) < 200
        read_media_source(data)  # a tiny file passes the byte limit ...
        with pytest.raises(MediaTooLargeError) as info:  # ... but not the pixel limit
            fit_image(data)
        assert info.value.limit == 25_000_000

    def test_png_with_a_32_bit_dimension(self, imgs, pillow_must_not_decode) -> None:
        ihdr = struct.pack(">IIBBBBB", 0x7FFFFFFF, 0x7FFFFFFF, 8, 2, 0, 0, 0)
        with pytest.raises(MediaTooLargeError):
            fit_image(imgs.png(ihdr=ihdr))

    def test_jpeg_65535_squared(self, imgs, pillow_must_not_decode) -> None:
        with pytest.raises(MediaTooLargeError):
            fit_image(imgs.jpeg(65535, 65535))

    def test_gif_65535_squared(self, imgs, pillow_must_not_decode) -> None:
        with pytest.raises(MediaTooLargeError):
            fit_image(imgs.gif(65535, 65535))

    def test_webp_lossless_16384_squared(self, imgs, pillow_must_not_decode) -> None:
        with pytest.raises(MediaTooLargeError):
            fit_image(imgs.webp_lossless(16384, 16384))

    def test_webp_extended_canvas_16m_squared(self, imgs, pillow_must_not_decode) -> None:
        with pytest.raises(MediaTooLargeError):
            fit_image(imgs.webp_extended(1 << 24, 1 << 24))

    def test_the_limit_is_exact(self, imgs, pillow_must_not_decode) -> None:
        with pytest.raises(MediaTooLargeError):
            fit_image(imgs.png(5001, 5000))  # 25,005,000 px > 25,000,000
        # exactly at the limit is not refused by the pixel guard (it would reach Pillow, which is
        # forbidden here) - so assert via the probe numbers instead of calling fit_image:
        assert probe_image(imgs.png(5000, 5000)).pixels == 25_000_000

    def test_a_real_compressible_bomb(self, pillow_must_not_decode) -> None:
        """A genuinely valid image: 1.4 MP of one colour compresses to a few hundred bytes."""
        import io

        buffer = io.BytesIO()
        Image.new("RGB", (1200, 1200), (255, 255, 255)).save(buffer, "PNG", optimize=True)
        data = buffer.getvalue()
        assert len(data) < 10_000
        with pytest.raises(MediaTooLargeError):
            fit_image(data, max_pixels=1_000_000)

    def test_configurable_ceiling(self, imgs) -> None:
        with pytest.raises(MediaTooLargeError) as info:
            fit_image(imgs.png(100, 100), max_pixels=9999)
        assert info.value.limit == 9999


class TestFrameBombs:
    def test_ten_thousand_frame_gif(self, imgs, pillow_must_not_decode) -> None:
        data = imgs.gif(2, 2, frames=10_000)
        assert probe_image(data).frames == 10_000
        with pytest.raises(MediaTooLargeError) as info:
            fit_image(data)
        assert info.value.limit == 100

    def test_apng_frame_claim(self, imgs, pillow_must_not_decode) -> None:
        with pytest.raises(MediaTooLargeError):
            fit_image(imgs.apng(1_000_000))

    def test_animated_webp_frame_claim(self, imgs, pillow_must_not_decode) -> None:
        with pytest.raises(MediaTooLargeError):
            fit_image(imgs.webp_extended(4, 4, animated_frames=500))

    def test_frame_ceiling_is_configurable(self, imgs, pillow_must_not_decode) -> None:
        with pytest.raises(MediaTooLargeError):
            fit_image(imgs.gif(2, 2, frames=6), max_frames=5)


class TestPillowGlobalsAreLeftAlone:
    def test_max_image_pixels_is_not_mutated(self, imgs) -> None:
        before = Image.MAX_IMAGE_PIXELS
        fit_image(imgs.png(8, 8))
        with pytest.raises(MediaTooLargeError):
            fit_image(imgs.png(65535, 65535))
        assert before == Image.MAX_IMAGE_PIXELS

    def test_pillow_own_bomb_error_is_mapped(self, imgs, monkeypatch: pytest.MonkeyPatch) -> None:
        # With our own ceiling raised, Pillow's built-in guard is the second line of defence.
        monkeypatch.setattr(Image, "MAX_IMAGE_PIXELS", 100)
        with pytest.raises(MediaTooLargeError, match="decompression-bomb"):
            fit_image(imgs.png(64, 64))


class TestAlgorithmicComplexity:
    """Header walking is linear in the input size and the input size is bounded."""

    BUDGET_SECONDS = 2.0

    def test_png_with_tens_of_thousands_of_chunks(self, imgs) -> None:
        chunks = [imgs.png_chunk(b"tEXt", b"k\x00v")] * 40_000
        data = imgs.png(extra=chunks)
        start = time.perf_counter()
        assert probe_image(data).width == 1
        assert time.perf_counter() - start < self.BUDGET_SECONDS

    def test_gif_with_many_extension_blocks(self, imgs) -> None:
        base = imgs.gif()
        blocks = b"\x21\xfe\x01A\x00" * 100_000
        data = base[:-1] + blocks + b"\x3b"
        start = time.perf_counter()
        assert probe_image(data).frames == 1
        assert time.perf_counter() - start < self.BUDGET_SECONDS

    def test_jpeg_with_many_segments(self, imgs) -> None:
        segment = b"\xff\xe1" + struct.pack(">H", 4) + b"ab"
        base = imgs.jpeg(2, 2)
        cut = base.index(b"\xff\xc0")
        data = base[:cut] + segment * 50_000 + base[cut:]
        start = time.perf_counter()
        assert probe_image(data).width == 2
        assert time.perf_counter() - start < self.BUDGET_SECONDS

    def test_webp_with_many_chunks(self, imgs) -> None:
        vp8x = b"VP8X" + struct.pack("<I", 10) + bytes([0, 0, 0, 0]) + bytes(6)
        junk = (b"JUNK" + struct.pack("<I", 2) + b"ab") * 50_000
        image = b"VP8L" + struct.pack("<I", 9) + b"\x2f" + struct.pack("<I", 0) + bytes(4) + b"\x00"
        body = vp8x + junk + image
        data = b"RIFF" + struct.pack("<I", 4 + len(body)) + b"WEBP" + body
        start = time.perf_counter()
        assert probe_image(data).mime == "image/webp"
        assert time.perf_counter() - start < self.BUDGET_SECONDS

    def test_oversize_input_is_refused_before_any_walk(self, imgs) -> None:
        data = imgs.png(extra=[imgs.png_chunk(b"tEXt", b"x" * 1000)] * 1000)
        start = time.perf_counter()
        with pytest.raises(MediaTooLargeError):
            read_media_source(data, max_bytes=10_000)
        assert time.perf_counter() - start < 0.5
