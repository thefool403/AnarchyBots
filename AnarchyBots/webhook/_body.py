"""Streaming request-body size guards used by the framework integrations.

A ``Content-Length`` header can lie (or be absent with chunked encoding), so the limit is enforced
**while reading**: at most ``limit + 1`` bytes are ever buffered, and reading stops as soon as the
limit is exceeded.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Final

from AnarchyBots.exceptions import WebhookVerificationError
from AnarchyBots.webhook._headers import HeaderInput, collect_headers

if TYPE_CHECKING:
    from collections.abc import AsyncIterable
    from typing import Protocol

    class _Readable(Protocol):
        def read(self, size: int = ..., /) -> bytes: ...


__all__ = ["declared_length", "read_limited", "read_limited_async"]

_CHUNK: Final = 65_536
_CL: Final = frozenset({"content-length"})


def declared_length(headers: HeaderInput) -> int | None:
    """Parse ``Content-Length`` strictly (ASCII digits only, sent once); ``None`` otherwise."""
    values = collect_headers(headers, _CL).get("content-length")
    if not values or len(values) != 1:
        return None
    value = values[0]
    if not value.isascii() or not value.isdigit() or len(value) > 12:
        return None
    return int(value)


def _too_large() -> WebhookVerificationError:
    return WebhookVerificationError(reason="body_too_large")


async def read_limited_async(chunks: AsyncIterable[bytes], limit: int) -> bytes:
    """Collect an async byte stream, raising ``body_too_large`` once it exceeds ``limit``."""
    buffer = bytearray()
    async for chunk in chunks:
        buffer += chunk
        if len(buffer) > limit:
            raise _too_large()
    return bytes(buffer)


def read_limited(stream: _Readable, limit: int) -> bytes:
    """Read a blocking binary stream to EOF, raising ``body_too_large`` above ``limit`` bytes."""
    buffer = bytearray()
    while True:
        chunk = stream.read(min(_CHUNK, limit + 1 - len(buffer)))
        if not chunk:
            return bytes(buffer)
        buffer += chunk
        if len(buffer) > limit:
            raise _too_large()
