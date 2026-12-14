"""Hand-built, Pillow-free image bytes for the media tests.

The images are structurally valid for header parsing (``probe_image``); only the PNG output is a
fully decodable image (small sizes). Loaded by file path from the unit and security conftests.
"""

from __future__ import annotations

import struct
import zlib
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Sequence

PNG_SIG = b"\x89PNG\r\n\x1a\n"


def png_chunk(ctype: bytes, data: bytes = b"") -> bytes:
    crc = zlib.crc32(ctype + data) & 0xFFFFFFFF
    return struct.pack(">I", len(data)) + ctype + data + struct.pack(">I", crc)


def png(
    width: int = 1,
    height: int = 1,
    *,
    idat: bytes | None = None,
    extra: Sequence[bytes] = (),
    trailing: bytes = b"",
    iend: bool = True,
    ihdr: bytes | None = None,
) -> bytes:
    """An RGB 8-bit PNG. Small sizes carry real pixel data; huge claimed sizes carry none."""
    if ihdr is None:
        ihdr = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    if idat is None:
        if width * height <= 1_000_000:
            raw = (b"\x00" + bytes(width * 3)) * height
            idat = zlib.compress(raw)
        else:
            idat = zlib.compress(b"")
    body = PNG_SIG + png_chunk(b"IHDR", ihdr) + b"".join(extra) + png_chunk(b"IDAT", idat)
    if iend:
        body += png_chunk(b"IEND")
    return body + trailing


def apng(frames: int, width: int = 1, height: int = 1) -> bytes:
    actl = png_chunk(b"acTL", struct.pack(">II", frames, 0))
    return png(width, height, extra=[actl])


def jpeg(
    width: int = 1,
    height: int = 1,
    *,
    eoi: bool = True,
    trailing: bytes = b"",
    sof_marker: int = 0xC0,
) -> bytes:
    app0 = b"\xff\xe0" + struct.pack(">H", 16) + b"JFIF\x00\x01\x01\x00\x00\x01\x00\x01\x00\x00"
    sof = (
        bytes([0xFF, sof_marker])
        + struct.pack(">H", 17)
        + bytes([8])
        + struct.pack(">HH", height, width)
        + bytes([3, 1, 0x11, 0, 2, 0x11, 1, 3, 0x11, 1])
    )
    sos = b"\xff\xda" + struct.pack(">H", 12) + bytes([3, 1, 0, 2, 0x11, 3, 0x11, 0, 63, 0])
    out = b"\xff\xd8" + app0 + sof + sos + b"\x12\x34\x56\x78"
    if eoi:
        out += b"\xff\xd9"
    return out + trailing


def gif(
    width: int = 1,
    height: int = 1,
    *,
    frames: int = 1,
    version: bytes = b"89a",
    trailer: bool = True,
    trailing: bytes = b"",
) -> bytes:
    head = b"GIF" + version + struct.pack("<HH", width, height) + bytes([0x80, 0, 0])
    head += b"\x00\x00\x00\xff\xff\xff"  # global colour table (2 entries)
    frame = (
        b"\x21\xf9\x04\x00\x0a\x00\x00\x00"  # graphic control extension
        b"\x2c"
        + struct.pack("<HHHH", 0, 0, width, height)
        + b"\x00"
        + b"\x02\x02\x44\x01\x00"  # LZW min size 2, one 2-byte sub-block, terminator
    )
    out = head + frame * frames
    if trailer:
        out += b"\x3b"
    return out + trailing


def _riff(chunks: bytes) -> bytes:
    return b"RIFF" + struct.pack("<I", 4 + len(chunks)) + b"WEBP" + chunks


def _wchunk(fourcc: bytes, data: bytes) -> bytes:
    return fourcc + struct.pack("<I", len(data)) + data + (b"\x00" if len(data) & 1 else b"")


def webp_lossless(width: int = 1, height: int = 1) -> bytes:
    bits = (width - 1) | ((height - 1) << 14)
    return _riff(_wchunk(b"VP8L", b"\x2f" + struct.pack("<I", bits) + b"\x00" * 4))


def webp_lossy(width: int = 1, height: int = 1) -> bytes:
    data = b"\x10\x02\x00" + b"\x9d\x01\x2a" + struct.pack("<HH", width, height) + b"\x00" * 4
    return _riff(_wchunk(b"VP8 ", data))


def webp_extended(width: int = 1, height: int = 1, *, animated_frames: int = 0) -> bytes:
    flags = 0x02 if animated_frames else 0x00
    vp8x = (
        bytes([flags, 0, 0, 0])
        + (width - 1).to_bytes(3, "little")
        + (height - 1).to_bytes(3, "little")
    )
    chunks = _wchunk(b"VP8X", vp8x)
    inner = b"VP8L" + struct.pack("<I", 9) + b"\x2f" + struct.pack("<I", 0) + b"\x00" * 4 + b"\x00"
    if animated_frames:
        anmf_body = b"\x00" * 16 + inner
        for _ in range(animated_frames):
            chunks += _wchunk(b"ANMF", anmf_body)
    else:
        packed = ((width - 1) & 0x3FFF) | (((height - 1) & 0x3FFF) << 14)  # VP8L: 14-bit sizes
        chunks += _wchunk(b"VP8L", b"\x2f" + struct.pack("<I", packed) + b"\x00" * 4)
    return _riff(chunks)


NOT_IMAGES: dict[str, bytes] = {
    "html": b"<!doctype html><html><body><script>alert(1)</script></body></html>",
    "svg": b'<?xml version="1.0"?><svg xmlns="http://www.w3.org/2000/svg" width="1" height="1"/>',
    "bmp": b"BM" + b"\x00" * 60,
    "pdf": b"%PDF-1.7\n1 0 obj<<>>endobj\n",
    "zip": b"PK\x03\x04" + b"\x00" * 30,
    "text": b"hello world",
    "empty": b"",
    "tiff": b"II*\x00" + b"\x00" * 20,
    "ico": b"\x00\x00\x01\x00\x01\x00" + b"\x00" * 20,
}
