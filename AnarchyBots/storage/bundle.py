"""The :class:`Storage` bundle: the four stores of one backend plus lifecycle."""

from __future__ import annotations

import secrets
from typing import TYPE_CHECKING, Final, Self

if TYPE_CHECKING:
    from types import TracebackType

    from AnarchyBots.storage.protocols import (
        CursorStore,
        DedupStore,
        EventQueue,
        RuntimeStateStore,
    )

__all__ = [
    "DEFAULT_DEDUP_CAPACITY",
    "DEFAULT_DEDUP_TTL",
    "DEFAULT_QUEUE_MAX_ITEMS",
    "DEFAULT_QUEUE_PAYLOAD_BYTES",
    "DEFAULT_QUEUE_RETENTION",
    "Storage",
    "new_owner_token",
]

DEFAULT_DEDUP_TTL: Final = 86_400.0
DEFAULT_DEDUP_CAPACITY: Final = 10_000
DEFAULT_QUEUE_MAX_ITEMS: Final = 10_000
DEFAULT_QUEUE_PAYLOAD_BYTES: Final = 262_144
DEFAULT_QUEUE_RETENTION: Final = 86_400.0


def new_owner_token() -> str:
    """A fresh random lease-owner token (32 hex chars). Use one per worker/process."""
    return secrets.token_hex(16)


class Storage:
    """A backend's stores, addressed as ``storage.cursors`` / ``.dedup`` / ``.state`` / ``.queue``.

    Subclasses (``MemoryStorage``, ``SqliteStorage``, ``RedisStorage``) fill in the attributes.
    Use as a (sync or async) context manager, or call :meth:`close` / :meth:`aclose`.
    Two instances never share state unless the external resource (file, Redis database) is
    shared on purpose.
    """

    backend: str = "abstract"
    cursors: CursorStore
    dedup: DedupStore
    state: RuntimeStateStore
    queue: EventQueue

    def close(self) -> None:
        """Release resources (blocking). Idempotent."""

    async def aclose(self) -> None:
        """Release resources (async). Idempotent. Default delegates to :meth:`close`."""
        self.close()

    def __enter__(self) -> Self:
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        self.close()

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        await self.aclose()

    def __repr__(self) -> str:
        return f"<{type(self).__name__} backend={self.backend!r}>"
