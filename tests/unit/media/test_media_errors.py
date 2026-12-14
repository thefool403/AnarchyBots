"""The media error classes: hierarchy and attributes."""

from __future__ import annotations

import pytest

import AnarchyBots.media.errors as media_errors
from AnarchyBots.exceptions import AnarchyError, MediaError
from AnarchyBots.media import MediaTooLargeError

ALL = [
    media_errors.MalformedMediaError,
    media_errors.MediaProcessingError,
    media_errors.MediaSourceError,
    media_errors.MediaTooLargeError,
    media_errors.UnsupportedMediaTypeError,
    media_errors.UntrustedMediaUrlError,
]


def test_every_exported_error_is_listed() -> None:
    assert sorted(media_errors.__all__) == sorted(cls.__name__ for cls in ALL)


@pytest.mark.parametrize("cls", ALL)
def test_hierarchy(cls: type[MediaError]) -> None:
    error = cls("boom")
    assert isinstance(error, MediaError)
    assert isinstance(error, AnarchyError)
    assert str(error) == "boom"


def test_too_large_attributes() -> None:
    error = MediaTooLargeError("big", size=10, limit=5)
    assert (error.size, error.limit) == (10, 5)
    default = MediaTooLargeError("big")
    assert (default.size, default.limit) == (None, None)


def test_messages_are_secret_redacted() -> None:
    error = media_errors.MediaSourceError(
        "failed with Authorization: Bot anb_secret_token_value_123"
    )
    assert "anb_secret_token_value_123" not in str(error)
