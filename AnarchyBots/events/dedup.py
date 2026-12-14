"""Event de-duplication (at-least-once delivery needs it; it is *not* exactly-once).

Upstream can deliver one event more than once (webhook retries, a poll repeated after a
restart). The only safe identity is the ``eventId`` of the **verified / parsed body**: never an
``X-Anarchy-Bot-Event-Id`` header (those are outside the signature) and never anything the
route says.

Two interchangeable implementations of the :class:`Deduplicator` protocol:

* :class:`EventDeduplicator` - in-memory, bounded (capacity + TTL), thread-safe, per bot instance.
* :class:`StoreDeduplicator` - adapter over a durable
  :class:`~AnarchyBots.storage.protocols.DedupStore`
  (SQLite/Redis); keys are namespaced by the verified bot id by the store itself.

An event without an id (``""``) cannot be de-duplicated: it is reported as *not* a duplicate and
never marked (collapsing all id-less events into one would silently drop data).
"""

from __future__ import annotations

import threading
from collections import OrderedDict
from typing import TYPE_CHECKING, Final, Protocol, runtime_checkable

from AnarchyBots.utils.clock import Clock, SystemClock

if TYPE_CHECKING:
    from AnarchyBots.storage.protocols import DedupStore

__all__ = [
    "DEFAULT_DEDUP_CAPACITY",
    "DEFAULT_DEDUP_TTL",
    "Deduplicator",
    "EventDeduplicator",
    "StoreDeduplicator",
]

DEFAULT_DEDUP_CAPACITY: Final = 10_000
DEFAULT_DEDUP_TTL: Final = 86_400.0
_MAX_ID_LEN: Final = 256


@runtime_checkable
class Deduplicator(Protocol):
    """Atomic check-and-mark over event ids."""

    async def is_duplicate(self, event_id: str) -> bool:
        """Return ``True`` if ``event_id`` was seen already; else mark it and return ``False``."""
        ...

    async def forget(self, event_id: str) -> None:
        """Un-mark ``event_id`` so a redelivery is processed again (after a failed handling)."""
        ...


class EventDeduplicator:
    """A bounded, time-limited, thread-safe memory of seen event ids.

    Entries expire ``ttl`` seconds after they were *first* seen (the upstream queue keeps events
    24 h, so that is the default) and the oldest entries are evicted when ``capacity`` is exceeded,
    so memory use is bounded no matter how many distinct ids arrive. Eviction means a very old
    duplicate could be processed again — that is the documented trade-off of a bounded memory;
    use :class:`StoreDeduplicator` when you need a durable one.
    """

    def __init__(
        self,
        capacity: int = DEFAULT_DEDUP_CAPACITY,
        ttl: float = DEFAULT_DEDUP_TTL,
        *,
        clock: Clock | None = None,
    ) -> None:
        if capacity < 1:
            raise ValueError("capacity must be >= 1")
        if ttl <= 0:
            raise ValueError("ttl must be > 0")
        self._capacity = capacity
        self._ttl = ttl
        self._clock: Clock = clock if clock is not None else SystemClock()
        self._seen: OrderedDict[str, float] = (
            OrderedDict()
        )  # id -> expiry (monotonic), oldest first
        self._lock = threading.Lock()
        self.evictions = 0

    @property
    def capacity(self) -> int:
        """Maximum number of remembered ids."""
        return self._capacity

    def __len__(self) -> int:
        with self._lock:
            self._expire(self._clock.monotonic())
            return len(self._seen)

    def __contains__(self, event_id: object) -> bool:
        if not isinstance(event_id, str):
            return False
        with self._lock:
            self._expire(self._clock.monotonic())
            return event_id in self._seen

    def _expire(self, now: float) -> None:
        # Insertion order == expiry order (one TTL for all), so expired ids are always at the front.
        seen = self._seen
        while seen:
            oldest = next(iter(seen))
            if seen[oldest] > now:
                break
            del seen[oldest]

    def check_and_mark(self, event_id: str) -> bool:
        """Atomically test-and-set. ``True`` means *duplicate*. Thread-safe; non-blocking."""
        if not event_id or len(event_id) > _MAX_ID_LEN:
            return False
        with self._lock:
            now = self._clock.monotonic()
            self._expire(now)
            if event_id in self._seen:
                return True
            self._seen[event_id] = now + self._ttl
            while len(self._seen) > self._capacity:
                self._seen.popitem(last=False)
                self.evictions += 1
            return False

    def forget_sync(self, event_id: str) -> None:
        """Remove one id (no-op when absent)."""
        with self._lock:
            self._seen.pop(event_id, None)

    def clear(self) -> None:
        """Forget everything."""
        with self._lock:
            self._seen.clear()

    async def is_duplicate(self, event_id: str) -> bool:
        """Async view of :meth:`check_and_mark` (it never blocks the loop)."""
        return self.check_and_mark(event_id)

    async def forget(self, event_id: str) -> None:
        """Async view of :meth:`forget_sync`."""
        self.forget_sync(event_id)


class StoreDeduplicator:
    """A :class:`Deduplicator` backed by a durable, per-bot-namespaced :class:`DedupStore`."""

    def __init__(self, store: DedupStore, bot_id: str, *, ttl: float | None = None) -> None:
        self._store = store
        self._bot_id = bot_id
        self._ttl = ttl

    async def is_duplicate(self, event_id: str) -> bool:
        if not event_id or len(event_id) > _MAX_ID_LEN:
            return False
        return await self._store.seen(self._bot_id, event_id, ttl=self._ttl)

    async def forget(self, event_id: str) -> None:
        if event_id:
            await self._store.forget(self._bot_id, event_id)
