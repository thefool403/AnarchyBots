"""Storage protocols.

Calling convention (same as ``rate_limits``): every operation exists twice on the *same* object —
the primary, unsuffixed **coroutine** (``await store.get(bot_id)``) and a blocking twin with a
``_sync`` suffix (``store.get_sync(bot_id)``) for the synchronous client and for threads. Both
flavours act on the same state and are individually atomic.

Rules shared by all stores:

* ``bot_id`` is the **verified** bot id (UUID from ``GET /me`` or from a verified webhook body).
  Every key/row is namespaced by it; one bot can never read or modify another bot's data.
* Nothing here stores chat content or personal data by default: only ids, cursors, leases and
  tiny runtime flags. The one exception is :class:`EventQueue`, an *opt-in* transient buffer for
  webhook receivers whose items are deleted on ``ack`` and expire after a retention period.
* All delivery guarantees are **at-least-once**; nothing claims exactly-once.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Protocol, runtime_checkable

if TYPE_CHECKING:
    from collections.abc import Sequence

__all__ = [
    "CursorStore",
    "DedupStore",
    "EventQueue",
    "MessageContentPurger",
    "QueuedEvent",
    "RuntimeStateStore",
]


@runtime_checkable
class CursorStore(Protocol):
    """Persists the ``GET /events`` cursor of one bot (a short opaque string such as ``"17"``)."""

    async def get(self, bot_id: str) -> str | None:
        """Return the stored cursor, or ``None`` when nothing was stored yet."""
        ...

    async def set(self, bot_id: str, cursor: str) -> None:
        """Store ``cursor`` (call it only *after* the page was durably accepted/handled)."""
        ...

    async def delete(self, bot_id: str) -> None:
        """Forget the cursor (e.g. after ``invalid_cursor``); a no-op when absent."""
        ...

    def get_sync(self, bot_id: str) -> str | None:
        """Blocking twin of :meth:`get`."""
        ...

    def set_sync(self, bot_id: str, cursor: str) -> None:
        """Blocking twin of :meth:`set`."""
        ...

    def delete_sync(self, bot_id: str) -> None:
        """Blocking twin of :meth:`delete`."""
        ...


@runtime_checkable
class DedupStore(Protocol):
    """Remembers processed ``eventId`` values (de-duplicate on the id of the *verified body*)."""

    async def seen(self, bot_id: str, event_id: str, *, ttl: float | None = None) -> bool:
        """Atomically check-and-mark ``event_id``.

        Returns ``True`` when it was **already** marked (a duplicate: skip it) and ``False`` the
        first time (it is now marked). Concurrent callers racing on the same id see exactly one
        ``False``. ``ttl`` (seconds) overrides the store default.
        """
        ...

    async def forget(self, bot_id: str, event_id: str) -> None:
        """Un-mark an id so a redelivery is processed again (use after a *failed* handling)."""
        ...

    async def clear(self, bot_id: str) -> None:
        """Drop every mark of one bot."""
        ...

    def seen_sync(self, bot_id: str, event_id: str, *, ttl: float | None = None) -> bool:
        """Blocking twin of :meth:`seen`."""
        ...

    def forget_sync(self, bot_id: str, event_id: str) -> None:
        """Blocking twin of :meth:`forget`."""
        ...

    def clear_sync(self, bot_id: str) -> None:
        """Blocking twin of :meth:`clear`."""
        ...


@runtime_checkable
class RuntimeStateStore(Protocol):
    """Tiny per-bot key/value state plus an owner-token **lease** primitive.

    Leases keep two workers from polling the same bot at once: the holder renews before the TTL
    runs out; a crashed holder simply stops renewing and the lease frees itself.
    """

    async def get(self, bot_id: str, key: str) -> str | None:
        """Return the value of ``key`` (``None`` if absent or expired)."""
        ...

    async def set(self, bot_id: str, key: str, value: str, *, ttl: float | None = None) -> None:
        """Set ``key``; ``ttl`` seconds makes it expire (``None`` = never)."""
        ...

    async def delete(self, bot_id: str, key: str) -> None:
        """Delete ``key`` (no-op when absent)."""
        ...

    async def acquire_lease(self, bot_id: str, name: str, *, owner: str, ttl: float) -> bool:
        """Take the lease ``name`` if it is free, expired or already held by ``owner``.

        Returns ``True`` when ``owner`` now holds it (the TTL restarts), ``False`` if another
        owner holds it.
        """
        ...

    async def renew_lease(self, bot_id: str, name: str, *, owner: str, ttl: float) -> bool:
        """Extend the lease only if ``owner`` still holds it (``False`` = it was lost)."""
        ...

    async def release_lease(self, bot_id: str, name: str, *, owner: str) -> bool:
        """Release the lease only if ``owner`` holds it; returns whether it was released."""
        ...

    async def lease_owner(self, bot_id: str, name: str) -> str | None:
        """Return the current (unexpired) owner token, if any."""
        ...

    def get_sync(self, bot_id: str, key: str) -> str | None:
        """Blocking twin of :meth:`get`."""
        ...

    def set_sync(self, bot_id: str, key: str, value: str, *, ttl: float | None = None) -> None:
        """Blocking twin of :meth:`set`."""
        ...

    def delete_sync(self, bot_id: str, key: str) -> None:
        """Blocking twin of :meth:`delete`."""
        ...

    def acquire_lease_sync(self, bot_id: str, name: str, *, owner: str, ttl: float) -> bool:
        """Blocking twin of :meth:`acquire_lease`."""
        ...

    def renew_lease_sync(self, bot_id: str, name: str, *, owner: str, ttl: float) -> bool:
        """Blocking twin of :meth:`renew_lease`."""
        ...

    def release_lease_sync(self, bot_id: str, name: str, *, owner: str) -> bool:
        """Blocking twin of :meth:`release_lease`."""
        ...

    def lease_owner_sync(self, bot_id: str, name: str) -> str | None:
        """Blocking twin of :meth:`lease_owner`."""
        ...


@dataclass(frozen=True, slots=True)
class QueuedEvent:
    """One item handed out by :meth:`EventQueue.get`.

    ``receipt`` is the opaque handle to pass to ``ack``/``nack``. ``payload`` is the verified
    event JSON exactly as it was enqueued. ``attempts`` counts how often it was handed out
    (>1 means an earlier consumer did not ack in time: at-least-once).
    """

    receipt: str
    bot_id: str
    payload: bytes
    enqueued_at: float
    attempts: int


@runtime_checkable
class EventQueue(Protocol):
    """Durable hand-off between a webhook receiver and its slow workers.

    ``put`` **must raise** (never silently drop) when the event could not be stored, so the HTTP
    layer can refuse to acknowledge the delivery. Items are at-least-once: ``get`` hides an item
    for ``visibility_timeout`` seconds; an item that is not ``ack``-ed becomes visible again.
    """

    async def put(self, bot_id: str, payload: bytes | str) -> str:
        """Durably enqueue ``payload`` and return its receipt; raises :class:`StorageError`."""
        ...

    async def get(
        self, bot_id: str, *, limit: int = 10, visibility_timeout: float = 30.0
    ) -> list[QueuedEvent]:
        """Lease up to ``limit`` oldest visible items of ``bot_id`` (never another bot's)."""
        ...

    async def ack(self, bot_id: str, receipts: Sequence[str]) -> int:
        """Delete handled items; returns how many existed (unknown receipts are ignored)."""
        ...

    async def nack(self, bot_id: str, receipts: Sequence[str]) -> int:
        """Make items visible again immediately (the handler gave up); returns how many."""
        ...

    async def size(self, bot_id: str) -> int:
        """Number of stored (visible + in-flight, unexpired) items for ``bot_id``."""
        ...

    def put_sync(self, bot_id: str, payload: bytes | str) -> str:
        """Blocking twin of :meth:`put`."""
        ...

    def get_sync(
        self, bot_id: str, *, limit: int = 10, visibility_timeout: float = 30.0
    ) -> list[QueuedEvent]:
        """Blocking twin of :meth:`get`."""
        ...

    def ack_sync(self, bot_id: str, receipts: Sequence[str]) -> int:
        """Blocking twin of :meth:`ack`."""
        ...

    def nack_sync(self, bot_id: str, receipts: Sequence[str]) -> int:
        """Blocking twin of :meth:`nack`."""
        ...

    def size_sync(self, bot_id: str) -> int:
        """Blocking twin of :meth:`size`."""
        ...


@runtime_checkable
class MessageContentPurger(Protocol):
    """Hook for applications that keep their own copy of chat content.

    The SDK stores no chat content by default. When a ``message.deleted`` event arrives, the
    dispatcher calls every registered purger so the application can delete what it kept
    ("what you already received is yours: when ``message.deleted`` arrives, delete your copy").
    """

    async def purge(self, bot_id: str, thread_id: str, message_id: str) -> None:
        """Delete every stored copy of one message."""
        ...

    def purge_sync(self, bot_id: str, thread_id: str, message_id: str) -> None:
        """Blocking twin of :meth:`purge`."""
        ...
