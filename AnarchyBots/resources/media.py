"""``bot.media``: upload images for chat messages (``POST /media``).

Upstream: https://api.anarchyapps.org/developers/bots#mensajes ("Photos and embeds"). The request body is the
**raw image bytes** (PNG, JPEG, WebP or GIF up to 512 KB) - never multipart and never a URL: the server fetches
nothing from outside. The answer's ``media.url`` is an address on the Anarchy server and is the **only** kind of
URL that works as a message ``image`` or ``embed.image``.

Local checks before any byte leaves the process: real size (reads at most 512 KB + 1 byte), image signature
(the MIME type is sniffed from the bytes, a file extension or caller claim is never trusted), structure. A
``str`` that looks like a URL is refused: the SDK never fetches URLs.

``Content-Type`` of the raw upload: see :data:`AnarchyBots.resources._context.DEFAULT_UPLOAD_CONTENT_TYPE_MODE`.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from AnarchyBots.resources import _ops
from AnarchyBots.resources.base import AsyncResource, SyncResource

if TYPE_CHECKING:
    from AnarchyBots.media import MediaCache, MediaSource, MediaUrlGuard
    from AnarchyBots.models import MediaUpload

__all__ = ["AsyncMediaResource", "MediaResource"]


class AsyncMediaResource(AsyncResource):
    """Asynchronous ``bot.media``."""

    async def upload(self, source: MediaSource, *, use_cache: bool = True) -> MediaUpload:
        """Upload an image and return its server URL (``MediaUpload.url``).

        ``source``: ``bytes`` / ``bytearray`` / ``memoryview``, a ``pathlib.Path`` or ``str`` file path, or an
        open binary file. With a media cache configured on the client (``media_cache=...``), uploading the same
        bytes again returns the cached URL without a request (``use_cache=False`` forces an upload).

        Raises:
            MediaTooLargeError: more than 512 KB. UnsupportedMediaTypeError / MalformedMediaError: not a valid
                PNG/JPEG/WebP/GIF. MediaSourceError: unusable path/stream (URLs are refused).
            PayloadTooLargeError / InvalidImageError / ImageBusyError: the server refused it.
        """
        return await self._run(_ops.upload_media_flow(self._ctx, source, use_cache=use_cache))

    def trust_url(self, url: str) -> str:
        """Explicitly allow a URL you obtained from a source you trust (e.g. you stored an earlier upload's
        URL in your database) to be used as ``image`` / ``embed.image``. Upstream still rejects foreign hosts."""
        return self._ctx.media_guard.trust(url)

    def is_trusted(self, url: str) -> bool:
        """Whether ``url`` may currently be used as ``image`` / ``embed.image``."""
        return self._ctx.media_guard.is_trusted(url)

    @property
    def guard(self) -> MediaUrlGuard:
        """The per-client allow-list of sendable image URLs."""
        return self._ctx.media_guard

    @property
    def cache(self) -> MediaCache | None:
        """The per-client upload cache (``None`` unless configured). ``cache.invalidate(...)`` / ``clear()``."""
        return self._ctx.media_cache


class MediaResource(SyncResource):
    """Synchronous ``bot.media``."""

    def upload(self, source: MediaSource, *, use_cache: bool = True) -> MediaUpload:
        """Upload an image and return its server URL. See the async twin for the full contract."""
        return self._run(_ops.upload_media_flow(self._ctx, source, use_cache=use_cache))

    def trust_url(self, url: str) -> str:
        """Explicitly allow a URL from a source you trust to be used as ``image`` / ``embed.image``."""
        return self._ctx.media_guard.trust(url)

    def is_trusted(self, url: str) -> bool:
        """Whether ``url`` may currently be used as ``image`` / ``embed.image``."""
        return self._ctx.media_guard.is_trusted(url)

    @property
    def guard(self) -> MediaUrlGuard:
        """The per-client allow-list of sendable image URLs."""
        return self._ctx.media_guard

    @property
    def cache(self) -> MediaCache | None:
        """The per-client upload cache (``None`` unless configured)."""
        return self._ctx.media_cache
