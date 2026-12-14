"""Content-type confusion: bytes decide, never names, extensions or declared MIME types."""

from __future__ import annotations

import io
from typing import TYPE_CHECKING

import pytest

from AnarchyBots.media import (
    MIME_GIF,
    MIME_JPEG,
    MIME_PNG,
    MalformedMediaError,
    UnsupportedMediaTypeError,
    probe_image,
    read_media_source,
    sniff_image_type,
)

if TYPE_CHECKING:
    import pathlib

pytestmark = pytest.mark.security

EXTRA_NON_IMAGES = {
    "exe": b"MZ\x90\x00\x03\x00\x00\x00" + b"\x00" * 64,
    "elf": b"\x7fELF\x02\x01\x01" + b"\x00" * 64,
    "wav": b"RIFF\x24\x00\x00\x00WAVEfmt " + b"\x00" * 24,
    "avi": b"RIFF\x24\x00\x00\x00AVI LIST" + b"\x00" * 24,
    "svg_in_png_clothes": b'<svg xmlns="http://www.w3.org/2000/svg"><script>1</script></svg>',
    "php": b"<?php system($_GET['c']); ?>",
    "shell": b"#!/bin/sh\nrm -rf /\n",
    "utf8_bom_html": b"\xef\xbb\xbf<html>",
}


class TestExtensionAndDeclaredTypeNeverWin:
    @pytest.mark.parametrize("name", ["evil.png", "evil.jpg", "evil.gif", "evil.webp", "evil.PNG"])
    @pytest.mark.parametrize("kind", ["html", "svg", "bmp", "pdf", "zip", "text", "tiff", "ico"])
    def test_non_image_with_image_extension(
        self, tmp_path: pathlib.Path, imgs, name: str, kind: str
    ) -> None:
        path = tmp_path / name
        path.write_bytes(imgs.NOT_IMAGES[kind])
        with pytest.raises(UnsupportedMediaTypeError):
            read_media_source(path)

    @pytest.mark.parametrize("kind", sorted(EXTRA_NON_IMAGES))
    def test_other_dangerous_content(self, kind: str) -> None:
        data = EXTRA_NON_IMAGES[kind]
        assert sniff_image_type(data) is None
        with pytest.raises(UnsupportedMediaTypeError):
            read_media_source(data, declared_mime="image/png")

    @pytest.mark.parametrize("declared", ["image/png", "image/jpeg", "image/svg+xml", "text/html"])
    def test_declared_mime_cannot_launder_html(self, imgs, declared: str) -> None:
        with pytest.raises(UnsupportedMediaTypeError):
            read_media_source(imgs.NOT_IMAGES["html"], declared_mime=declared)

    def test_png_named_jpg_is_reported_as_png(self, tmp_path: pathlib.Path, imgs) -> None:
        path = tmp_path / "photo.jpg"
        path.write_bytes(imgs.png())
        payload = read_media_source(path)
        assert payload.mime == MIME_PNG
        assert payload.declared_mismatch is True

    def test_jpeg_declared_as_gif_is_reported_as_jpeg(self, imgs) -> None:
        payload = read_media_source(imgs.jpeg(), declared_mime=MIME_GIF)
        assert payload.mime == MIME_JPEG
        assert payload.declared_mismatch is True

    def test_stream_name_is_not_trusted(self, tmp_path: pathlib.Path, imgs) -> None:
        path = tmp_path / "x.gif"
        path.write_bytes(imgs.NOT_IMAGES["html"])
        with path.open("rb") as handle, pytest.raises(UnsupportedMediaTypeError):
            read_media_source(handle)


class TestSignatureMustLeadTheFile:
    @pytest.mark.parametrize("prefix", [b"<html>", b"\x00", b" ", b"\xef\xbb\xbf", b"junk" * 100])
    @pytest.mark.parametrize("builder", ["png", "jpeg", "gif", "webp_lossless"])
    def test_embedded_image_after_a_prefix_is_rejected(
        self, imgs, prefix: bytes, builder: str
    ) -> None:
        with pytest.raises(UnsupportedMediaTypeError):
            read_media_source(prefix + getattr(imgs, builder)())

    def test_image_inside_a_zip_like_container_is_rejected(self, imgs) -> None:
        with pytest.raises(UnsupportedMediaTypeError):
            read_media_source(b"PK\x03\x04" + b"\x00" * 26 + imgs.png())


class TestSignatureWithGarbageBody:
    @pytest.mark.parametrize(
        "data",
        [
            b"\x89PNG\r\n\x1a\n<script>alert(1)</script>",
            b"\x89PNG\r\n\x1a\n" + b"A" * 200,
            b"GIF89a<script>alert(1)</script>",
            b"GIF89a" + b"\xff" * 64,
            b"\xff\xd8\xff\xe0<script>alert(1)</script>",
            b"\xff\xd8\xff\xe0" + b"\x00" * 64,
            b"RIFF\xff\xff\xff\xffWEBP<script>alert(1)</script>",
            b"RIFF\x20\x00\x00\x00WEBPJUNKJUNKJUNKJUNKJUNKJUNKJUNK",
        ],
    )
    def test_malformed(self, data: bytes) -> None:
        with pytest.raises(MalformedMediaError):
            read_media_source(data)

    def test_header_only_files(self) -> None:
        for data in (
            b"\x89PNG\r\n\x1a\n",
            b"GIF89a",
            b"\xff\xd8\xff\xe0",
            b"RIFF\x04\x00\x00\x00WEBP",
        ):
            with pytest.raises(MalformedMediaError):
                read_media_source(data)


class TestTrailingDataPolicy:
    """Trailing bytes after a complete image are tolerated by the *probe* (documented) ...

    ... because upstream re-encodes every upload; ``fit_image`` is how to actually drop them.
    """

    @pytest.mark.parametrize(
        ("builder", "kwargs"),
        [("png", {}), ("jpeg", {}), ("gif", {}), ("webp_lossless", {})],
    )
    def test_trailer_is_tolerated_by_probe(self, imgs, builder: str, kwargs: dict) -> None:
        data = getattr(imgs, builder)(**kwargs)
        info = probe_image(data + b"<script>alert(1)</script>")
        assert info.mime in {MIME_PNG, MIME_JPEG, MIME_GIF, "image/webp"}

    def test_fit_image_removes_a_smuggled_payload(self) -> None:
        pytest.importorskip("PIL")
        from PIL import Image

        from AnarchyBots.media import fit_image

        buffer = io.BytesIO()
        Image.new("RGB", (16, 16), (10, 20, 30)).save(buffer, "PNG")
        smuggled = buffer.getvalue() + b"<script>alert('pwn')</script>"
        assert b"<script>" in smuggled
        out = fit_image(smuggled)
        assert b"<script>" not in out.data
        assert b"alert" not in out.data
