"""Errors raised by the media subsystem.

Every class derives from :class:`AnarchyBots.exceptions.MediaError`, so an application can catch
``MediaError`` to handle *all* local media problems (and, because the API-level image causes such as
``invalid_image`` also derive from it, remote ones too).

None of these messages ever contain image bytes or full file-system paths (only the file *name*).
"""

from __future__ import annotations

from AnarchyBots.exceptions import MediaError

__all__ = [
    "MalformedMediaError",
    "MediaProcessingError",
    "MediaSourceError",
    "MediaTooLargeError",
    "UnsupportedMediaTypeError",
    "UntrustedMediaUrlError",
]


class MediaSourceError(MediaError):
    """The media *source* is unusable or unsafe (missing file, URL, device, outside
    ``base_dir``…)."""


class MediaTooLargeError(MediaError):
    """The image is larger than a limit (bytes, pixels, frames, or cannot be shrunk enough).

    Attributes:
        size: The measured size, or ``None`` when reading stopped at ``limit + 1`` bytes.
        limit: The limit that was exceeded.
    """

    size: int | None
    limit: int | None

    def __init__(self, message: str, *, size: int | None = None, limit: int | None = None) -> None:
        super().__init__(message)
        self.size = size
        self.limit = limit


class UnsupportedMediaTypeError(MediaError):
    """The bytes are not a PNG, JPEG, WebP or GIF image (the only formats upstream accepts)."""


class MalformedMediaError(MediaError):
    """The bytes start like a supported image but are truncated or structurally invalid."""


class MediaProcessingError(MediaError):
    """Optional Pillow-based processing failed (cannot decode, unsupported mode, no encoder…)."""


class UntrustedMediaUrlError(MediaError):
    """An image URL was not returned by ``POST /media`` and has not been explicitly trusted.

    The SDK never forwards arbitrary (for example chat-supplied) URLs as Anarchy media references.
    """
