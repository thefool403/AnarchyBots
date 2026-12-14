"""Storage-specific exceptions (all derive from :class:`AnarchyBots.exceptions.AnarchyError`)."""

from __future__ import annotations

from AnarchyBots.exceptions import AnarchyError

__all__ = [
    "QueueFullError",
    "StorageClosedError",
    "StorageError",
    "StorageUnavailableError",
]


class StorageError(AnarchyError):
    """A storage operation failed. The original backend exception is chained as ``__cause__``."""


class StorageUnavailableError(StorageError):
    """The backend could not be reached or rejected the operation (disk, locking, network)."""


class StorageClosedError(StorageError):
    """The storage was used after :meth:`Storage.close` / :meth:`Storage.aclose`."""


class QueueFullError(StorageError):
    """:meth:`EventQueue.put` refused an item because the per-bot queue is full.

    Raised instead of dropping, so a webhook receiver can answer with a non-2xx status and let
    the upstream retry (never acknowledge a delivery that was not durably accepted).
    """
