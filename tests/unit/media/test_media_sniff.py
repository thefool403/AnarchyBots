"""Signature sniffing and structural probing (no Pillow needed)."""

from __future__ import annotations

import struct

import pytest

from AnarchyBots.exceptions import MediaError
from AnarchyBots.media import (
    MIME_GIF,
    MIME_JPEG,
    MIME_PNG,
    MIME_WEBP,
    SUPPORTED_MIME_TYPES,
    ImageInfo,
    MalformedMediaError,
    UnsupportedMediaTypeError,
    probe_image,
    sniff_image_type,
)
from AnarchyBots.media.sniff import mime_for_extension, normalize_mime

NON_IMAGE_KINDS = ["html", "svg", "bmp", "pdf", "zip", "text", "empty", "tiff", "ico"]


class TestSniff:
    def test_supported_set(self) -> None:
        assert {MIME_PNG, MIME_JPEG, MIME_WEBP, MIME_GIF} == SUPPORTED_MIME_TYPES

    @pytest.mark.parametrize(
        ("builder", "mime"),
        [
            ("png", MIME_PNG),
            ("jpeg", MIME_JPEG),
            ("gif", MIME_GIF),
            ("webp_lossless", MIME_WEBP),
            ("webp_lossy", MIME_WEBP),
            ("webp_extended", MIME_WEBP),
        ],
    )
    def test_known_images(self, imgs, builder: str, mime: str) -> None:
        assert sniff_image_type(getattr(imgs, builder)()) == mime

    def test_gif87a(self, imgs) -> None:
        assert sniff_image_type(imgs.gif(version=b"87a")) == MIME_GIF

    @pytest.mark.parametrize("kind", NON_IMAGE_KINDS)
    def test_non_images_rejected(self, imgs, kind: str) -> None:
        assert sniff_image_type(imgs.NOT_IMAGES[kind]) is None

    @pytest.mark.parametrize("wrap", [bytes, bytearray, memoryview])
    def test_accepts_bytes_like(self, imgs, wrap) -> None:
        assert sniff_image_type(wrap(imgs.png())) == MIME_PNG

    def test_signature_must_be_at_offset_zero(self, imgs) -> None:
        assert sniff_image_type(b"junk" + imgs.png()) is None
        assert sniff_image_type(b"\x00" + imgs.jpeg()) is None

    @pytest.mark.parametrize("marker", [0xD0, 0xD7, 0xD8, 0xD9, 0x01, 0x00, 0xFF, 0xBF])
    def test_jpeg_needs_a_real_marker(self, marker: int) -> None:
        assert sniff_image_type(bytes([0xFF, 0xD8, 0xFF, marker, 0, 2])) is None

    @pytest.mark.parametrize("marker", [0xC0, 0xDB, 0xE0, 0xE1, 0xFE])
    def test_jpeg_accepts_common_markers(self, marker: int) -> None:
        assert sniff_image_type(bytes([0xFF, 0xD8, 0xFF, marker, 0, 2])) == MIME_JPEG

    def test_riff_non_webp_is_not_webp(self) -> None:
        wav = b"RIFF" + struct.pack("<I", 4) + b"WAVE"
        assert sniff_image_type(wav) is None
        assert sniff_image_type(b"RIFF") is None


class TestHelpers:
    @pytest.mark.parametrize(
        ("raw", "expected"),
        [
            ("image/PNG", "image/png"),
            (" image/jpeg ; charset=binary", "image/jpeg"),
            ("", None),
            (None, None),
            (";q=1", None),
        ],
    )
    def test_normalize_mime(self, raw, expected) -> None:
        assert normalize_mime(raw) == expected

    @pytest.mark.parametrize(
        ("name", "mime"),
        [
            ("a.png", MIME_PNG),
            ("A.JPG", MIME_JPEG),
            ("a.jpeg", MIME_JPEG),
            ("x.webp", MIME_WEBP),
            ("x.gif", MIME_GIF),
            ("x.bmp", None),
            ("noext", None),
            ("a.tar.gz", None),
        ],
    )
    def test_mime_for_extension(self, name: str, mime: str | None) -> None:
        assert mime_for_extension(name) == mime


class TestProbeValid:
    def test_png(self, imgs) -> None:
        assert probe_image(imgs.png(5, 7)) == ImageInfo(MIME_PNG, 5, 7, 1)

    def test_png_trailing_data_after_iend_is_tolerated(self, imgs) -> None:
        info = probe_image(imgs.png(2, 2, trailing=b"<script>alert(1)</script>"))
        assert (info.width, info.height) == (2, 2)

    def test_apng_frames(self, imgs) -> None:
        assert probe_image(imgs.apng(6)).frames == 6

    def test_apng_zero_frames_clamped(self, imgs) -> None:
        assert probe_image(imgs.apng(0)).frames == 1

    def test_jpeg(self, imgs) -> None:
        assert probe_image(imgs.jpeg(640, 480)) == ImageInfo(MIME_JPEG, 640, 480, 1)

    @pytest.mark.parametrize("sof", [0xC0, 0xC1, 0xC2, 0xC9])
    def test_jpeg_sof_variants(self, imgs, sof: int) -> None:
        assert probe_image(imgs.jpeg(3, 4, sof_marker=sof)).width == 3

    def test_jpeg_fill_bytes_before_marker(self, imgs) -> None:
        # 0xFF fill bytes are legal between segments; the SOF must still be found.
        base = imgs.jpeg(9, 8)
        cut = base.index(b"\xff\xc0")
        assert probe_image(base[:cut] + b"\xff\xff" + base[cut:]).height == 8

    def test_gif(self, imgs) -> None:
        assert probe_image(imgs.gif(10, 20)) == ImageInfo(MIME_GIF, 10, 20, 1)

    def test_gif_frames(self, imgs) -> None:
        assert probe_image(imgs.gif(2, 2, frames=5)).frames == 5

    def test_gif_without_global_colour_table(self) -> None:
        head = b"GIF89a" + struct.pack("<HH", 1, 1) + bytes([0x00, 0, 0])
        frame = b"\x2c" + struct.pack("<HHHH", 0, 0, 1, 1) + b"\x00" + b"\x02\x02\x44\x01\x00"
        assert probe_image(head + frame + b"\x3b").frames == 1

    def test_gif_with_local_colour_table(self) -> None:
        head = b"GIF89a" + struct.pack("<HH", 1, 1) + bytes([0x00, 0, 0])
        frame = (
            b"\x2c"
            + struct.pack("<HHHH", 0, 0, 1, 1)
            + bytes([0x80])
            + b"\x00\x00\x00\xff\xff\xff"
            + b"\x02\x02\x44\x01\x00"
        )
        assert probe_image(head + frame + b"\x3b").width == 1

    def test_webp_lossless(self, imgs) -> None:
        assert probe_image(imgs.webp_lossless(123, 45)) == ImageInfo(MIME_WEBP, 123, 45, 1)

    def test_webp_lossy(self, imgs) -> None:
        assert probe_image(imgs.webp_lossy(321, 54)) == ImageInfo(MIME_WEBP, 321, 54, 1)

    def test_webp_extended_static(self, imgs) -> None:
        assert probe_image(imgs.webp_extended(77, 88)) == ImageInfo(MIME_WEBP, 77, 88, 1)

    def test_webp_animated(self, imgs) -> None:
        assert probe_image(imgs.webp_extended(10, 10, animated_frames=4)).frames == 4

    def test_webp_trailing_data_beyond_riff_is_tolerated(self, imgs) -> None:
        assert probe_image(imgs.webp_lossless(2, 2) + b"GARBAGE").width == 2

    @pytest.mark.parametrize("wrap", [bytearray, memoryview])
    def test_accepts_bytes_like(self, imgs, wrap) -> None:
        assert probe_image(wrap(imgs.gif())).mime == MIME_GIF

    def test_pixels_property(self) -> None:
        assert ImageInfo(MIME_PNG, 4, 5).pixels == 20


class TestProbeRejects:
    @pytest.mark.parametrize("kind", NON_IMAGE_KINDS)
    def test_unsupported(self, imgs, kind: str) -> None:
        with pytest.raises(UnsupportedMediaTypeError):
            probe_image(imgs.NOT_IMAGES[kind])

    # ---- PNG
    def test_png_signature_only(self) -> None:
        with pytest.raises(MalformedMediaError):
            probe_image(b"\x89PNG\r\n\x1a\n")

    def test_png_no_iend(self, imgs) -> None:
        with pytest.raises(MalformedMediaError, match="IEND"):
            probe_image(imgs.png(iend=False))

    def test_png_truncated_chunk(self, imgs) -> None:
        with pytest.raises(MalformedMediaError):
            probe_image(imgs.png()[:-9])

    def test_png_first_chunk_not_ihdr(self, imgs) -> None:
        data = b"\x89PNG\r\n\x1a\n" + imgs.png_chunk(b"IDAT", b"x") + imgs.png_chunk(b"IEND")
        with pytest.raises(MalformedMediaError, match="IHDR"):
            probe_image(data)

    def test_png_short_ihdr(self, imgs) -> None:
        with pytest.raises(MalformedMediaError):
            probe_image(imgs.png(ihdr=b"\x00" * 12))

    @pytest.mark.parametrize(("w", "h"), [(0, 5), (5, 0), (0, 0)])
    def test_png_zero_dimension(self, imgs, w: int, h: int) -> None:
        with pytest.raises(MalformedMediaError, match="zero"):
            probe_image(imgs.png(ihdr=struct.pack(">IIBBBBB", w, h, 8, 2, 0, 0, 0)))

    def test_png_bad_chunk_type(self, imgs) -> None:
        bad = struct.pack(">I", 0) + b"12\x00\x01" + b"\x00" * 4
        with pytest.raises(MalformedMediaError):
            probe_image(imgs.png(extra=[bad]))

    def test_png_huge_declared_chunk(self, imgs) -> None:
        bad = struct.pack(">I", 0xFFFFFFFF) + b"tEXt" + b"\x00" * 4
        with pytest.raises(MalformedMediaError):
            probe_image(imgs.png(extra=[bad]))

    # ---- JPEG
    def test_jpeg_no_eoi(self, imgs) -> None:
        with pytest.raises(MalformedMediaError, match="EOI"):
            probe_image(imgs.jpeg(eoi=False))

    def test_jpeg_truncated_before_sof(self, imgs) -> None:
        with pytest.raises(MalformedMediaError):
            probe_image(imgs.jpeg()[:8])

    def test_jpeg_sos_before_sof(self) -> None:
        data = b"\xff\xd8\xff\xda" + struct.pack(">H", 2) + b"\xff\xd9"
        with pytest.raises(MalformedMediaError, match="before frame"):
            probe_image(data)

    def test_jpeg_zero_dimension(self, imgs) -> None:
        with pytest.raises(MalformedMediaError, match="zero"):
            probe_image(imgs.jpeg(0, 5))

    def test_jpeg_invalid_segment_length(self) -> None:
        with pytest.raises(MalformedMediaError):
            probe_image(b"\xff\xd8\xff\xe0" + struct.pack(">H", 1) + b"\xff\xd9")

    def test_jpeg_segment_overruns_data(self) -> None:
        with pytest.raises(MalformedMediaError):
            probe_image(b"\xff\xd8\xff\xe0" + struct.pack(">H", 5000) + b"JFIF")

    def test_jpeg_short_frame_header(self) -> None:
        data = b"\xff\xd8\xff\xc0" + struct.pack(">H", 4) + b"\x08\x00" + b"\xff\xd9"
        with pytest.raises(MalformedMediaError, match="short frame"):
            probe_image(data)

    def test_jpeg_standalone_markers_then_eof(self) -> None:
        with pytest.raises(MalformedMediaError):
            probe_image(b"\xff\xd8\xff\xe0" + struct.pack(">H", 2) + b"\xff\xd0\xff\xd1")

    def test_jpeg_invalid_marker_byte(self) -> None:
        data = b"\xff\xd8\xff\xe0" + struct.pack(">H", 2) + b"\xff\x00\x00\x00"
        with pytest.raises(MalformedMediaError, match="invalid marker"):
            probe_image(data)

    def test_jpeg_garbage_after_segment(self) -> None:
        data = b"\xff\xd8\xff\xe0" + struct.pack(">H", 2) + b"\x00\x00"
        with pytest.raises(MalformedMediaError):
            probe_image(data)

    # ---- GIF
    def test_gif_no_trailer(self, imgs) -> None:
        with pytest.raises(MalformedMediaError, match="trailer"):
            probe_image(imgs.gif(trailer=False))

    def test_gif_header_only(self) -> None:
        with pytest.raises(MalformedMediaError):
            probe_image(b"GIF89a")

    def test_gif_zero_dimension(self, imgs) -> None:
        with pytest.raises(MalformedMediaError, match="zero"):
            probe_image(imgs.gif(0, 3))

    def test_gif_no_frames(self) -> None:
        head = b"GIF89a" + struct.pack("<HH", 1, 1) + bytes([0x00, 0, 0])
        with pytest.raises(MalformedMediaError, match="no image"):
            probe_image(head + b"\x3b")

    def test_gif_unknown_block(self) -> None:
        head = b"GIF89a" + struct.pack("<HH", 1, 1) + bytes([0x00, 0, 0])
        with pytest.raises(MalformedMediaError, match="unknown block"):
            probe_image(head + b"\x99")

    def test_gif_truncated_image_descriptor(self) -> None:
        head = b"GIF89a" + struct.pack("<HH", 1, 1) + bytes([0x00, 0, 0])
        with pytest.raises(MalformedMediaError):
            probe_image(head + b"\x2c\x00\x00")

    def test_gif_truncated_sub_blocks(self) -> None:
        head = b"GIF89a" + struct.pack("<HH", 1, 1) + bytes([0x00, 0, 0])
        with pytest.raises(MalformedMediaError):
            probe_image(head + b"\x21\xf9\x04\x00")

    # ---- WebP
    def test_webp_too_short(self) -> None:
        with pytest.raises(MalformedMediaError):
            probe_image(b"RIFF\x04\x00\x00\x00WEBP")

    def test_webp_riff_size_exceeds_data(self, imgs) -> None:
        with pytest.raises(MalformedMediaError, match="truncated"):
            probe_image(imgs.webp_lossless(4, 4)[:-3])

    def test_webp_invalid_riff_size(self) -> None:
        with pytest.raises(MalformedMediaError):
            probe_image(b"RIFF" + struct.pack("<I", 2) + b"WEBP" + b"\x00" * 16)

    def test_webp_unexpected_first_chunk(self) -> None:
        chunk = b"JUNK" + struct.pack("<I", 4) + b"abcd"
        data = b"RIFF" + struct.pack("<I", 4 + len(chunk) + 8) + b"WEBP" + chunk + b"\x00" * 8
        with pytest.raises(MalformedMediaError, match="first chunk"):
            probe_image(data)

    def test_webp_chunk_exceeds_riff(self) -> None:
        chunk = b"VP8L" + struct.pack("<I", 9999) + b"\x2f" + b"\x00" * 8
        data = b"RIFF" + struct.pack("<I", 4 + len(chunk)) + b"WEBP" + chunk
        with pytest.raises(MalformedMediaError, match="exceeds"):
            probe_image(data)

    def test_webp_bad_vp8l_signature(self, imgs) -> None:
        data = bytearray(imgs.webp_lossless())
        data[20] = 0x00  # the 0x2f signature byte
        with pytest.raises(MalformedMediaError, match="VP8L"):
            probe_image(bytes(data))

    def test_webp_vp8_not_keyframe(self, imgs) -> None:
        data = bytearray(imgs.webp_lossy())
        data[20] |= 0x01
        with pytest.raises(MalformedMediaError, match="VP8"):
            probe_image(bytes(data))

    def test_webp_vp8_zero_dimension(self, imgs) -> None:
        with pytest.raises(MalformedMediaError, match="zero"):
            probe_image(imgs.webp_lossy(0, 3))

    def test_webp_short_vp8x(self) -> None:
        chunk = b"VP8X" + struct.pack("<I", 4) + b"\x00" * 4
        data = b"RIFF" + struct.pack("<I", 4 + len(chunk)) + b"WEBP" + chunk + b"\x00" * 8
        with pytest.raises(MalformedMediaError):
            probe_image(data)

    def test_webp_vp8x_without_image_chunk(self) -> None:
        vp8x = b"VP8X" + struct.pack("<I", 10) + bytes(10)
        data = b"RIFF" + struct.pack("<I", 4 + len(vp8x)) + b"WEBP" + vp8x
        with pytest.raises(MalformedMediaError, match="no image"):
            probe_image(data)

    def test_all_errors_are_media_errors(self, imgs) -> None:
        for data in (imgs.NOT_IMAGES["html"], imgs.png(iend=False)):
            with pytest.raises(MediaError):
                probe_image(data)


class TestTruncation:
    """Cutting a valid image anywhere must give a *clean* error, never another exception."""

    @pytest.mark.parametrize(
        "builder", ["png", "jpeg", "gif", "webp_lossless", "webp_lossy", "webp_extended"]
    )
    def test_every_prefix(self, imgs, builder: str) -> None:
        data = getattr(imgs, builder)()
        for cut in range(len(data) - 1):
            with pytest.raises((UnsupportedMediaTypeError, MalformedMediaError)):
                probe_image(data[:cut])
