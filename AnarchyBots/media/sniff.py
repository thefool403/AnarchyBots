"""Image type detection and light structural validation from magic bytes.

Upstream accepts PNG, JPEG, WebP and GIF only (`POST /media`, `PUT /me/icon`, ...). The type is
**always
derived from the bytes**; a declared MIME type or file extension can never override it.

Two levels are offered:

* :func:`sniff_image_type` - signature only, cheap, never raises.
* :func:`probe_image` - signature **plus** a bounded structural walk (PNG chunks up to ``IEND``,
  JPEG
  segments up to the frame header and an ``EOI`` marker, GIF blocks up to the trailer, WebP
  RIFF/VP8*
  chunks). It returns the dimensions and frame count *without decoding any pixels*, which is what
  the
  decompression-bomb guard in :mod:`AnarchyBots.media.process` relies on.

Polyglots: only the **leading** structure is validated. Bytes *after* the image's own terminator
(PNG ``IEND``, JPEG ``EOI``, GIF trailer, the declared RIFF size) are tolerated here because the
upstream server re-encodes every image (stored as WebP); use
:func:`AnarchyBots.media.process.fit_image` to drop trailing data before upload if that matters.
Input that merely *contains* an image signature somewhere inside is never accepted: the signature
must
be at offset 0.
"""

from __future__ import annotations

import struct
from dataclasses import dataclass
from typing import Final

from AnarchyBots.media.errors import MalformedMediaError, UnsupportedMediaTypeError

__all__ = [
    "EXTENSION_TO_MIME",
    "MIME_GIF",
    "MIME_JPEG",
    "MIME_PNG",
    "MIME_WEBP",
    "SUPPORTED_MIME_TYPES",
    "ImageInfo",
    "mime_for_extension",
    "normalize_mime",
    "probe_image",
    "sniff_image_type",
]

MIME_PNG: Final = "image/png"
MIME_JPEG: Final = "image/jpeg"
MIME_WEBP: Final = "image/webp"
MIME_GIF: Final = "image/gif"

SUPPORTED_MIME_TYPES: Final = frozenset({MIME_PNG, MIME_JPEG, MIME_WEBP, MIME_GIF})

EXTENSION_TO_MIME: Final = {
    ".png": MIME_PNG,
    ".jpg": MIME_JPEG,
    ".jpeg": MIME_JPEG,
    ".jpe": MIME_JPEG,
    ".webp": MIME_WEBP,
    ".gif": MIME_GIF,
}

_PNG_SIGNATURE: Final = b"\x89PNG\r\n\x1a\n"
_MAX_PNG_CHUNK: Final = 0x7FFFFFFF

# JPEG markers that carry no length field (RSTn, SOI, EOI, TEM).
_JPEG_STANDALONE: Final = frozenset({0x01, *range(0xD0, 0xDA)})
# SOFn markers that define the frame header (C4 = DHT, C8 = JPG, CC = DAC are not frame headers).
_JPEG_SOF: Final = frozenset(
    {0xC0, 0xC1, 0xC2, 0xC3, 0xC5, 0xC6, 0xC7, 0xC9, 0xCA, 0xCB, 0xCD, 0xCE, 0xCF}
)


@dataclass(frozen=True, slots=True)
class ImageInfo:
    """Header-level facts about an image, obtained without decoding pixels."""

    mime: str
    width: int
    height: int
    frames: int = 1

    @property
    def pixels(self) -> int:
        """Pixels of one frame."""
        return self.width * self.height


def normalize_mime(value: str | None) -> str | None:
    """Lower-case a declared MIME type and drop parameters (``image/PNG; q=1`` -> ``image/png``)."""
    if not value:
        return None
    return value.split(";", 1)[0].strip().lower() or None


def mime_for_extension(name: str) -> str | None:
    """Return the MIME type implied by a file name's extension (informational only)."""
    dot = name.rfind(".")
    if dot < 0:
        return None
    return EXTENSION_TO_MIME.get(name[dot:].lower())


def sniff_image_type(data: bytes | bytearray | memoryview) -> str | None:
    """Return the canonical MIME type implied by the leading magic bytes, else ``None``.

    Never raises, whatever the input. Only the signature is checked; use :func:`probe_image` for a
    structural check.
    """
    head = bytes(data[:12])
    if head.startswith(_PNG_SIGNATURE):
        return MIME_PNG
    if len(head) >= 4 and head[0] == 0xFF and head[1] == 0xD8 and head[2] == 0xFF:
        marker = head[3]
        if 0xC0 <= marker <= 0xFE and marker not in _JPEG_STANDALONE:
            return MIME_JPEG
        return None
    if head[:6] in (b"GIF87a", b"GIF89a"):
        return MIME_GIF
    if len(head) >= 12 and head[:4] == b"RIFF" and head[8:12] == b"WEBP":
        return MIME_WEBP
    return None


def probe_image(data: bytes | bytearray | memoryview) -> ImageInfo:
    """Validate the structure of a PNG/JPEG/GIF/WebP and return its :class:`ImageInfo`.

    Raises:
        UnsupportedMediaTypeError: the bytes are not one of the four supported formats.
        MalformedMediaError: the signature is right but the structure is truncated or invalid.
    """
    raw = data if isinstance(data, bytes) else bytes(data)
    mime = sniff_image_type(raw)
    if mime is None:
        raise UnsupportedMediaTypeError(
            "Not a PNG, JPEG, WebP or GIF image (unrecognised or missing signature)"
        )
    if mime == MIME_PNG:
        return _probe_png(raw)
    if mime == MIME_JPEG:
        return _probe_jpeg(raw)
    if mime == MIME_GIF:
        return _probe_gif(raw)
    return _probe_webp(raw)


# --------------------------------------------------------------------------------------- PNG
def _probe_png(data: bytes) -> ImageInfo:
    size = len(data)
    pos = 8
    width = height = 0
    frames = 1
    first = True
    while pos + 8 <= size:
        (length,) = struct.unpack_from(">I", data, pos)
        ctype = data[pos + 4 : pos + 8]
        if length > _MAX_PNG_CHUNK or not ctype.isalpha():
            raise MalformedMediaError("Malformed PNG: invalid chunk header")
        end = pos + 8 + length + 4  # + CRC
        if end > size:
            raise MalformedMediaError("Malformed PNG: truncated chunk")
        if first:
            if ctype != b"IHDR" or length != 13:
                raise MalformedMediaError("Malformed PNG: first chunk is not a valid IHDR")
            width, height = struct.unpack_from(">II", data, pos + 8)
            if width == 0 or height == 0:
                raise MalformedMediaError("Malformed PNG: zero dimension")
            first = False
        elif ctype == b"acTL" and length >= 8:
            (frames,) = struct.unpack_from(">I", data, pos + 8)
            frames = max(frames, 1)
        elif ctype == b"IEND":
            return ImageInfo(MIME_PNG, width, height, frames)
        pos = end
    raise MalformedMediaError("Malformed PNG: truncated (no IEND chunk)")


# -------------------------------------------------------------------------------------- JPEG
def _probe_jpeg(data: bytes) -> ImageInfo:
    size = len(data)
    pos = 2  # after SOI
    while True:
        # Skip optional 0xFF fill bytes, then read the marker.
        while pos < size and data[pos] == 0xFF and pos + 1 < size and data[pos + 1] == 0xFF:
            pos += 1
        if pos + 2 > size or data[pos] != 0xFF:
            raise MalformedMediaError("Malformed JPEG: truncated or invalid marker")
        marker = data[pos + 1]
        if marker in _JPEG_STANDALONE:
            pos += 2
            continue
        if marker in {0x00, 0xFF}:
            raise MalformedMediaError("Malformed JPEG: invalid marker")
        if pos + 4 > size:
            raise MalformedMediaError("Malformed JPEG: truncated segment header")
        (length,) = struct.unpack_from(">H", data, pos + 2)
        if length < 2 or pos + 2 + length > size:
            raise MalformedMediaError("Malformed JPEG: invalid or truncated segment")
        if marker in _JPEG_SOF:
            if length < 8:
                raise MalformedMediaError("Malformed JPEG: short frame header")
            height, width = struct.unpack_from(">HH", data, pos + 5)
            if width == 0 or height == 0:
                raise MalformedMediaError("Malformed JPEG: zero dimension")
            if data.rfind(b"\xff\xd9") <= pos:
                raise MalformedMediaError("Malformed JPEG: truncated (no EOI marker)")
            return ImageInfo(MIME_JPEG, width, height, 1)
        if marker == 0xDA:  # SOS before any frame header
            raise MalformedMediaError("Malformed JPEG: image data before frame header")
        pos += 2 + length


# --------------------------------------------------------------------------------------- GIF
def _skip_gif_sub_blocks(data: bytes, pos: int) -> int:
    size = len(data)
    while True:
        if pos >= size:
            raise MalformedMediaError("Malformed GIF: truncated data sub-blocks")
        block = data[pos]
        pos += 1
        if block == 0:
            return pos
        pos += block


def _probe_gif(data: bytes) -> ImageInfo:
    size = len(data)
    if size < 13:
        raise MalformedMediaError("Malformed GIF: truncated header")
    width, height = struct.unpack_from("<HH", data, 6)
    if width == 0 or height == 0:
        raise MalformedMediaError("Malformed GIF: zero dimension")
    flags = data[10]
    pos = 13
    if flags & 0x80:
        pos += 3 * (2 ** ((flags & 0x07) + 1))
    frames = 0
    while True:
        if pos >= size:
            raise MalformedMediaError("Malformed GIF: truncated (no trailer)")
        block = data[pos]
        if block == 0x3B:
            if frames == 0:
                raise MalformedMediaError("Malformed GIF: no image data")
            return ImageInfo(MIME_GIF, width, height, frames)
        if block == 0x21:  # extension: introducer, label, sub-blocks
            pos = _skip_gif_sub_blocks(data, pos + 2)
        elif block == 0x2C:  # image descriptor
            if pos + 10 > size:
                raise MalformedMediaError("Malformed GIF: truncated image descriptor")
            local_flags = data[pos + 9]
            pos += 10
            if local_flags & 0x80:
                pos += 3 * (2 ** ((local_flags & 0x07) + 1))
            pos += 1  # LZW minimum code size
            pos = _skip_gif_sub_blocks(data, pos)
            frames += 1
        else:
            raise MalformedMediaError("Malformed GIF: unknown block type")


# -------------------------------------------------------------------------------------- WebP
def _probe_webp(data: bytes) -> ImageInfo:
    size = len(data)
    if size < 20:
        raise MalformedMediaError("Malformed WebP: truncated header")
    (riff_size,) = struct.unpack_from("<I", data, 4)
    if riff_size < 12:
        raise MalformedMediaError("Malformed WebP: invalid RIFF size")
    end = riff_size + 8
    if end > size:
        raise MalformedMediaError("Malformed WebP: truncated (RIFF size exceeds data)")
    pos = 12
    width = height = 0
    frames = 0
    animated = False
    has_image = False
    first = True
    while pos + 8 <= end:
        fourcc = data[pos : pos + 4]
        (chunk_size,) = struct.unpack_from("<I", data, pos + 4)
        body = pos + 8
        if body + chunk_size > end:
            raise MalformedMediaError("Malformed WebP: chunk exceeds RIFF size")
        if first:
            if fourcc not in (b"VP8 ", b"VP8L", b"VP8X"):
                raise MalformedMediaError("Malformed WebP: unexpected first chunk")
            first = False
        if fourcc == b"VP8X":
            if chunk_size < 10:
                raise MalformedMediaError("Malformed WebP: short VP8X chunk")
            animated = bool(data[body] & 0x02)
            width = 1 + int.from_bytes(data[body + 4 : body + 7], "little")
            height = 1 + int.from_bytes(data[body + 7 : body + 10], "little")
        elif fourcc == b"VP8 " and width == 0:
            width, height = _webp_lossy_dims(data, body, chunk_size)
        elif fourcc == b"VP8L" and width == 0:
            width, height = _webp_lossless_dims(data, body, chunk_size)
        if fourcc in (b"VP8 ", b"VP8L"):
            has_image = True
        elif fourcc == b"ANMF":
            has_image = True
            frames += 1
        pos = body + chunk_size + (chunk_size & 1)
    if not has_image or width == 0 or height == 0:
        raise MalformedMediaError("Malformed WebP: no image chunk")
    if animated:
        return ImageInfo(MIME_WEBP, width, height, max(frames, 1))
    return ImageInfo(MIME_WEBP, width, height, 1)


def _webp_lossy_dims(data: bytes, body: int, chunk_size: int) -> tuple[int, int]:
    if chunk_size < 10 or data[body] & 0x01 or data[body + 3 : body + 6] != b"\x9d\x01\x2a":
        raise MalformedMediaError("Malformed WebP: invalid VP8 key frame header")
    width = struct.unpack_from("<H", data, body + 6)[0] & 0x3FFF
    height = struct.unpack_from("<H", data, body + 8)[0] & 0x3FFF
    if width == 0 or height == 0:
        raise MalformedMediaError("Malformed WebP: zero dimension")
    return width, height


def _webp_lossless_dims(data: bytes, body: int, chunk_size: int) -> tuple[int, int]:
    if chunk_size < 5 or data[body] != 0x2F:
        raise MalformedMediaError("Malformed WebP: invalid VP8L header")
    bits = struct.unpack_from("<I", data, body + 1)[0]
    return (bits & 0x3FFF) + 1, ((bits >> 14) & 0x3FFF) + 1
