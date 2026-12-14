"""``fit_image`` with real Pillow images (skipped when Pillow is not installed)."""

from __future__ import annotations

import hashlib
import io
import random
import sys
from typing import Any

import pytest

PIL = pytest.importorskip("PIL")
from PIL import Image  # noqa: E402

from AnarchyBots.exceptions import MissingDependencyError, ValidationError  # noqa: E402
from AnarchyBots.media import (  # noqa: E402
    MalformedMediaError,
    MediaProcessingError,
    MediaTooLargeError,
    UnsupportedMediaTypeError,
    afit_image,
    fit_image,
    probe_image,
)
from AnarchyBots.media.process import FittedImage, _supports_animated_webp  # noqa: E402

LIMIT = 512 * 1024
WEBP_ANIM = _supports_animated_webp()


def encode(image: Image.Image, fmt: str, **kwargs: Any) -> bytes:
    buffer = io.BytesIO()
    image.save(buffer, fmt, **kwargs)
    return buffer.getvalue()


def noise(width: int, height: int, mode: str = "RGB", seed: int = 7) -> Image.Image:
    channels = len(Image.new(mode, (1, 1)).getbands())
    raw = random.Random(seed).randbytes(width * height * channels)
    return Image.frombytes(mode, (width, height), raw)


def gradient(width: int, height: int) -> Image.Image:
    image = Image.new("RGB", (width, height))
    image.putdata(
        [
            (x * 255 // max(width - 1, 1), y * 255 // max(height - 1, 1), 128)
            for y in range(height)
            for x in range(width)
        ]
    )
    return image


def decode(data: bytes) -> Image.Image:
    image = Image.open(io.BytesIO(data))
    image.load()
    return image


class TestStatic:
    def test_small_png_stays_png(self) -> None:
        source = encode(gradient(64, 48), "PNG")
        out = fit_image(source)
        assert isinstance(out, FittedImage)
        assert out.mime == "image/png"
        assert (out.width, out.height, out.frames, out.scale) == (64, 48, 1, 1.0)
        assert decode(out.data).size == (64, 48)
        assert len(out.data) <= LIMIT

    def test_handbuilt_png_decodes(self, imgs) -> None:
        out = fit_image(imgs.png(8, 6))
        assert (out.width, out.height) == (8, 6)

    def test_oversized_png_falls_back_to_webp(self) -> None:
        source = encode(noise(700, 700), "PNG")
        assert len(source) > LIMIT
        out = fit_image(source)
        assert out.mime == "image/webp"
        assert len(out.data) <= LIMIT
        assert probe_image(out.data).mime == "image/webp"

    def test_explicit_png_target_never_falls_back_to_webp(self) -> None:
        source = encode(noise(700, 700), "PNG")
        out = fit_image(source, target_format="png")
        assert out.mime == "image/png"
        assert len(out.data) <= LIMIT
        assert out.scale < 1.0  # had to shrink instead

    def test_jpeg_stays_jpeg_and_shrinks_to_fit(self) -> None:
        source = encode(noise(1200, 1200), "JPEG", quality=95)
        assert len(source) > LIMIT
        out = fit_image(source)
        assert out.mime == "image/jpeg"
        assert len(out.data) <= LIMIT

    def test_webp_stays_webp(self) -> None:
        out = fit_image(encode(gradient(40, 30), "WEBP", quality=80))
        assert out.mime == "image/webp"

    def test_static_gif_becomes_png(self) -> None:
        out = fit_image(encode(gradient(30, 20).convert("P"), "GIF"))
        assert out.mime == "image/png"
        assert out.frames == 1

    def test_longest_side_is_capped(self) -> None:
        source = encode(gradient(3000, 1500), "PNG")
        out = fit_image(source, max_dimension=1000)
        assert max(out.width, out.height) <= 1000
        assert (out.width, out.height) == (1000, 500)
        assert out.scale == pytest.approx(1000 / 3000, rel=0.01)

    def test_default_dimension_cap(self) -> None:
        out = fit_image(encode(gradient(2600, 100), "PNG"), max_bytes=10 * LIMIT)
        assert out.width == 2048

    def test_metadata_is_stripped(self) -> None:
        exif = Image.Exif()
        exif[0x010F] = "SecretCamera"
        exif[0x013B] = "private-author"
        source = encode(gradient(32, 32), "JPEG", exif=exif.tobytes(), icc_profile=b"\x00" * 64)
        assert b"SecretCamera" in source
        out = fit_image(source)
        assert b"SecretCamera" not in out.data
        assert b"private-author" not in out.data
        result = decode(out.data)
        assert dict(result.getexif()) == {}
        assert "icc_profile" not in result.info

    def test_png_text_chunks_are_stripped(self) -> None:
        from PIL.PngImagePlugin import PngInfo

        info = PngInfo()
        info.add_text("Comment", "tracking-token-123")
        source = encode(gradient(16, 16), "PNG", pnginfo=info)
        assert b"tracking-token-123" in source
        assert b"tracking-token-123" not in fit_image(source).data

    def test_exif_orientation_is_applied_before_stripping(self) -> None:
        exif = Image.Exif()
        exif[0x0112] = 6  # rotate 90 degrees: a 40x20 image displays as 20x40
        source = encode(gradient(40, 20), "JPEG", exif=exif.tobytes())
        out = fit_image(source)
        assert (out.width, out.height) == (20, 40)
        assert dict(decode(out.data).getexif()) == {}

    def test_alpha_is_composited_on_white_for_jpeg(self) -> None:
        rgba = Image.new("RGBA", (16, 16), (255, 0, 0, 0))  # fully transparent red
        out = fit_image(encode(rgba, "PNG"), target_format="jpeg")
        pixel = decode(out.data).convert("RGB").getpixel((8, 8))
        assert all(channel >= 250 for channel in pixel)

    def test_alpha_is_kept_for_webp_and_png(self) -> None:
        rgba = Image.new("RGBA", (16, 16), (0, 255, 0, 0))
        for target in ("png", "webp"):
            result = decode(fit_image(encode(rgba, "PNG"), target_format=target).data)
            assert result.mode == "RGBA"
            assert result.getpixel((8, 8))[3] == 0

    @pytest.mark.parametrize(
        ("target", "mime"),
        [
            ("png", "image/png"),
            ("PNG", "image/png"),
            ("image/png", "image/png"),
            ("jpeg", "image/jpeg"),
            ("jpg", "image/jpeg"),
            ("image/jpeg", "image/jpeg"),
            ("webp", "image/webp"),
            (" WebP ", "image/webp"),
            ("image/webp", "image/webp"),
        ],
    )
    def test_target_formats(self, target: str, mime: str) -> None:
        assert fit_image(encode(gradient(24, 24), "PNG"), target_format=target).mime == mime

    @pytest.mark.parametrize("target", ["gif", "bmp", "image/gif", "", "tiff"])
    def test_unsupported_targets(self, target: str) -> None:
        with pytest.raises(ValidationError) as info:
            fit_image(encode(gradient(8, 8), "PNG"), target_format=target)
        assert info.value.field == "target_format"

    @pytest.mark.parametrize("mode", ["1", "L", "LA", "P", "RGB", "RGBA"])
    def test_color_modes(self, mode: str) -> None:
        image = Image.new(mode, (20, 20))
        out = fit_image(encode(image, "PNG"))
        assert (out.width, out.height) == (20, 20)

    def test_palette_png_with_transparency(self) -> None:
        image = Image.new("P", (10, 10), 0)
        image.putpalette([255, 0, 0] + [0] * 765)
        out = fit_image(encode(image, "PNG", transparency=0))
        assert decode(out.data).mode == "RGBA"

    def test_cmyk_jpeg(self) -> None:
        cmyk = Image.new("CMYK", (20, 20), (0, 255, 255, 0))
        out = fit_image(encode(cmyk, "JPEG"))
        assert out.mime == "image/jpeg"
        assert decode(out.data).mode == "RGB"

    def test_bytearray_and_memoryview_inputs(self) -> None:
        source = encode(gradient(10, 10), "PNG")
        assert fit_image(bytearray(source)).width == 10
        assert fit_image(memoryview(source)).width == 10

    def test_to_payload(self) -> None:
        out = fit_image(encode(gradient(12, 9), "PNG"))
        payload = out.to_payload()
        assert payload.data == out.data
        assert payload.mime == out.mime
        assert payload.sha256 == hashlib.sha256(out.data).hexdigest()
        assert (payload.width, payload.height, payload.frames) == (12, 9, 1)

    def test_repr_hides_bytes(self) -> None:
        assert "data=" not in repr(fit_image(encode(gradient(8, 8), "PNG")))


@pytest.mark.skipif(not WEBP_ANIM, reason="Pillow built without animated WebP")
class TestAnimated:
    @staticmethod
    def make_gif(frames: int = 3, size: int = 32) -> bytes:
        images = [
            Image.new("RGB", (size, size), (index * 70 % 256, 255 - index * 40 % 256, 60 + index))
            for index in range(frames)
        ]
        return encode(
            images[0], "GIF", save_all=True, append_images=images[1:], duration=80, loop=0
        )

    def test_animated_gif_becomes_animated_webp(self) -> None:
        out = fit_image(self.make_gif(3))
        assert out.mime == "image/webp"
        assert out.frames == 3
        info = probe_image(out.data)
        assert (info.mime, info.frames) == ("image/webp", 3)
        decoded = Image.open(io.BytesIO(out.data))
        assert getattr(decoded, "n_frames", 1) == 3

    def test_animated_with_non_webp_target_is_rejected(self) -> None:
        with pytest.raises(ValidationError) as info:
            fit_image(self.make_gif(3), target_format="png")
        assert info.value.field == "target_format"

    def test_animated_webp_target_is_fine(self) -> None:
        assert fit_image(self.make_gif(2), target_format="webp").frames == 2

    def test_frame_limit(self) -> None:
        with pytest.raises(MediaTooLargeError) as info:
            fit_image(self.make_gif(5), max_frames=3)
        assert info.value.limit == 3

    def test_total_pixel_budget_scales_frames_down(self) -> None:
        out = fit_image(self.make_gif(10, size=100), max_total_pixels=20_000)
        assert out.width * out.height * out.frames <= 20_000 * 1.1
        assert out.width < 100

    def test_dimension_cap_applies_to_animations(self) -> None:
        out = fit_image(self.make_gif(2, size=200), max_dimension=64)
        assert max(out.width, out.height) <= 64

    def test_cannot_fit_raises(self) -> None:
        with pytest.raises(MediaTooLargeError):
            fit_image(self.make_gif(3), max_bytes=20)

    def test_attempt_budget(self) -> None:
        with pytest.raises(MediaTooLargeError):
            fit_image(self.make_gif(3), max_bytes=20, max_attempts=2)

    def test_every_scale_and_quality_tried_then_gives_up(self) -> None:
        with pytest.raises(MediaTooLargeError, match="Could not fit"):
            fit_image(self.make_gif(3), max_bytes=20, max_attempts=1000)

    def test_decode_failure_midway(self, monkeypatch: pytest.MonkeyPatch) -> None:
        def broken(self: Any, frame: int) -> None:
            if frame >= 1:
                raise EOFError("no more frames")

        monkeypatch.setattr("PIL.GifImagePlugin.GifImageFile.seek", broken)
        with pytest.raises(MalformedMediaError, match="animation frames"):
            fit_image(self.make_gif(3))

    def test_missing_animated_webp_support(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr("AnarchyBots.media.process._supports_animated_webp", lambda: False)
        with pytest.raises(MediaProcessingError, match="animated WebP"):
            fit_image(self.make_gif(3))

    def test_animated_encode_failure(self, monkeypatch: pytest.MonkeyPatch) -> None:
        def boom(self: Any, *a: object, **k: object) -> None:
            raise OSError("encoder exploded")

        source = self.make_gif(2)  # build the fixture before breaking the encoder
        monkeypatch.setattr(Image.Image, "save", boom)
        with pytest.raises(MediaProcessingError, match="animation as WebP"):
            fit_image(source)

    async def test_async_twin(self) -> None:
        assert (await afit_image(self.make_gif(2))).frames == 2


class TestLimitsAndFailures:
    def test_impossible_byte_budget(self) -> None:
        with pytest.raises(MediaTooLargeError) as info:
            fit_image(encode(noise(300, 300), "PNG"), max_bytes=100)
        assert info.value.limit == 100

    def test_attempt_budget(self) -> None:
        with pytest.raises(MediaTooLargeError):
            fit_image(encode(noise(300, 300), "PNG"), max_bytes=100, max_attempts=1)

    def test_every_scale_tried_then_gives_up(self) -> None:
        # PNG-only plan: 7 scales = 7 attempts, well under the 24-attempt cap -> natural exhaustion.
        with pytest.raises(MediaTooLargeError, match="Could not fit"):
            fit_image(encode(noise(120, 120), "PNG"), max_bytes=100, target_format="png")

    def test_pixel_limit_is_checked_before_decoding(self, monkeypatch: pytest.MonkeyPatch) -> None:
        def forbidden(*a: object, **k: object) -> None:
            raise AssertionError("Pillow must not be asked to open an over-limit image")

        monkeypatch.setattr(Image, "open", forbidden)
        with pytest.raises(MediaTooLargeError) as info:
            fit_image(encode(gradient(100, 100), "PNG"), max_pixels=5000)
        assert info.value.limit == 5000

    def test_not_an_image(self) -> None:
        with pytest.raises(UnsupportedMediaTypeError):
            fit_image(b"<html></html>")

    def test_corrupt_pixel_data(self, imgs) -> None:
        with pytest.raises(MalformedMediaError):
            fit_image(imgs.png(4, 4, idat=b"definitely not zlib data"))

    def test_pillow_open_failure(self, monkeypatch: pytest.MonkeyPatch) -> None:
        def broken(*a: object, **k: object) -> None:
            raise OSError("cannot identify image file")

        monkeypatch.setattr(Image, "open", broken)
        with pytest.raises(MalformedMediaError, match="could not open"):
            fit_image(encode(gradient(8, 8), "PNG"))

    def test_pillow_decompression_bomb_error_is_mapped(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        def bomb(*a: object, **k: object) -> None:
            raise Image.DecompressionBombError("too big")

        monkeypatch.setattr(Image, "open", bomb)
        with pytest.raises(MediaTooLargeError, match="decompression-bomb"):
            fit_image(encode(gradient(8, 8), "PNG"))

    def test_decode_error_during_load(self, monkeypatch: pytest.MonkeyPatch) -> None:
        def broken(self: Any) -> None:
            raise OSError("truncated stream")

        monkeypatch.setattr("PIL.PngImagePlugin.PngImageFile.load", broken)
        with pytest.raises(MalformedMediaError, match="could not decode"):
            fit_image(encode(gradient(8, 8), "PNG"))

    def test_unsupported_mode_conversion(self, monkeypatch: pytest.MonkeyPatch) -> None:
        def broken(self: Any, *a: object, **k: object) -> None:
            raise ValueError("conversion not supported")

        monkeypatch.setattr(Image.Image, "convert", broken)
        with pytest.raises(MediaProcessingError, match="Unsupported image mode"):
            fit_image(encode(gradient(8, 8), "PNG"))

    def test_static_encode_failure(self, monkeypatch: pytest.MonkeyPatch) -> None:
        def boom(self: Any, *a: object, **k: object) -> None:
            raise OSError("no encoder")

        monkeypatch.setattr(Image.Image, "save", boom)
        with pytest.raises(MediaProcessingError, match="encode image as PNG"):
            fit_image(_png_without_pillow_save())

    def test_format_mismatch_between_header_and_decoder(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        class Fake:
            format = "JPEG"
            width = height = 4

            def __enter__(self) -> Fake:
                return self

            def __exit__(self, *a: object) -> None:
                return None

        monkeypatch.setattr(Image, "open", lambda *a, **k: Fake())
        with pytest.raises(MalformedMediaError, match="does not match its signature"):
            fit_image(_png_without_pillow_save())

    def test_decoded_dimensions_are_rechecked(self, monkeypatch: pytest.MonkeyPatch) -> None:
        class Fake:
            format = "PNG"
            width = height = 100_000

            def __enter__(self) -> Fake:
                return self

            def __exit__(self, *a: object) -> None:
                return None

        monkeypatch.setattr(Image, "open", lambda *a, **k: Fake())
        with pytest.raises(MediaTooLargeError, match="Decoded dimensions"):
            fit_image(_png_without_pillow_save())

    def test_decoded_frame_count_is_rechecked(self, monkeypatch: pytest.MonkeyPatch) -> None:
        class Fake:
            format = "PNG"
            width = height = 4
            n_frames = 500

            def __enter__(self) -> Fake:
                return self

            def __exit__(self, *a: object) -> None:
                return None

        monkeypatch.setattr(Image, "open", lambda *a, **k: Fake())
        with pytest.raises(MediaTooLargeError, match="500 frames"):
            fit_image(_png_without_pillow_save())

    @pytest.mark.parametrize(
        "name",
        [
            "max_bytes",
            "max_dimension",
            "max_pixels",
            "max_frames",
            "max_total_pixels",
            "max_attempts",
        ],
    )
    @pytest.mark.parametrize("bad", [0, -3, True, 1.5, None])
    def test_argument_validation(self, name: str, bad: object) -> None:
        with pytest.raises(ValidationError) as info:
            fit_image(_png_without_pillow_save(), **{name: bad})  # type: ignore[arg-type]
        assert info.value.field == name


def _png_without_pillow_save() -> bytes:
    """A valid PNG built by hand, so monkeypatching ``Image.save`` does not affect the fixture."""
    import struct
    import zlib

    def chunk(kind: bytes, data: bytes = b"") -> bytes:
        return (
            struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))
        )

    raw = (b"\x00" + b"\x10\x20\x30" * 4) * 4
    return (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", struct.pack(">IIBBBBB", 4, 4, 8, 2, 0, 0, 0))
        + chunk(b"IDAT", zlib.compress(raw))
        + chunk(b"IEND")
    )


class TestAnimatedSupportProbe:
    def test_detects_the_encoder(self) -> None:
        assert _supports_animated_webp() is True  # Pillow wheels ship libwebp with animation

    def test_missing_webp_module(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setitem(sys.modules, "PIL._webp", None)
        assert _supports_animated_webp() is False


class TestOptionalDependency:
    def test_missing_pillow_gives_actionable_error(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setitem(sys.modules, "PIL.Image", None)
        with pytest.raises(MissingDependencyError) as info:
            fit_image(_png_without_pillow_save())
        assert info.value.extra == "media"
        assert "AnarchyBots[media]" in str(info.value)
        assert info.value.package == "Pillow"

    def test_importing_the_media_package_does_not_import_pillow(self) -> None:
        import subprocess

        code = (
            "import sys, AnarchyBots.media; "
            "sys.exit(1 if any(m == 'PIL' or m.startswith('PIL.') for m in sys.modules) else 0)"
        )
        assert subprocess.run([sys.executable, "-c", code], check=False).returncode == 0  # noqa: S603


class TestAsync:
    async def test_afit_image(self) -> None:
        out = await afit_image(encode(gradient(30, 30), "PNG"))
        assert out.mime == "image/png"
        assert (out.width, out.height) == (30, 30)

    async def test_afit_image_propagates_errors(self) -> None:
        with pytest.raises(UnsupportedMediaTypeError):
            await afit_image(b"nope")
