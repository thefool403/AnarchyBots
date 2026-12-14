"""In-memory storage: process-local, thread-safe and asyncio-safe.

Intended for development, tests, single-process bots and as the reference implementation of the
protocols. State is lost on restart (use :class:`SqliteStorage` / :class:`RedisStorage` for
restart recovery). Every collection is bounded: dedup by per-bot capacity + TTL, the queue by
``max_items`` + retention, so memory use is predictable.

All operations are short, non-blocking critical sections guarded by a ``threading.Lock``; the
``async`` flavours run them inline (no thread hop, no awaits inside a critical section), which
is atomic with respect to other coroutines and to other threads.
"""

from __future__ import annotations

import heapq
import threading
from collections import OrderedDict
from dataclasses import dataclass
from typing import TYPE_CHECKING

from AnarchyBots.storage._common import Lifecycle
from AnarchyBots.storage._validate import (
    validate_bot_id,
    validate_cursor,
    validate_event_id,
    validate_limit,
    validate_name,
    validate_owner,
    validate_payload,
    validate_receipts,
    validate_required_ttl,
    validate_state_value,
    validate_ttl,
)
from AnarchyBots.storage.bundle import (
    DEFAULT_DEDUP_CAPACITY,
    DEFAULT_DEDUP_TTL,
    DEFAULT_QUEUE_MAX_ITEMS,
    DEFAULT_QUEUE_PAYLOAD_BYTES,
    DEFAULT_QUEUE_RETENTION,
    Storage,
)
from AnarchyBots.storage.errors import QueueFullError
from AnarchyBots.storage.protocols import QueuedEvent
from AnarchyBots.utils.clock import Clock, SystemClock

if TYPE_CHECKING:
    from collections.abc import Sequence

__all__ = [
    "MemoryCursorStore",
    "MemoryDedupStore",
    "MemoryEventQueue",
    "MemoryStateStore",
    "MemoryStorage",
]

_SWEEP_THRESHOLD = 256


class MemoryCursorStore:
    """Events cursors held in a dict, one entry per bot."""

    def __init__(self, lifecycle: Lifecycle | None = None) -> None:
        self._life = lifecycle or Lifecycle()
        self._lock = threading.Lock()
        self._data: dict[str, str] = {}

    def get_sync(self, bot_id: str) -> str | None:
        self._life.check()
        validate_bot_id(bot_id)
        with self._lock:
            return self._data.get(bot_id)

    def set_sync(self, bot_id: str, cursor: str) -> None:
        self._life.check()
        validate_bot_id(bot_id)
        validate_cursor(cursor)
        with self._lock:
            self._data[bot_id] = cursor

    def delete_sync(self, bot_id: str) -> None:
        self._life.check()
        validate_bot_id(bot_id)
        with self._lock:
            self._data.pop(bot_id, None)

    async def get(self, bot_id: str) -> str | None:
        return self.get_sync(bot_id)

    async def set(self, bot_id: str, cursor: str) -> None:
        self.set_sync(bot_id, cursor)

    async def delete(self, bot_id: str) -> None:
        self.delete_sync(bot_id)

    def clear_all(self) -> None:
        """Drop every cursor of every bot (used by :meth:`MemoryStorage.close`)."""
        with self._lock:
            self._data.clear()


class MemoryDedupStore:
    """Bounded, TTL-based set of seen event ids per bot (oldest mark evicted first)."""

    def __init__(
        self,
        *,
        clock: Clock | None = None,
        ttl: float = DEFAULT_DEDUP_TTL,
        capacity: int = DEFAULT_DEDUP_CAPACITY,
        lifecycle: Lifecycle | None = None,
    ) -> None:
        if capacity < 1:
            raise ValueError("capacity must be >= 1")
        self._clock = clock or SystemClock()
        self._ttl = validate_required_ttl(ttl)
        self._capacity = capacity
        self._life = lifecycle or Lifecycle()
        self._lock = threading.Lock()
        self._marks: dict[str, OrderedDict[str, float]] = {}

    @property
    def capacity(self) -> int:
        """Maximum remembered ids **per bot**."""
        return self._capacity

    def seen_sync(self, bot_id: str, event_id: str, *, ttl: float | None = None) -> bool:
        self._life.check()
        validate_bot_id(bot_id)
        validate_event_id(event_id)
        life = self._ttl if ttl is None else validate_required_ttl(ttl)
        now = self._clock.monotonic()
        with self._lock:
            marks = self._marks.setdefault(bot_id, OrderedDict())
            expires = marks.get(event_id)
            if expires is not None and expires > now:
                return True
            while marks:
                oldest_id, oldest_expiry = next(iter(marks.items()))
                if oldest_expiry > now:
                    break
                del marks[oldest_id]
            marks.pop(event_id, None)
            marks[event_id] = now + life
            while len(marks) > self._capacity:
                marks.popitem(last=False)
            return False

    def forget_sync(self, bot_id: str, event_id: str) -> None:
        self._life.check()
        validate_bot_id(bot_id)
        validate_event_id(event_id)
        with self._lock:
            marks = self._marks.get(bot_id)
            if marks is None:
                return
            marks.pop(event_id, None)
            if not marks:
                del self._marks[bot_id]

    def clear_sync(self, bot_id: str) -> None:
        self._life.check()
        validate_bot_id(bot_id)
        with self._lock:
            self._marks.pop(bot_id, None)

    def count_sync(self, bot_id: str) -> int:
        """Number of unexpired marks of one bot (diagnostics/tests)."""
        validate_bot_id(bot_id)
        now = self._clock.monotonic()
        with self._lock:
            marks: dict[str, float] = self._marks.get(bot_id) or {}
            return sum(1 for expiry in marks.values() if expiry > now)

    async def seen(self, bot_id: str, event_id: str, *, ttl: float | None = None) -> bool:
        return self.seen_sync(bot_id, event_id, ttl=ttl)

    async def forget(self, bot_id: str, event_id: str) -> None:
        self.forget_sync(bot_id, event_id)

    async def clear(self, bot_id: str) -> None:
        self.clear_sync(bot_id)

    def clear_all(self) -> None:
        """Drop every mark of every bot."""
        with self._lock:
            self._marks.clear()


@dataclass(slots=True)
class _KV:
    value: str
    expires: float | None


@dataclass(slots=True)
class _LeaseEntry:
    owner: str
    expires: float


class MemoryStateStore:
    """Per-bot key/value state with optional TTL, plus owner-token leases."""

    def __init__(self, *, clock: Clock | None = None, lifecycle: Lifecycle | None = None) -> None:
        self._clock = clock or SystemClock()
        self._life = lifecycle or Lifecycle()
        self._lock = threading.Lock()
        self._kv: dict[str, dict[str, _KV]] = {}
        self._leases: dict[str, dict[str, _LeaseEntry]] = {}

    def _live_kv(self, bot_id: str, key: str, now: float) -> _KV | None:
        bucket = self._kv.get(bot_id)
        if bucket is None:
            return None
        entry = bucket.get(key)
        if entry is None:
            return None
        if entry.expires is not None and entry.expires <= now:
            del bucket[key]
            if not bucket:
                del self._kv[bot_id]
            return None
        return entry

    def _live_lease(self, bot_id: str, name: str, now: float) -> _LeaseEntry | None:
        bucket = self._leases.get(bot_id)
        if bucket is None:
            return None
        entry = bucket.get(name)
        if entry is None:
            return None
        if entry.expires <= now:
            del bucket[name]
            if not bucket:
                del self._leases[bot_id]
            return None
        return entry

    def get_sync(self, bot_id: str, key: str) -> str | None:
        self._life.check()
        validate_bot_id(bot_id)
        validate_name(key)
        with self._lock:
            entry = self._live_kv(bot_id, key, self._clock.monotonic())
            return None if entry is None else entry.value

    def set_sync(self, bot_id: str, key: str, value: str, *, ttl: float | None = None) -> None:
        self._life.check()
        validate_bot_id(bot_id)
        validate_name(key)
        validate_state_value(value)
        life = validate_ttl(ttl)
        now = self._clock.monotonic()
        with self._lock:
            bucket = self._kv.setdefault(bot_id, {})
            if len(bucket) >= _SWEEP_THRESHOLD:
                for stale in [
                    k for k, e in bucket.items() if e.expires is not None and e.expires <= now
                ]:
                    del bucket[stale]
            bucket[key] = _KV(value, None if life is None else now + life)

    def delete_sync(self, bot_id: str, key: str) -> None:
        self._life.check()
        validate_bot_id(bot_id)
        validate_name(key)
        with self._lock:
            bucket = self._kv.get(bot_id)
            if bucket is None:
                return
            bucket.pop(key, None)
            if not bucket:
                del self._kv[bot_id]

    def acquire_lease_sync(self, bot_id: str, name: str, *, owner: str, ttl: float) -> bool:
        self._life.check()
        validate_bot_id(bot_id)
        validate_name(name, "name")
        validate_owner(owner)
        life = validate_required_ttl(ttl)
        now = self._clock.monotonic()
        with self._lock:
            current = self._live_lease(bot_id, name, now)
            if current is not None and current.owner != owner:
                return False
            self._leases.setdefault(bot_id, {})[name] = _LeaseEntry(owner, now + life)
            return True

    def renew_lease_sync(self, bot_id: str, name: str, *, owner: str, ttl: float) -> bool:
        self._life.check()
        validate_bot_id(bot_id)
        validate_name(name, "name")
        validate_owner(owner)
        life = validate_required_ttl(ttl)
        now = self._clock.monotonic()
        with self._lock:
            current = self._live_lease(bot_id, name, now)
            if current is None or current.owner != owner:
                return False
            current.expires = now + life
            return True

    def release_lease_sync(self, bot_id: str, name: str, *, owner: str) -> bool:
        self._life.check()
        validate_bot_id(bot_id)
        validate_name(name, "name")
        validate_owner(owner)
        with self._lock:
            current = self._live_lease(bot_id, name, self._clock.monotonic())
            if current is None or current.owner != owner:
                return False
            del self._leases[bot_id][name]
            if not self._leases[bot_id]:
                del self._leases[bot_id]
            return True

    def lease_owner_sync(self, bot_id: str, name: str) -> str | None:
        self._life.check()
        validate_bot_id(bot_id)
        validate_name(name, "name")
        with self._lock:
            current = self._live_lease(bot_id, name, self._clock.monotonic())
            return None if current is None else current.owner

    async def get(self, bot_id: str, key: str) -> str | None:
        return self.get_sync(bot_id, key)

    async def set(self, bot_id: str, key: str, value: str, *, ttl: float | None = None) -> None:
        self.set_sync(bot_id, key, value, ttl=ttl)

    async def delete(self, bot_id: str, key: str) -> None:
        self.delete_sync(bot_id, key)

    async def acquire_lease(self, bot_id: str, name: str, *, owner: str, ttl: float) -> bool:
        return self.acquire_lease_sync(bot_id, name, owner=owner, ttl=ttl)

    async def renew_lease(self, bot_id: str, name: str, *, owner: str, ttl: float) -> bool:
        return self.renew_lease_sync(bot_id, name, owner=owner, ttl=ttl)

    async def release_lease(self, bot_id: str, name: str, *, owner: str) -> bool:
        return self.release_lease_sync(bot_id, name, owner=owner)

    async def lease_owner(self, bot_id: str, name: str) -> str | None:
        return self.lease_owner_sync(bot_id, name)

    def clear_all(self) -> None:
        """Drop all state and leases of every bot."""
        with self._lock:
            self._kv.clear()
            self._leases.clear()


@dataclass(slots=True)
class _Item:
    payload: bytes
    enqueued_wall: float
    enqueued_mono: float
    visible_at: float
    attempts: int = 0


class _BotQueue:
    """FIFO items (insertion order = age order) plus a lazy-deletion heap of visibility times."""

    __slots__ = ("heap", "items", "next_id")

    def __init__(self) -> None:
        self.items: OrderedDict[int, _Item] = OrderedDict()
        self.heap: list[tuple[float, int]] = []
        self.next_id = 1

    def compact(self) -> None:
        """Rebuild the heap when stale entries dominate (acked items leave stale entries)."""
        if len(self.heap) > 2 * len(self.items) + 64:
            self.heap = [(item.visible_at, rid) for rid, item in self.items.items()]
            heapq.heapify(self.heap)


class MemoryEventQueue:
    """Bounded, at-least-once queue per bot with visibility timeouts and retention."""

    def __init__(
        self,
        *,
        clock: Clock | None = None,
        max_items: int = DEFAULT_QUEUE_MAX_ITEMS,
        max_payload_bytes: int = DEFAULT_QUEUE_PAYLOAD_BYTES,
        retention: float = DEFAULT_QUEUE_RETENTION,
        lifecycle: Lifecycle | None = None,
    ) -> None:
        if max_items < 1 or max_payload_bytes < 1:
            raise ValueError("max_items and max_payload_bytes must be >= 1")
        self._clock = clock or SystemClock()
        self._max_items = max_items
        self._max_payload = max_payload_bytes
        self._retention = validate_required_ttl(retention, field="retention")
        self._life = lifecycle or Lifecycle()
        self._lock = threading.Lock()
        self._queues: dict[str, _BotQueue] = {}

    def _expire(self, queue: _BotQueue, now: float) -> None:
        while queue.items:
            rid, item = next(iter(queue.items.items()))
            if item.enqueued_mono + self._retention > now:
                break
            del queue.items[rid]

    def put_sync(self, bot_id: str, payload: bytes | str) -> str:
        self._life.check()
        validate_bot_id(bot_id)
        data = validate_payload(payload, max_bytes=self._max_payload)
        now = self._clock.monotonic()
        with self._lock:
            queue = self._queues.setdefault(bot_id, _BotQueue())
            self._expire(queue, now)
            if len(queue.items) >= self._max_items:
                raise QueueFullError(f"event queue is full ({self._max_items} items)")
            rid = queue.next_id
            queue.next_id += 1
            queue.items[rid] = _Item(data, self._clock.time(), now, now)
            heapq.heappush(queue.heap, (now, rid))
            return str(rid)

    def get_sync(
        self, bot_id: str, *, limit: int = 10, visibility_timeout: float = 30.0
    ) -> list[QueuedEvent]:
        self._life.check()
        validate_bot_id(bot_id)
        validate_limit(limit)
        hide = validate_required_ttl(visibility_timeout, field="visibility_timeout")
        now = self._clock.monotonic()
        out: list[QueuedEvent] = []
        with self._lock:
            queue = self._queues.get(bot_id)
            if queue is None:
                return out
            self._expire(queue, now)
            while queue.heap and len(out) < limit and queue.heap[0][0] <= now:
                visible_at, rid = heapq.heappop(queue.heap)
                item = queue.items.get(rid)
                if item is None or item.visible_at != visible_at:
                    continue  # acked/expired or superseded by a newer heap entry
                item.attempts += 1
                item.visible_at = now + hide
                heapq.heappush(queue.heap, (item.visible_at, rid))
                out.append(
                    QueuedEvent(str(rid), bot_id, item.payload, item.enqueued_wall, item.attempts)
                )
            queue.compact()
        return out

    def ack_sync(self, bot_id: str, receipts: Sequence[str]) -> int:
        self._life.check()
        validate_bot_id(bot_id)
        ids = validate_receipts(receipts)
        removed = 0
        with self._lock:
            queue = self._queues.get(bot_id)
            if queue is None:
                return 0
            for text in ids:
                if text.isdigit() and queue.items.pop(int(text), None) is not None:
                    removed += 1
            queue.compact()
            if not queue.items:
                del self._queues[bot_id]
        return removed

    def nack_sync(self, bot_id: str, receipts: Sequence[str]) -> int:
        self._life.check()
        validate_bot_id(bot_id)
        ids = validate_receipts(receipts)
        now = self._clock.monotonic()
        released = 0
        with self._lock:
            queue = self._queues.get(bot_id)
            if queue is None:
                return 0
            for text in ids:
                item = queue.items.get(int(text)) if text.isdigit() else None
                if item is None:
                    continue
                item.visible_at = now
                heapq.heappush(queue.heap, (now, int(text)))
                released += 1
            queue.compact()
        return released

    def size_sync(self, bot_id: str) -> int:
        self._life.check()
        validate_bot_id(bot_id)
        now = self._clock.monotonic()
        with self._lock:
            queue = self._queues.get(bot_id)
            if queue is None:
                return 0
            self._expire(queue, now)
            return len(queue.items)

    async def put(self, bot_id: str, payload: bytes | str) -> str:
        return self.put_sync(bot_id, payload)

    async def get(
        self, bot_id: str, *, limit: int = 10, visibility_timeout: float = 30.0
    ) -> list[QueuedEvent]:
        return self.get_sync(bot_id, limit=limit, visibility_timeout=visibility_timeout)

    async def ack(self, bot_id: str, receipts: Sequence[str]) -> int:
        return self.ack_sync(bot_id, receipts)

    async def nack(self, bot_id: str, receipts: Sequence[str]) -> int:
        return self.nack_sync(bot_id, receipts)

    async def size(self, bot_id: str) -> int:
        return self.size_sync(bot_id)

    def clear_all(self) -> None:
        """Drop every queued item of every bot."""
        with self._lock:
            self._queues.clear()


class MemoryStorage(Storage):
    """All four stores in memory. See the module docstring for guarantees and limits."""

    backend = "memory"

    def __init__(
        self,
        *,
        clock: Clock | None = None,
        dedup_ttl: float = DEFAULT_DEDUP_TTL,
        dedup_capacity: int = DEFAULT_DEDUP_CAPACITY,
        queue_max_items: int = DEFAULT_QUEUE_MAX_ITEMS,
        queue_payload_bytes: int = DEFAULT_QUEUE_PAYLOAD_BYTES,
        queue_retention: float = DEFAULT_QUEUE_RETENTION,
    ) -> None:
        clk = clock or SystemClock()
        self._life = Lifecycle()
        self._cursors = MemoryCursorStore(self._life)
        self.cursors = self._cursors
        self._dedup = MemoryDedupStore(
            clock=clk, ttl=dedup_ttl, capacity=dedup_capacity, lifecycle=self._life
        )
        self.dedup = self._dedup
        self._state = MemoryStateStore(clock=clk, lifecycle=self._life)
        self.state = self._state
        self._queue = MemoryEventQueue(
            clock=clk,
            max_items=queue_max_items,
            max_payload_bytes=queue_payload_bytes,
            retention=queue_retention,
            lifecycle=self._life,
        )
        self.queue = self._queue

    def close(self) -> None:
        """Drop all data and make further use raise :class:`StorageClosedError`."""
        if self._life.close():
            self._cursors.clear_all()
            self._dedup.clear_all()
            self._state.clear_all()
            self._queue.clear_all()
