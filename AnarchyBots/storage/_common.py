"""Internal helpers shared by the storage backends."""

from __future__ import annotations

import threading

from AnarchyBots.storage.errors import StorageClosedError

__all__ = ["Lifecycle"]


class Lifecycle:
    """A tiny shared "closed" flag so every store of one :class:`Storage` fails the same way."""

    __slots__ = ("_closed", "_lock")

    def __init__(self) -> None:
        self._closed = False
        self._lock = threading.Lock()

    @property
    def closed(self) -> bool:
        return self._closed

    def check(self) -> None:
        """Raise :class:`StorageClosedError` if the storage was closed."""
        if self._closed:
            raise StorageClosedError("storage is closed")

    def close(self) -> bool:
        """Mark closed; returns ``True`` only for the call that actually closed it."""
        with self._lock:
            if self._closed:
                return False
            self._closed = True
            return True
