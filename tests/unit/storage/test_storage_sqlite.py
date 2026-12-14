"""SQLite-backend specifics: durability, WAL, schema guard, multi-handle races, failures."""

from __future__ import annotations

import sqlite3
import threading
from typing import TYPE_CHECKING

import pytest

from AnarchyBots.exceptions import ConfigurationError
from AnarchyBots.storage import (
    QueueFullError,
    SqliteStorage,
    StorageClosedError,
    StorageError,
    StorageUnavailableError,
)
from AnarchyBots.testing.clock import FakeClock

if TYPE_CHECKING:
    from pathlib import Path

BOT = "6f1c2b9e-3d4a-4e5f-8a7b-1c2d3e4f5a6b"


def test_data_survives_restart(tmp_path: Path) -> None:
    path = tmp_path / "sub" / "dir" / "anarchy.sqlite"  # parent dirs are created
    clock = FakeClock()
    with SqliteStorage(path, clock=clock) as one:
        one.cursors.set_sync(BOT, "17")
        one.dedup.seen_sync(BOT, "evt-1")
        one.state.set_sync(BOT, "mode", "polling")
        one.queue.put_sync(BOT, b'{"eventId":"evt-2"}')
    with SqliteStorage(path, clock=clock) as two:
        assert two.cursors.get_sync(BOT) == "17"
        assert two.dedup.seen_sync(BOT, "evt-1") is True
        assert two.state.get_sync(BOT, "mode") == "polling"
        (item,) = two.queue.get_sync(BOT)
        assert item.payload == b'{"eventId":"evt-2"}'


def test_file_database_uses_wal_and_records_schema_version(tmp_path: Path) -> None:
    path = tmp_path / "a.sqlite"
    with SqliteStorage(path):
        conn = sqlite3.connect(path)
        try:
            assert conn.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
            assert conn.execute("PRAGMA user_version").fetchone()[0] == 1
        finally:
            conn.close()


def test_memory_database_works_and_is_private() -> None:
    with SqliteStorage(":memory:") as one, SqliteStorage(":memory:") as two:
        one.cursors.set_sync(BOT, "1")
        assert two.cursors.get_sync(BOT) is None


def test_refuses_a_database_from_a_newer_schema(tmp_path: Path) -> None:
    path = tmp_path / "future.sqlite"
    conn = sqlite3.connect(path)
    conn.execute("PRAGMA user_version = 99")
    conn.commit()
    conn.close()
    with pytest.raises(StorageError, match="newer schema"):
        SqliteStorage(path)


@pytest.mark.parametrize("bad", ["", "bad\x00path"])
def test_rejects_bad_paths(bad: str) -> None:
    with pytest.raises(ConfigurationError):
        SqliteStorage(bad)


def test_unopenable_path_is_reported_as_unavailable(tmp_path: Path) -> None:
    with pytest.raises(StorageUnavailableError):
        SqliteStorage(tmp_path)  # a directory is not a database file


def test_two_handles_on_one_file_agree_on_dedup(tmp_path: Path) -> None:
    path = tmp_path / "shared.sqlite"
    with SqliteStorage(path) as one, SqliteStorage(path) as two:
        assert one.dedup.seen_sync(BOT, "evt") is False
        assert two.dedup.seen_sync(BOT, "evt") is True


def test_handles_racing_on_a_lease_exactly_one_wins(tmp_path: Path) -> None:
    path = tmp_path / "lease.sqlite"
    storages = [SqliteStorage(path) for _ in range(6)]
    wins: list[bool] = []
    barrier = threading.Barrier(len(storages))

    def worker(n: int) -> None:
        barrier.wait()
        wins.append(storages[n].state.acquire_lease_sync(BOT, "poller", owner=f"o{n}", ttl=30))

    threads = [threading.Thread(target=worker, args=(n,)) for n in range(len(storages))]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    for s in storages:
        s.close()
    assert wins.count(True) == 1


def test_threads_racing_on_dedup_see_one_first_sighting(tmp_path: Path) -> None:
    with SqliteStorage(tmp_path / "d.sqlite") as storage:
        results: list[bool] = []
        barrier = threading.Barrier(12)

        def worker() -> None:
            barrier.wait()
            results.append(storage.dedup.seen_sync(BOT, "same"))

        threads = [threading.Thread(target=worker) for _ in range(12)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        assert results.count(False) == 1


def test_dedup_is_pruned_back_to_capacity(tmp_path: Path) -> None:
    clock = FakeClock()
    with SqliteStorage(tmp_path / "p.sqlite", clock=clock, dedup_capacity=16) as storage:
        for i in range(200):
            clock.advance(1)
            storage.dedup.seen_sync(BOT, f"e{i}")
        count = storage.dedup.count_sync(BOT)
        assert count <= 16 + 2  # soft bound: at most capacity + a couple of pruning intervals
        assert storage.dedup.seen_sync(BOT, "e199") is True  # newest survived
        assert storage.dedup.capacity == 16


def test_expired_dedup_rows_are_removed(tmp_path: Path) -> None:
    clock = FakeClock()
    with SqliteStorage(tmp_path / "e.sqlite", clock=clock, dedup_ttl=10, dedup_capacity=8) as s:
        for i in range(8):
            s.dedup.seen_sync(BOT, f"e{i}")
        clock.advance(11)
        assert s.dedup.count_sync(BOT) == 0


def test_put_raises_when_the_database_fails(tmp_path: Path) -> None:
    """The HTTP layer must be able to refuse to ack: put raises, never swallows."""
    storage = SqliteStorage(tmp_path / "f.sqlite")
    storage._db._conn.close()
    with pytest.raises((StorageUnavailableError, StorageClosedError)):
        storage.queue.put_sync(BOT, b"{}")
    storage._life.close()


def test_failed_transaction_rolls_back(tmp_path: Path) -> None:
    with SqliteStorage(tmp_path / "r.sqlite", queue_max_items=1) as storage:
        storage.queue.put_sync(BOT, b"one")
        with pytest.raises(QueueFullError):
            storage.queue.put_sync(BOT, b"two")
        assert storage.queue.size_sync(BOT) == 1
        # the connection is healthy afterwards (no dangling BEGIN)
        storage.cursors.set_sync(BOT, "1")
        assert storage.cursors.get_sync(BOT) == "1"


def test_operational_error_maps_to_unavailable(tmp_path: Path) -> None:
    with SqliteStorage(tmp_path / "o.sqlite") as storage:

        def boom(conn: sqlite3.Connection) -> None:
            conn.execute("SELECT * FROM table_that_does_not_exist")

        with pytest.raises(StorageUnavailableError) as exc:
            storage._db.run(boom, write=False)
        assert isinstance(exc.value.__cause__, sqlite3.OperationalError)


async def test_async_flavour_runs_off_the_event_loop_thread(tmp_path: Path) -> None:
    async with SqliteStorage(tmp_path / "t.sqlite") as storage:
        await storage.cursors.set(BOT, "1")
        assert await storage.cursors.get(BOT) == "1"
        assert await storage.state.acquire_lease(BOT, "l", owner="o", ttl=5)
        await storage.dedup.clear(BOT)
        await storage.dedup.forget(BOT, "x")
        receipt = await storage.queue.put(BOT, b"{}")
        assert await storage.queue.nack(BOT, [receipt]) == 1


def test_payloads_are_stored_as_opaque_bytes(tmp_path: Path) -> None:
    raw = bytes(range(256))
    with SqliteStorage(tmp_path / "b.sqlite") as storage:
        storage.queue.put_sync(BOT, raw)
        (item,) = storage.queue.get_sync(BOT)
        assert item.payload == raw
        assert item.enqueued_at > 0


def test_constructors_reject_nonsensical_bounds() -> None:
    from AnarchyBots.storage.sqlite import SqliteDedupStore, SqliteEventQueue

    with SqliteStorage(":memory:") as storage:
        with pytest.raises(ValueError, match="capacity"):
            SqliteDedupStore(storage._db, capacity=0)
        with pytest.raises(ValueError, match="max_items"):
            SqliteEventQueue(storage._db, max_items=0)
