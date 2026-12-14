"""``POST /media`` result."""

from __future__ import annotations

from AnarchyBots.models._base import ResponseModel

__all__ = ["MediaUpload"]


class MediaUpload(ResponseModel):
    """An uploaded image: ``url`` is an address on the Anarchy server.

    Only URLs obtained this way may be used as ``image`` of a message or ``embed.image`` (upstream
    answers ``invalid_image`` for any other host). The SDK never fetches or forwards arbitrary URLs.
    """

    url: str

    def __str__(self) -> str:
        return self.url
