"""Memory-backend specifics: bounds, eviction, compaction, thread-safety and cleanup."""

from __future__ import annotations

import threading

import pytest

from AnarchyBots.storage import MemoryStorage, QueueFullError, StorageClosedError
from AnarchyBots.storage.memory import (
    MemoryCursorStore,
    MemoryDedupStore,
    MemoryEventQueue,
    MemoryStateStore,
)
from AnarchyBots.testing.clock import FakeClock

BOT = "6f1c2b9e-3d4a-4e5f-8a7b-1c2d3e4f5a6b"


def test_dedup_capacity_evicts_oldest_first() -> None:
    store = MemoryDedupStore(clock=FakeClock(), ttl=1000, capacity=3)
    for i in range(5):
        assert store.seen_sync(BOT, f"e{i}") is False
    assert store.count_sync(BOT) == 3
    assert store.seen_sync(BOT, "e0") is False  # evicted, now re-marked (evicting e2)
    assert store.seen_sync(BOT, "e4") is True  # newest survived
    assert store.capacity == 3


def test_dedup_expired_head_entries_are_purged() -> None:
    clock = FakeClock()
    store = MemoryDedupStore(clock=clock, ttl=10, capacity=100)
    for i in range(10):
        store.seen_sync(BOT, f"e{i}")
    clock.advance(11)
    store.seen_sync(BOT, "fresh")
    assert store.count_sync(BOT) == 1


def test_dedup_forget_last_entry_removes_bot_bucket() -> None:
    store = MemoryDedupStore(clock=FakeClock())
    store.seen_sync(BOT, "e")
    store.forget_sync(BOT, "e")
    store.forget_sync(BOT, "e")
    store.forget_sync("other-bot", "e")  # unknown bot is a no-op
    assert store.count_sync(BOT) == 0


@pytest.mark.parametrize("capacity", [0, -1])
def test_constructors_reject_nonsensical_bounds(capacity: int) -> None:
    with pytest.raises(ValueError, match="capacity"):
        MemoryDedupStore(capacity=capacity)
    with pytest.raises(ValueError, match="max_items"):
        MemoryEventQueue(max_items=capacity)


def test_state_sweeps_expired_entries_when_bucket_grows() -> None:
    clock = FakeClock()
    store = MemoryStateStore(clock=clock)
    for i in range(300):
        store.set_sync(BOT, f"k{i}", "v", ttl=5)
    clock.advance(6)
    store.set_sync(BOT, "fresh", "v")  # triggers the sweep (>= 256 entries)
    assert store._kv[BOT].keys() == {"fresh"}


def test_state_delete_removes_empty_bucket_and_lease_release_cleans_up() -> None:
    store = MemoryStateStore(clock=FakeClock())
    store.set_sync(BOT, "k", "v")
    store.delete_sync(BOT, "k")
    store.delete_sync(BOT, "k")
    store.delete_sync("nobody", "k")
    assert BOT not in store._kv
    assert store.acquire_lease_sync(BOT, "l", owner="o1", ttl=5)
    assert store.release_lease_sync(BOT, "l", owner="o1")
    assert BOT not in store._leases


def test_queue_heap_is_compacted_when_stale_entries_dominate() -> None:
    clock = FakeClock()
    q = MemoryEventQueue(clock=clock, max_items=500)
    receipts = [q.put_sync(BOT, b"x") for _ in range(200)]
    for _ in range(3):  # every get pushes a new heap entry per item
        q.get_sync(BOT, limit=200, visibility_timeout=5)
        clock.advance(6)
    q.ack_sync(BOT, receipts[:150])
    assert len(q._queues[BOT].heap) <= 2 * len(q._queues[BOT].items) + 64
    assert q.size_sync(BOT) == 50


def test_queue_removes_bot_entry_when_emptied() -> None:
    q = MemoryEventQueue(clock=FakeClock())
    receipt = q.put_sync(BOT, b"x")
    assert q.ack_sync(BOT, [receipt]) == 1
    assert BOT not in q._queues
    assert q.size_sync(BOT) == 0
    assert q.get_sync(BOT) == []
    assert q.nack_sync(BOT, ["1"]) == 0


def test_queue_ack_with_non_numeric_receipt_is_ignored() -> None:
    q = MemoryEventQueue(clock=FakeClock())
    q.put_sync(BOT, b"x")
    assert q.ack_sync(BOT, ["abc"]) == 0
    assert q.nack_sync(BOT, ["abc", "999"]) == 0
    assert q.size_sync(BOT) == 1


def test_queue_payload_size_bound_is_configurable() -> None:
    from AnarchyBots.exceptions import ValidationError

    q = MemoryEventQueue(clock=FakeClock(), max_payload_bytes=4)
    q.put_sync(BOT, b"abcd")
    with pytest.raises(ValidationError):
        q.put_sync(BOT, b"abcde")
    assert q.put_sync(BOT, memoryview(b"ab")) is not None


def test_close_drops_all_data_and_blocks_further_use() -> None:
    storage = MemoryStorage(clock=FakeClock())
    storage.cursors.set_sync(BOT, "1")
    storage.queue.put_sync(BOT, b"x")
    storage.close()
    storage.close()
    for call in (
        lambda: storage.cursors.get_sync(BOT),
        lambda: storage.state.get_sync(BOT, "k"),
        lambda: storage.queue.size_sync(BOT),
    ):
        with pytest.raises(StorageClosedError):
            call()


def test_threads_racing_on_one_event_id_see_exactly_one_first_sighting() -> None:
    store = MemoryDedupStore(ttl=60)
    results: list[bool] = []
    barrier = threading.Barrier(16)

    def worker() -> None:
        barrier.wait()
        results.append(store.seen_sync(BOT, "same"))

    threads = [threading.Thread(target=worker) for _ in range(16)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert results.count(False) == 1


def test_threads_racing_on_a_lease_exactly_one_wins() -> None:
    store = MemoryStateStore()
    wins: list[bool] = []
    barrier = threading.Barrier(16)

    def worker(n: int) -> None:
        barrier.wait()
        wins.append(store.acquire_lease_sync(BOT, "poller", owner=f"owner{n}", ttl=30))

    threads = [threading.Thread(target=worker, args=(n,)) for n in range(16)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert wins.count(True) == 1


def test_threads_enqueue_and_drain_without_loss() -> None:
    q = MemoryEventQueue(max_items=10_000)
    barrier = threading.Barrier(8)

    def producer(n: int) -> None:
        barrier.wait()
        for i in range(50):
            q.put_sync(BOT, f"{n}-{i}".encode())

    threads = [threading.Thread(target=producer, args=(n,)) for n in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    got: set[bytes] = set()
    while batch := q.get_sync(BOT, limit=100):
        got.update(i.payload for i in batch)
        q.ack_sync(BOT, [i.receipt for i in batch])
    assert len(got) == 400


def test_full_queue_error_does_not_leak_payload_or_ids() -> None:
    q = MemoryEventQueue(max_items=1)
    q.put_sync(BOT, b"secret-chat-text")
    with pytest.raises(QueueFullError) as exc:
        q.put_sync(BOT, b"another-secret")
    assert "secret" not in str(exc.value)
    assert BOT not in str(exc.value)


def test_standalone_cursor_store_works_without_a_bundle() -> None:
    store = MemoryCursorStore()
    store.set_sync(BOT, "3")
    assert store.get_sync(BOT) == "3"
    store.clear_all()
    assert store.get_sync(BOT) is None


def test_reading_an_expired_state_key_or_lease_cleans_it_up() -> None:
    clock = FakeClock()
    store = MemoryStateStore(clock=clock)
    store.set_sync(BOT, "k", "v", ttl=5)
    store.acquire_lease_sync(BOT, "l", owner="o", ttl=5)
    clock.advance(6)
    assert store.get_sync(BOT, "k") is None
    assert store.lease_owner_sync(BOT, "l") is None
    assert BOT not in store._kv
    assert BOT not in store._leases


def test_lifecycle_flag() -> None:
    from AnarchyBots.storage._common import Lifecycle

    life = Lifecycle()
    assert life.closed is False
    assert life.close() is True
    assert life.close() is False
    assert life.closed is True
