"""Secure, optional-dependency-friendly media handling.

Importing this package never imports Pillow; :mod:`AnarchyBot.media.process` imports it lazily and
raises :class:`~AnarchyBot.exceptions.MissingDependencyError` (``pip install
"anarchy-bot-sdk[media]"``) only when image *processing* is actually requested.

* :func:`read_media_source` / :func:`aread_media_source` - bounded, validated reads (bytes, paths,
  streams).
* :func:`sniff_image_type` / :func:`probe_image` - signature and header checks, no decoding.
* :func:`fit_image` / :func:`afit_image` - optional Pillow resizing/conversion with bomb protection.
* :class:`MediaCache` - per-bot sha256 -> uploaded URL cache.
* :class:`MediaUrlGuard` - only URLs returned by ``POST /media`` (or explicitly trusted) may be
  sent.
"""

from __future__ import annotations

from AnarchyBot.media.cache import MediaCache, MediaCacheStats
from AnarchyBot.media.errors import (
    MalformedMediaError,
    MediaProcessingError,
    MediaSourceError,
    MediaTooLargeError,
    UnsupportedMediaTypeError,
    UntrustedMediaUrlError,
)
from AnarchyBot.media.process import FittedImage, afit_image, fit_image
from AnarchyBot.media.sniff import (
    MIME_GIF,
    MIME_JPEG,
    MIME_PNG,
    MIME_WEBP,
    SUPPORTED_MIME_TYPES,
    ImageInfo,
    probe_image,
    sniff_image_type,
)
from AnarchyBot.media.source import (
    MediaPayload,
    MediaSource,
    aread_media_source,
    read_media_source,
    validate_path_string,
)
from AnarchyBot.media.urls import MediaUrlGuard, canonical_media_url

__all__ = [
    "MIME_GIF",
    "MIME_JPEG",
    "MIME_PNG",
    "MIME_WEBP",
    "SUPPORTED_MIME_TYPES",
    "FittedImage",
    "ImageInfo",
    "MalformedMediaError",
    "MediaCache",
    "MediaCacheStats",
    "MediaPayload",
    "MediaProcessingError",
    "MediaSource",
    "MediaSourceError",
    "MediaTooLargeError",
    "MediaUrlGuard",
    "UnsupportedMediaTypeError",
    "UntrustedMediaUrlError",
    "afit_image",
    "aread_media_source",
    "canonical_media_url",
    "fit_image",
    "probe_image",
    "read_media_source",
    "sniff_image_type",
    "validate_path_string",
]
