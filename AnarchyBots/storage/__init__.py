"""Storage abstractions: cursors, event de-duplication, runtime state/leases and a durable queue.

Every store exists in three backends (memory, SQLite, Redis) and every operation has an ``async``
form and a blocking ``*_sync`` twin (see :mod:`AnarchyBots.storage.protocols`). All data is
namespaced by the **verified bot id**; the SDK persists no chat content by default.

``MemoryStorage`` and ``SqliteStorage`` need no extra dependency. ``RedisStorage`` is imported
lazily (``pip install "AnarchyBots[redis]"``).
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from AnarchyBots.storage.bundle import Storage, new_owner_token
from AnarchyBots.storage.errors import (
    QueueFullError,
    StorageClosedError,
    StorageError,
    StorageUnavailableError,
)
from AnarchyBots.storage.factory import create_storage
from AnarchyBots.storage.memory import MemoryStorage
from AnarchyBots.storage.protocols import (
    CursorStore,
    DedupStore,
    EventQueue,
    MessageContentPurger,
    QueuedEvent,
    RuntimeStateStore,
)
from AnarchyBots.storage.sqlite import SqliteStorage

if TYPE_CHECKING:
    from AnarchyBots.storage.redis import RedisStorage

__all__ = [
    "CursorStore",
    "DedupStore",
    "EventQueue",
    "MemoryStorage",
    "MessageContentPurger",
    "QueueFullError",
    "QueuedEvent",
    "RedisStorage",
    "RuntimeStateStore",
    "SqliteStorage",
    "Storage",
    "StorageClosedError",
    "StorageError",
    "StorageUnavailableError",
    "create_storage",
    "new_owner_token",
]


def __getattr__(name: str) -> Any:
    """Lazily expose :class:`RedisStorage` so ``import AnarchyBots.storage`` never needs redis."""
    if name == "RedisStorage":
        from AnarchyBots.storage.redis import RedisStorage

        return RedisStorage
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
