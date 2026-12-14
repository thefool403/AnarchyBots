"""Optional Pillow-based image fitting (``pip install "AnarchyBots[media]"``).

:func:`fit_image` re-encodes an image so it satisfies the upstream upload limits (PNG/JPEG/WebP/GIF,
at most 512 KB). It is *never* applied implicitly by the clients; it is an explicit helper.

Safety model (all enforced **before** pixels are decoded, from header facts parsed by
:func:`AnarchyBots.media.sniff.probe_image`, so the guard works even for images Pillow would
happily try to expand):

* ``max_pixels`` - pixels of one frame (default 25 MP, well below Pillow's own bomb threshold).
* ``max_frames`` - number of animation frames (GIF/APNG/animated WebP).
* ``max_total_pixels`` - memory budget for animations; frames are down-scaled to fit it.
* ``max_attempts`` - hard cap on encode attempts (bounded CPU).
* Pillow is only allowed to open PNG/JPEG/WebP/GIF (``formats=``), never any other decoder.
* Pillow's global ``Image.MAX_IMAGE_PIXELS`` is **not** mutated (no process-wide side effects);
  ``Image.DecompressionBombError`` is mapped to :class:`MediaTooLargeError`.

Output is always *clean*: all metadata (EXIF, ICC, XMP, text chunks, comments) is dropped by
building a
fresh image, after applying the EXIF orientation so photos stay upright. Static images keep their
format family (PNG -> PNG, falling back to lossy WebP if it cannot fit; JPEG -> JPEG; WebP -> WebP;
static GIF -> PNG). Animations are re-encoded as animated WebP. Lossy re-encoding and down-scaling
are
applied only as far as needed to fit ``max_bytes``.

The upstream dimension/frame limits are **not documented**; the defaults here are conservative SDK
choices, not upstream guarantees (see ``docs/known-limitations.md``).
"""

from __future__ import annotations

import asyncio
import hashlib
import importlib
import io
import math
from dataclasses import dataclass, field
from typing import Any, Final

from AnarchyBots.constants import Limits
from AnarchyBots.exceptions import ValidationError
from AnarchyBots.media._validate import positive_int
from AnarchyBots.media.errors import (
    MalformedMediaError,
    MediaProcessingError,
    MediaTooLargeError,
)
from AnarchyBots.media.sniff import (
    MIME_GIF,
    MIME_JPEG,
    MIME_PNG,
    MIME_WEBP,
    ImageInfo,
    probe_image,
)
from AnarchyBots.media.source import MediaPayload
from AnarchyBots.utils.optional import require

__all__ = [
    "DEFAULT_MAX_ATTEMPTS",
    "DEFAULT_MAX_DIMENSION",
    "DEFAULT_MAX_FRAMES",
    "DEFAULT_MAX_PIXELS",
    "DEFAULT_MAX_TOTAL_PIXELS",
    "FittedImage",
    "afit_image",
    "fit_image",
]

DEFAULT_MAX_DIMENSION: Final = 2048
DEFAULT_MAX_PIXELS: Final = 25_000_000
DEFAULT_MAX_FRAMES: Final = 100
DEFAULT_MAX_TOTAL_PIXELS: Final = 64_000_000
DEFAULT_MAX_ATTEMPTS: Final = 24

_SCALES: Final = (1.0, 0.85, 0.7, 0.55, 0.4, 0.3, 0.2)
_LOSSY_QUALITIES: Final = (88, 75, 60, 45)
_ALLOWED_FORMATS: Final = ("PNG", "JPEG", "WEBP", "GIF")
_MIME_TO_PIL: Final = {MIME_PNG: "PNG", MIME_JPEG: "JPEG", MIME_WEBP: "WEBP", MIME_GIF: "GIF"}
_TARGETS: Final = {
    "png": ("PNG", MIME_PNG),
    "image/png": ("PNG", MIME_PNG),
    "jpeg": ("JPEG", MIME_JPEG),
    "jpg": ("JPEG", MIME_JPEG),
    "image/jpeg": ("JPEG", MIME_JPEG),
    "webp": ("WEBP", MIME_WEBP),
    "image/webp": ("WEBP", MIME_WEBP),
}
_ALPHA_MODES: Final = frozenset({"RGBA", "LA", "PA", "La", "RGBa"})


@dataclass(frozen=True, slots=True)
class FittedImage:
    """Result of :func:`fit_image`.

    Attributes:
        data: Re-encoded, metadata-free image bytes (excluded from ``repr``).
        mime: MIME type of ``data``.
        width: Output pixel width.
        height: Output pixel height.
        frames: Number of frames in the output.
        scale: Linear scale of the output relative to the input header size (``1.0`` = unchanged).
    """

    data: bytes = field(repr=False)
    mime: str
    width: int
    height: int
    frames: int = 1
    scale: float = 1.0

    def to_payload(self) -> MediaPayload:
        """Convert to a :class:`~AnarchyBots.media.source.MediaPayload` ready for upload."""
        return MediaPayload(
            data=self.data,
            mime=self.mime,
            sha256=hashlib.sha256(self.data).hexdigest(),
            width=self.width,
            height=self.height,
            frames=self.frames,
        )


# ------------------------------------------------------------------------------------ helpers
def _resolve_target(target_format: str | None) -> tuple[str, str] | None:
    if target_format is None:
        return None
    resolved = _TARGETS.get(target_format.strip().lower())
    if resolved is None:
        msg = "must be one of: png, jpeg, webp (GIF output is not supported)"
        raise ValidationError(msg, field="target_format")
    return resolved


def _check_budget(info: ImageInfo, *, max_pixels: int, max_frames: int) -> None:
    if info.pixels > max_pixels:
        msg = (
            f"Image is {info.width}x{info.height} ({info.pixels} pixels); "
            f"the processing limit is {max_pixels} pixels per frame"
        )
        raise MediaTooLargeError(msg, size=info.pixels, limit=max_pixels)
    if info.frames > max_frames:
        msg = f"Image has {info.frames} frames; the processing limit is {max_frames}"
        raise MediaTooLargeError(msg, size=info.frames, limit=max_frames)


def _fit_box(width: int, height: int, max_dimension: int) -> tuple[int, int]:
    factor = min(1.0, max_dimension / max(width, height))
    return max(1, round(width * factor)), max(1, round(height * factor))


def _supports_animated_webp() -> bool:
    """Whether this Pillow can *encode* animated WebP.

    Probes for the animation encoder itself: the ``webp_anim`` feature flag exists in Pillow 10/11
    but was removed in later releases (animation is then always available with WebP).
    """
    try:
        webp = importlib.import_module("PIL._webp")
    except ImportError:
        return False
    return hasattr(webp, "WebPAnimEncoder")


def _clean(image: Any) -> Any:
    image.info = {}
    return image


def _flatten(image: Any) -> Any:
    """Return a metadata-free RGB/RGBA copy of ``image`` (alpha only if the source has any)."""
    has_alpha = image.mode in _ALPHA_MODES or "transparency" in image.info
    try:
        converted = image.convert("RGBA" if has_alpha else "RGB")
    except (ValueError, OSError) as exc:
        msg = f"Unsupported image mode for processing: {image.mode}"
        raise MediaProcessingError(msg) from exc
    return _clean(converted)


def _resize(image: Any, size: tuple[int, int], image_mod: Any) -> Any:
    if image.size == size:
        return image
    return _clean(image.resize(size, image_mod.Resampling.LANCZOS, reducing_gap=2.0))


def _encode_static(image: Any, pil_format: str, quality: int | None, image_mod: Any) -> bytes:
    buffer = io.BytesIO()
    save_image = image
    if pil_format == "JPEG" and image.mode == "RGBA":  # JPEG has no alpha: composite on white
        background = image_mod.new("RGB", image.size, (255, 255, 255))
        background.paste(image, mask=image.getchannel("A"))
        save_image = _clean(background)
    try:
        if pil_format == "PNG":
            save_image.save(buffer, "PNG", optimize=True)
        elif pil_format == "JPEG":
            save_image.save(buffer, "JPEG", quality=quality, optimize=True)
        else:
            save_image.save(buffer, "WEBP", quality=quality, method=4)
    except (OSError, ValueError, KeyError) as exc:
        msg = f"Could not encode image as {pil_format}"
        raise MediaProcessingError(msg) from exc
    return buffer.getvalue()


def _encode_animated(frames: list[Any], durations: list[int], loop: int, quality: int) -> bytes:
    buffer = io.BytesIO()
    try:
        frames[0].save(
            buffer,
            "WEBP",
            save_all=True,
            append_images=frames[1:],
            duration=durations,
            loop=loop,
            quality=quality,
            method=3,
        )
    except (OSError, ValueError, KeyError) as exc:
        msg = "Could not encode the animation as WebP"
        raise MediaProcessingError(msg) from exc
    return buffer.getvalue()


def _final(data: bytes, original: ImageInfo, *, max_bytes: int) -> FittedImage:
    """Re-probe our own output: it must be valid and within the byte budget."""
    if len(data) > max_bytes:  # pragma: no cover - guarded by the attempt loops
        raise MediaTooLargeError(
            "Encoded image exceeds the byte limit", size=len(data), limit=max_bytes
        )
    out = probe_image(data)
    scale = math.sqrt(out.pixels / original.pixels) if original.pixels else 1.0
    return FittedImage(data, out.mime, out.width, out.height, out.frames, round(scale, 4))


def _too_big(max_bytes: int) -> MediaTooLargeError:
    return MediaTooLargeError(
        f"Could not fit the image into {max_bytes} bytes within the allowed attempts",
        limit=max_bytes,
    )


def _fit_static(
    image: Any,
    *,
    plan: tuple[tuple[str, str], ...],
    box: tuple[int, int],
    max_bytes: int,
    max_attempts: int,
    image_mod: Any,
    original: ImageInfo,
) -> FittedImage:
    base = _resize(_flatten(image), box, image_mod)
    attempts = 0
    for scale in _SCALES:
        size = (max(1, round(box[0] * scale)), max(1, round(box[1] * scale)))
        candidate = _resize(base, size, image_mod)
        for pil_format, _mime in plan:
            qualities: tuple[int | None, ...] = (None,) if pil_format == "PNG" else _LOSSY_QUALITIES
            for quality in qualities:
                attempts += 1
                if attempts > max_attempts:
                    raise _too_big(max_bytes)
                data = _encode_static(candidate, pil_format, quality, image_mod)
                if len(data) <= max_bytes:
                    return _final(data, original, max_bytes=max_bytes)
    raise _too_big(max_bytes)


def _fit_animated(
    image: Any,
    n_frames: int,
    *,
    box: tuple[int, int],
    max_bytes: int,
    max_attempts: int,
    max_total_pixels: int,
    image_mod: Any,
    original: ImageInfo,
) -> FittedImage:
    width, height = box
    total = width * height * n_frames
    if total > max_total_pixels:
        factor = math.sqrt(max_total_pixels / total)
        width, height = max(1, int(width * factor)), max(1, int(height * factor))
    frames: list[Any] = []
    durations: list[int] = []
    loop = int(image.info.get("loop", 0) or 0)
    try:
        for index in range(n_frames):
            image.seek(index)
            durations.append(max(int(image.info.get("duration", 100) or 100), 1))
            frames.append(_resize(_flatten(image), (width, height), image_mod))
    except (EOFError, OSError, ValueError, SyntaxError) as exc:
        msg = "Could not decode all animation frames"
        raise MalformedMediaError(msg) from exc
    attempts = 0
    for scale in _SCALES:
        size = (max(1, round(width * scale)), max(1, round(height * scale)))
        scaled = [_resize(frame, size, image_mod) for frame in frames]
        for quality in _LOSSY_QUALITIES:
            attempts += 1
            if attempts > max_attempts:
                raise _too_big(max_bytes)
            data = _encode_animated(scaled, durations, loop, quality)
            if len(data) <= max_bytes:
                return _final(data, original, max_bytes=max_bytes)
    raise _too_big(max_bytes)


# ---------------------------------------------------------------------------------- public API
def fit_image(
    data: bytes | bytearray | memoryview,
    *,
    max_bytes: int = Limits.IMAGE_MAX_BYTES,
    max_dimension: int = DEFAULT_MAX_DIMENSION,
    target_format: str | None = None,
    max_pixels: int = DEFAULT_MAX_PIXELS,
    max_frames: int = DEFAULT_MAX_FRAMES,
    max_total_pixels: int = DEFAULT_MAX_TOTAL_PIXELS,
    max_attempts: int = DEFAULT_MAX_ATTEMPTS,
) -> FittedImage:
    """Re-encode ``data`` so it fits ``max_bytes`` (requires Pillow: ``AnarchyBots[media]``).

    Args:
        data: A PNG, JPEG, WebP or GIF image.
        max_bytes: Target size ceiling (default: the upstream 512 KB image limit).
        max_dimension: Longest side after processing (SDK default 2048; *not* an upstream value).
        target_format: ``"png"``, ``"jpeg"`` or ``"webp"`` (or the matching MIME type). When omitted
            the format family is kept (PNG may fall back to WebP if it cannot fit).
        max_pixels: Refuse inputs with more pixels per frame than this (checked before decoding).
        max_frames: Refuse animations with more frames than this (checked before decoding).
        max_total_pixels: Frame-memory budget for animations (frames are scaled down to fit).
        max_attempts: Hard cap on encode attempts.

    Returns:
        A :class:`FittedImage` with metadata stripped.

    Raises:
        MissingDependencyError: Pillow is not installed.
        UnsupportedMediaTypeError / MalformedMediaError: invalid input.
        MediaTooLargeError: over a pixel/frame limit, or impossible to fit in ``max_bytes``.
        MediaProcessingError: Pillow could not decode/encode the image.
        ValidationError: invalid arguments.
    """
    for name, value in (
        ("max_bytes", max_bytes),
        ("max_dimension", max_dimension),
        ("max_pixels", max_pixels),
        ("max_frames", max_frames),
        ("max_total_pixels", max_total_pixels),
        ("max_attempts", max_attempts),
    ):
        positive_int(name, value)
    target = _resolve_target(target_format)

    raw = data if isinstance(data, bytes) else bytes(data)
    info = probe_image(raw)  # raises Unsupported/Malformed; header facts only, no decode
    _check_budget(info, max_pixels=max_pixels, max_frames=max_frames)

    image_mod = require("PIL.Image", extra="media", package="Pillow")
    ops_mod = require("PIL.ImageOps", extra="media", package="Pillow")
    try:
        image = image_mod.open(io.BytesIO(raw), formats=_ALLOWED_FORMATS)
    except image_mod.DecompressionBombError as exc:
        msg = "Image exceeds the decompression-bomb limit"
        raise MediaTooLargeError(msg, limit=max_pixels) from exc
    except (OSError, ValueError, SyntaxError, EOFError) as exc:
        msg = "Pillow could not open the image"
        raise MalformedMediaError(msg) from exc

    with image:
        if image.format != _MIME_TO_PIL[info.mime]:
            msg = "Image content does not match its signature"
            raise MalformedMediaError(msg)
        if image.width * image.height > max_pixels:
            msg = "Decoded dimensions exceed the pixel limit"
            raise MediaTooLargeError(msg, size=image.width * image.height, limit=max_pixels)
        n_frames = int(getattr(image, "n_frames", 1))
        if n_frames > max_frames:
            msg = f"Image has {n_frames} frames; the processing limit is {max_frames}"
            raise MediaTooLargeError(msg, size=n_frames, limit=max_frames)
        box = _fit_box(image.width, image.height, max_dimension)

        if n_frames > 1:
            if target is not None and target[0] != "WEBP":
                msg = "animated images can only be encoded as webp"
                raise ValidationError(msg, field="target_format")
            if not _supports_animated_webp():
                msg = "This Pillow build has no animated WebP support"
                raise MediaProcessingError(msg)
            return _fit_animated(
                image,
                n_frames,
                box=box,
                max_bytes=max_bytes,
                max_attempts=max_attempts,
                max_total_pixels=max_total_pixels,
                image_mod=image_mod,
                original=info,
            )

        try:
            image.load()
            upright = ops_mod.exif_transpose(image)
        except (OSError, ValueError, SyntaxError, EOFError) as exc:
            msg = "Pillow could not decode the image"
            raise MalformedMediaError(msg) from exc
        if upright is None:  # pragma: no cover - only for the deprecated in-place API
            upright = image
        if upright.size != image.size:  # rotated by EXIF: recompute the box
            box = _fit_box(upright.width, upright.height, max_dimension)

        plan: tuple[tuple[str, str], ...]
        if target is not None:
            plan = (target,)
        elif info.mime in {MIME_PNG, MIME_GIF}:
            plan = (("PNG", MIME_PNG), ("WEBP", MIME_WEBP))
        elif info.mime == MIME_JPEG:
            plan = (("JPEG", MIME_JPEG),)
        else:
            plan = (("WEBP", MIME_WEBP),)
        return _fit_static(
            upright,
            plan=plan,
            box=box,
            max_bytes=max_bytes,
            max_attempts=max_attempts,
            image_mod=image_mod,
            original=info,
        )


async def afit_image(
    data: bytes | bytearray | memoryview,
    *,
    max_bytes: int = Limits.IMAGE_MAX_BYTES,
    max_dimension: int = DEFAULT_MAX_DIMENSION,
    target_format: str | None = None,
    max_pixels: int = DEFAULT_MAX_PIXELS,
    max_frames: int = DEFAULT_MAX_FRAMES,
    max_total_pixels: int = DEFAULT_MAX_TOTAL_PIXELS,
    max_attempts: int = DEFAULT_MAX_ATTEMPTS,
) -> FittedImage:
    """Async twin of :func:`fit_image`; the CPU-bound work runs in a worker thread."""
    return await asyncio.to_thread(
        fit_image,
        data,
        max_bytes=max_bytes,
        max_dimension=max_dimension,
        target_format=target_format,
        max_pixels=max_pixels,
        max_frames=max_frames,
        max_total_pixels=max_total_pixels,
        max_attempts=max_attempts,
    )
