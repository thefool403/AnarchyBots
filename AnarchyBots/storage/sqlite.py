"""SQLite storage: durable cursors / dedup / leases / queue in a single local file.

* Standard library only (``sqlite3``). One long-lived connection per :class:`SqliteStorage`,
  guarded by a lock, in WAL mode for file databases (use ``":memory:"`` for tests).
* Every statement is namespaced by ``(namespace, bot_id)``; one database file can safely serve
  many bots and several processes (SQLite file locking + ``busy_timeout`` serialise writers).
* Multi-statement operations (dedup check-and-mark, leases, queue hand-out) run inside
  ``BEGIN IMMEDIATE`` transactions so they are atomic even across processes.
* The ``async`` flavours run the blocking call in a worker thread (``asyncio.to_thread``). A
  cancelled ``await`` never leaves a half-applied change: the transaction either commits or
  rolls back inside the worker.
* Time uses the wall clock (``clock.time()``) because values must survive restarts.
* Dedup capacity is a *soft* bound: pruning to ``capacity`` runs every few inserts, so a bot
  may briefly hold up to ``capacity + prune_interval`` marks.
* Only ids, cursors, owner tokens and small flags are stored. The queue (opt-in, used by webhook
  receivers) holds verified event JSON until ``ack`` or retention expiry.
"""

from __future__ import annotations

import asyncio
import contextlib
import os
import sqlite3
import threading
from pathlib import Path
from typing import TYPE_CHECKING, Final, TypeVar

from AnarchyBots.exceptions import ConfigurationError
from AnarchyBots.storage._common import Lifecycle
from AnarchyBots.storage._validate import (
    validate_bot_id,
    validate_cursor,
    validate_event_id,
    validate_limit,
    validate_name,
    validate_namespace,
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
from AnarchyBots.storage.errors import (
    QueueFullError,
    StorageClosedError,
    StorageError,
    StorageUnavailableError,
)
from AnarchyBots.storage.protocols import QueuedEvent
from AnarchyBots.utils.clock import Clock, SystemClock

if TYPE_CHECKING:
    from collections.abc import Callable, Sequence

__all__ = [
    "SqliteCursorStore",
    "SqliteDedupStore",
    "SqliteEventQueue",
    "SqliteStateStore",
    "SqliteStorage",
]

_T = TypeVar("_T")
_SCHEMA_VERSION: Final = 1
_MEMORY: Final = ":memory:"

_SCHEMA: Final = """
CREATE TABLE IF NOT EXISTS cursors (
    ns TEXT NOT NULL, bot_id TEXT NOT NULL, cursor TEXT NOT NULL, updated_at REAL NOT NULL,
    PRIMARY KEY (ns, bot_id)
) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS dedup (
    ns TEXT NOT NULL, bot_id TEXT NOT NULL, event_id TEXT NOT NULL,
    marked_at REAL NOT NULL, expires_at REAL NOT NULL,
    PRIMARY KEY (ns, bot_id, event_id)
) WITHOUT ROWID;
CREATE INDEX IF NOT EXISTS dedup_age ON dedup (ns, bot_id, marked_at);
CREATE TABLE IF NOT EXISTS state (
    ns TEXT NOT NULL, bot_id TEXT NOT NULL, key TEXT NOT NULL, value TEXT NOT NULL,
    expires_at REAL,
    PRIMARY KEY (ns, bot_id, key)
) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS leases (
    ns TEXT NOT NULL, bot_id TEXT NOT NULL, name TEXT NOT NULL, owner TEXT NOT NULL,
    expires_at REAL NOT NULL,
    PRIMARY KEY (ns, bot_id, name)
) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS queue (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ns TEXT NOT NULL, bot_id TEXT NOT NULL, payload BLOB NOT NULL,
    enqueued_at REAL NOT NULL, visible_at REAL NOT NULL, attempts INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS queue_visible ON queue (ns, bot_id, visible_at, id);
"""


def _prepare_private_file(path: Path) -> None:
    """Create the database directory (0700) and the file (0600) when they do not exist yet.

    The queue can hold verified webhook events (chat text), cursors and dedup ids: on a shared host
    other local users must not be able to read them. Existing files and directories are left exactly
    as they are (the operator may have chosen their permissions on purpose); on Windows the mode
    bits are ignored and the parent directory's ACLs apply. SQLite gives the ``-wal``/``-shm`` files
    the permissions of the main database file.
    """
    try:
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY | getattr(os, "O_BINARY", 0), 0o600)
    except FileExistsError:
        return
    except OSError as exc:
        raise StorageUnavailableError(
            f"cannot prepare sqlite storage: {type(exc).__name__}"
        ) from exc
    os.close(fd)


class _Database:
    """One SQLite connection plus the lock and transaction helpers all four stores share."""

    def __init__(
        self,
        path: str | Path,
        *,
        namespace: str,
        clock: Clock,
        lifecycle: Lifecycle,
        busy_timeout: float,
    ) -> None:
        self.ns = validate_namespace(namespace)
        self.clock = clock
        self.life = lifecycle
        self._lock = threading.RLock()
        text = str(path)
        if "\x00" in text or not text:
            raise ConfigurationError("sqlite path must be a non-empty path without NUL bytes")
        is_memory = text == _MEMORY
        if not is_memory:
            expanded = Path(text).expanduser()
            _prepare_private_file(expanded)
            text = str(expanded)
        try:
            self._conn = sqlite3.connect(
                text, timeout=busy_timeout, isolation_level=None, check_same_thread=False
            )
            self._conn.execute(f"PRAGMA busy_timeout = {int(busy_timeout * 1000)}")
            if not is_memory:
                self._conn.execute("PRAGMA journal_mode = WAL")
                self._conn.execute("PRAGMA synchronous = NORMAL")
            self._init_schema()
        except sqlite3.Error as exc:
            raise StorageUnavailableError(f"cannot open sqlite storage: {exc}") from exc

    def _init_schema(self) -> None:
        version = int(self._conn.execute("PRAGMA user_version").fetchone()[0])
        if version > _SCHEMA_VERSION:
            raise StorageError(f"sqlite storage has a newer schema (v{version}) than this SDK")
        self._conn.executescript(_SCHEMA)
        self._conn.execute(f"PRAGMA user_version = {_SCHEMA_VERSION}")

    def _execute(self, fn: Callable[[sqlite3.Connection], _T], write: bool) -> _T:
        if not write:
            return fn(self._conn)
        self._conn.execute("BEGIN IMMEDIATE")
        try:
            result = fn(self._conn)
        except BaseException:
            with contextlib.suppress(sqlite3.Error):  # SQLite may already have rolled back
                self._conn.execute("ROLLBACK")
            raise
        self._conn.execute("COMMIT")
        return result

    def run(self, fn: Callable[[sqlite3.Connection], _T], *, write: bool = True) -> _T:
        """Run ``fn`` under the lock, inside an IMMEDIATE transaction when ``write``."""
        self.life.check()
        with self._lock:
            self.life.check()
            try:
                return self._execute(fn, write)
            except sqlite3.ProgrammingError as exc:  # closed concurrently
                raise StorageClosedError("storage is closed") from exc
            except sqlite3.Error as exc:
                raise StorageUnavailableError(f"sqlite operation failed: {exc}") from exc

    def close(self) -> None:
        with self._lock, contextlib.suppress(sqlite3.Error):
            self._conn.close()


class SqliteCursorStore:
    """Events cursors persisted per ``(namespace, bot_id)``."""

    def __init__(self, db: _Database) -> None:
        self._db = db

    def get_sync(self, bot_id: str) -> str | None:
        validate_bot_id(bot_id)
        ns = self._db.ns

        def op(conn: sqlite3.Connection) -> str | None:
            row = conn.execute(
                "SELECT cursor FROM cursors WHERE ns = ? AND bot_id = ?", (ns, bot_id)
            ).fetchone()
            return None if row is None else str(row[0])

        return self._db.run(op, write=False)

    def set_sync(self, bot_id: str, cursor: str) -> None:
        validate_bot_id(bot_id)
        validate_cursor(cursor)
        ns, now = self._db.ns, self._db.clock.time()

        def op(conn: sqlite3.Connection) -> None:
            conn.execute(
                "INSERT INTO cursors (ns, bot_id, cursor, updated_at) VALUES (?, ?, ?, ?) "
                "ON CONFLICT (ns, bot_id) DO UPDATE SET cursor = excluded.cursor, "
                "updated_at = excluded.updated_at",
                (ns, bot_id, cursor, now),
            )

        self._db.run(op)

    def delete_sync(self, bot_id: str) -> None:
        validate_bot_id(bot_id)
        ns = self._db.ns
        self._db.run(
            lambda conn: conn.execute(
                "DELETE FROM cursors WHERE ns = ? AND bot_id = ?", (ns, bot_id)
            )
        )

    async def get(self, bot_id: str) -> str | None:
        return await asyncio.to_thread(self.get_sync, bot_id)

    async def set(self, bot_id: str, cursor: str) -> None:
        await asyncio.to_thread(self.set_sync, bot_id, cursor)

    async def delete(self, bot_id: str) -> None:
        await asyncio.to_thread(self.delete_sync, bot_id)


class SqliteDedupStore:
    """Seen-event marks with TTL; check-and-mark is one atomic transaction."""

    def __init__(
        self,
        db: _Database,
        *,
        ttl: float = DEFAULT_DEDUP_TTL,
        capacity: int = DEFAULT_DEDUP_CAPACITY,
    ) -> None:
        if capacity < 1:
            raise ValueError("capacity must be >= 1")
        self._db = db
        self._ttl = validate_required_ttl(ttl)
        self._capacity = capacity
        self._prune_every = max(1, min(64, capacity // 8))
        self._since_prune = 0
        self._guard = threading.Lock()

    @property
    def capacity(self) -> int:
        """Target maximum marks per bot (soft bound, see the module docstring)."""
        return self._capacity

    def _prune(self, conn: sqlite3.Connection, bot_id: str, now: float) -> None:
        ns = self._db.ns
        conn.execute(
            "DELETE FROM dedup WHERE ns = ? AND bot_id = ? AND expires_at <= ?", (ns, bot_id, now)
        )
        row = conn.execute(
            "SELECT COUNT(*) FROM dedup WHERE ns = ? AND bot_id = ?", (ns, bot_id)
        ).fetchone()
        excess = int(row[0]) - self._capacity
        if excess > 0:
            conn.execute(
                "DELETE FROM dedup WHERE ns = ? AND bot_id = ? AND event_id IN ("
                "SELECT event_id FROM dedup WHERE ns = ? AND bot_id = ? "
                "ORDER BY marked_at ASC, event_id ASC LIMIT ?)",
                (ns, bot_id, ns, bot_id, excess),
            )

    def seen_sync(self, bot_id: str, event_id: str, *, ttl: float | None = None) -> bool:
        validate_bot_id(bot_id)
        validate_event_id(event_id)
        life = self._ttl if ttl is None else validate_required_ttl(ttl)
        ns, now = self._db.ns, self._db.clock.time()
        with self._guard:
            self._since_prune += 1
            prune = self._since_prune >= self._prune_every
            if prune:
                self._since_prune = 0

        def op(conn: sqlite3.Connection) -> bool:
            row = conn.execute(
                "SELECT expires_at FROM dedup WHERE ns = ? AND bot_id = ? AND event_id = ?",
                (ns, bot_id, event_id),
            ).fetchone()
            if row is not None and float(row[0]) > now:
                return True
            conn.execute(
                "INSERT OR REPLACE INTO dedup (ns, bot_id, event_id, marked_at, expires_at) "
                "VALUES (?, ?, ?, ?, ?)",
                (ns, bot_id, event_id, now, now + life),
            )
            if prune:
                self._prune(conn, bot_id, now)
            return False

        return self._db.run(op)

    def forget_sync(self, bot_id: str, event_id: str) -> None:
        validate_bot_id(bot_id)
        validate_event_id(event_id)
        ns = self._db.ns
        self._db.run(
            lambda conn: conn.execute(
                "DELETE FROM dedup WHERE ns = ? AND bot_id = ? AND event_id = ?",
                (ns, bot_id, event_id),
            )
        )

    def clear_sync(self, bot_id: str) -> None:
        validate_bot_id(bot_id)
        ns = self._db.ns
        self._db.run(
            lambda conn: conn.execute("DELETE FROM dedup WHERE ns = ? AND bot_id = ?", (ns, bot_id))
        )

    def count_sync(self, bot_id: str) -> int:
        """Number of unexpired marks of one bot (diagnostics/tests)."""
        validate_bot_id(bot_id)
        ns, now = self._db.ns, self._db.clock.time()

        def op(conn: sqlite3.Connection) -> int:
            row = conn.execute(
                "SELECT COUNT(*) FROM dedup WHERE ns = ? AND bot_id = ? AND expires_at > ?",
                (ns, bot_id, now),
            ).fetchone()
            return int(row[0])

        return self._db.run(op, write=False)

    async def seen(self, bot_id: str, event_id: str, *, ttl: float | None = None) -> bool:
        return await asyncio.to_thread(self.seen_sync, bot_id, event_id, ttl=ttl)

    async def forget(self, bot_id: str, event_id: str) -> None:
        await asyncio.to_thread(self.forget_sync, bot_id, event_id)

    async def clear(self, bot_id: str) -> None:
        await asyncio.to_thread(self.clear_sync, bot_id)


class SqliteStateStore:
    """Key/value runtime state and owner-token leases."""

    def __init__(self, db: _Database) -> None:
        self._db = db

    def get_sync(self, bot_id: str, key: str) -> str | None:
        validate_bot_id(bot_id)
        validate_name(key)
        ns, now = self._db.ns, self._db.clock.time()

        def op(conn: sqlite3.Connection) -> str | None:
            row = conn.execute(
                "SELECT value FROM state WHERE ns = ? AND bot_id = ? AND key = ? "
                "AND (expires_at IS NULL OR expires_at > ?)",
                (ns, bot_id, key, now),
            ).fetchone()
            return None if row is None else str(row[0])

        return self._db.run(op, write=False)

    def set_sync(self, bot_id: str, key: str, value: str, *, ttl: float | None = None) -> None:
        validate_bot_id(bot_id)
        validate_name(key)
        validate_state_value(value)
        life = validate_ttl(ttl)
        ns, now = self._db.ns, self._db.clock.time()
        expires = None if life is None else now + life

        def op(conn: sqlite3.Connection) -> None:
            conn.execute(
                "DELETE FROM state WHERE ns = ? AND bot_id = ? "
                "AND expires_at IS NOT NULL AND expires_at <= ?",
                (ns, bot_id, now),
            )
            conn.execute(
                "INSERT INTO state (ns, bot_id, key, value, expires_at) VALUES (?, ?, ?, ?, ?) "
                "ON CONFLICT (ns, bot_id, key) DO UPDATE SET value = excluded.value, "
                "expires_at = excluded.expires_at",
                (ns, bot_id, key, value, expires),
            )

        self._db.run(op)

    def delete_sync(self, bot_id: str, key: str) -> None:
        validate_bot_id(bot_id)
        validate_name(key)
        ns = self._db.ns
        self._db.run(
            lambda conn: conn.execute(
                "DELETE FROM state WHERE ns = ? AND bot_id = ? AND key = ?", (ns, bot_id, key)
            )
        )

    @staticmethod
    def _live_owner(
        conn: sqlite3.Connection, ns: str, bot_id: str, name: str, now: float
    ) -> str | None:
        row = conn.execute(
            "SELECT owner, expires_at FROM leases WHERE ns = ? AND bot_id = ? AND name = ?",
            (ns, bot_id, name),
        ).fetchone()
        if row is None:
            return None
        if float(row[1]) <= now:
            conn.execute(
                "DELETE FROM leases WHERE ns = ? AND bot_id = ? AND name = ?", (ns, bot_id, name)
            )
            return None
        return str(row[0])

    def acquire_lease_sync(self, bot_id: str, name: str, *, owner: str, ttl: float) -> bool:
        validate_bot_id(bot_id)
        validate_name(name, "name")
        validate_owner(owner)
        life = validate_required_ttl(ttl)
        ns, now = self._db.ns, self._db.clock.time()

        def op(conn: sqlite3.Connection) -> bool:
            current = self._live_owner(conn, ns, bot_id, name, now)
            if current is not None and current != owner:
                return False
            conn.execute(
                "INSERT INTO leases (ns, bot_id, name, owner, expires_at) VALUES (?, ?, ?, ?, ?) "
                "ON CONFLICT (ns, bot_id, name) DO UPDATE SET owner = excluded.owner, "
                "expires_at = excluded.expires_at",
                (ns, bot_id, name, owner, now + life),
            )
            return True

        return self._db.run(op)

    def renew_lease_sync(self, bot_id: str, name: str, *, owner: str, ttl: float) -> bool:
        validate_bot_id(bot_id)
        validate_name(name, "name")
        validate_owner(owner)
        life = validate_required_ttl(ttl)
        ns, now = self._db.ns, self._db.clock.time()

        def op(conn: sqlite3.Connection) -> bool:
            if self._live_owner(conn, ns, bot_id, name, now) != owner:
                return False
            conn.execute(
                "UPDATE leases SET expires_at = ? WHERE ns = ? AND bot_id = ? AND name = ?",
                (now + life, ns, bot_id, name),
            )
            return True

        return self._db.run(op)

    def release_lease_sync(self, bot_id: str, name: str, *, owner: str) -> bool:
        validate_bot_id(bot_id)
        validate_name(name, "name")
        validate_owner(owner)
        ns, now = self._db.ns, self._db.clock.time()

        def op(conn: sqlite3.Connection) -> bool:
            if self._live_owner(conn, ns, bot_id, name, now) != owner:
                return False
            conn.execute(
                "DELETE FROM leases WHERE ns = ? AND bot_id = ? AND name = ?", (ns, bot_id, name)
            )
            return True

        return self._db.run(op)

    def lease_owner_sync(self, bot_id: str, name: str) -> str | None:
        validate_bot_id(bot_id)
        validate_name(name, "name")
        ns, now = self._db.ns, self._db.clock.time()
        return self._db.run(lambda conn: self._live_owner(conn, ns, bot_id, name, now))

    async def get(self, bot_id: str, key: str) -> str | None:
        return await asyncio.to_thread(self.get_sync, bot_id, key)

    async def set(self, bot_id: str, key: str, value: str, *, ttl: float | None = None) -> None:
        await asyncio.to_thread(self.set_sync, bot_id, key, value, ttl=ttl)

    async def delete(self, bot_id: str, key: str) -> None:
        await asyncio.to_thread(self.delete_sync, bot_id, key)

    async def acquire_lease(self, bot_id: str, name: str, *, owner: str, ttl: float) -> bool:
        return await asyncio.to_thread(self.acquire_lease_sync, bot_id, name, owner=owner, ttl=ttl)

    async def renew_lease(self, bot_id: str, name: str, *, owner: str, ttl: float) -> bool:
        return await asyncio.to_thread(self.renew_lease_sync, bot_id, name, owner=owner, ttl=ttl)

    async def release_lease(self, bot_id: str, name: str, *, owner: str) -> bool:
        return await asyncio.to_thread(self.release_lease_sync, bot_id, name, owner=owner)

    async def lease_owner(self, bot_id: str, name: str) -> str | None:
        return await asyncio.to_thread(self.lease_owner_sync, bot_id, name)


class SqliteEventQueue:
    """Durable at-least-once queue (survives restarts); ``put`` raises on any failure."""

    def __init__(
        self,
        db: _Database,
        *,
        max_items: int = DEFAULT_QUEUE_MAX_ITEMS,
        max_payload_bytes: int = DEFAULT_QUEUE_PAYLOAD_BYTES,
        retention: float = DEFAULT_QUEUE_RETENTION,
    ) -> None:
        if max_items < 1 or max_payload_bytes < 1:
            raise ValueError("max_items and max_payload_bytes must be >= 1")
        self._db = db
        self._max_items = max_items
        self._max_payload = max_payload_bytes
        self._retention = validate_required_ttl(retention, field="retention")

    def _expire(self, conn: sqlite3.Connection, bot_id: str, now: float) -> None:
        conn.execute(
            "DELETE FROM queue WHERE ns = ? AND bot_id = ? AND enqueued_at <= ?",
            (self._db.ns, bot_id, now - self._retention),
        )

    def put_sync(self, bot_id: str, payload: bytes | str) -> str:
        validate_bot_id(bot_id)
        data = validate_payload(payload, max_bytes=self._max_payload)
        ns, now = self._db.ns, self._db.clock.time()

        def op(conn: sqlite3.Connection) -> str:
            self._expire(conn, bot_id, now)
            row = conn.execute(
                "SELECT COUNT(*) FROM queue WHERE ns = ? AND bot_id = ?", (ns, bot_id)
            ).fetchone()
            if int(row[0]) >= self._max_items:
                raise QueueFullError(f"event queue is full ({self._max_items} items)")
            cur = conn.execute(
                "INSERT INTO queue (ns, bot_id, payload, enqueued_at, visible_at, attempts) "
                "VALUES (?, ?, ?, ?, ?, 0)",
                (ns, bot_id, data, now, now),
            )
            return str(cur.lastrowid)

        return self._db.run(op)

    def get_sync(
        self, bot_id: str, *, limit: int = 10, visibility_timeout: float = 30.0
    ) -> list[QueuedEvent]:
        validate_bot_id(bot_id)
        validate_limit(limit)
        hide = validate_required_ttl(visibility_timeout, field="visibility_timeout")
        ns, now = self._db.ns, self._db.clock.time()

        def op(conn: sqlite3.Connection) -> list[QueuedEvent]:
            self._expire(conn, bot_id, now)
            rows = conn.execute(
                "SELECT id, payload, enqueued_at, attempts FROM queue "
                "WHERE ns = ? AND bot_id = ? AND visible_at <= ? "
                "ORDER BY visible_at ASC, id ASC LIMIT ?",
                (ns, bot_id, now, limit),
            ).fetchall()
            conn.executemany(
                "UPDATE queue SET visible_at = ?, attempts = attempts + 1 WHERE id = ?",
                [(now + hide, row[0]) for row in rows],
            )
            return [
                QueuedEvent(str(row[0]), bot_id, bytes(row[1]), float(row[2]), int(row[3]) + 1)
                for row in rows
            ]

        return self._db.run(op)

    def ack_sync(self, bot_id: str, receipts: Sequence[str]) -> int:
        validate_bot_id(bot_id)
        ids = [int(r) for r in validate_receipts(receipts) if r.isdigit()]
        ns = self._db.ns

        def op(conn: sqlite3.Connection) -> int:
            removed = 0
            for rid in ids:
                removed += conn.execute(
                    "DELETE FROM queue WHERE id = ? AND ns = ? AND bot_id = ?", (rid, ns, bot_id)
                ).rowcount
            return removed

        return self._db.run(op)

    def nack_sync(self, bot_id: str, receipts: Sequence[str]) -> int:
        validate_bot_id(bot_id)
        ids = [int(r) for r in validate_receipts(receipts) if r.isdigit()]
        ns, now = self._db.ns, self._db.clock.time()

        def op(conn: sqlite3.Connection) -> int:
            released = 0
            for rid in ids:
                released += conn.execute(
                    "UPDATE queue SET visible_at = ? WHERE id = ? AND ns = ? AND bot_id = ?",
                    (now, rid, ns, bot_id),
                ).rowcount
            return released

        return self._db.run(op)

    def size_sync(self, bot_id: str) -> int:
        validate_bot_id(bot_id)
        ns, now = self._db.ns, self._db.clock.time()

        def op(conn: sqlite3.Connection) -> int:
            self._expire(conn, bot_id, now)
            row = conn.execute(
                "SELECT COUNT(*) FROM queue WHERE ns = ? AND bot_id = ?", (ns, bot_id)
            ).fetchone()
            return int(row[0])

        return self._db.run(op)

    async def put(self, bot_id: str, payload: bytes | str) -> str:
        return await asyncio.to_thread(self.put_sync, bot_id, payload)

    async def get(
        self, bot_id: str, *, limit: int = 10, visibility_timeout: float = 30.0
    ) -> list[QueuedEvent]:
        return await asyncio.to_thread(
            self.get_sync, bot_id, limit=limit, visibility_timeout=visibility_timeout
        )

    async def ack(self, bot_id: str, receipts: Sequence[str]) -> int:
        return await asyncio.to_thread(self.ack_sync, bot_id, receipts)

    async def nack(self, bot_id: str, receipts: Sequence[str]) -> int:
        return await asyncio.to_thread(self.nack_sync, bot_id, receipts)

    async def size(self, bot_id: str) -> int:
        return await asyncio.to_thread(self.size_sync, bot_id)


class SqliteStorage(Storage):
    """All four stores in one SQLite file (or ``":memory:"``).

    Args:
        path: database file (parent directories are created) or ``":memory:"``.
        namespace: key prefix; lets several applications share one file.
        busy_timeout: seconds to wait for a lock held by another process.
    """

    backend = "sqlite"

    def __init__(
        self,
        path: str | Path,
        *,
        namespace: str = "anarchy",
        clock: Clock | None = None,
        busy_timeout: float = 5.0,
        dedup_ttl: float = DEFAULT_DEDUP_TTL,
        dedup_capacity: int = DEFAULT_DEDUP_CAPACITY,
        queue_max_items: int = DEFAULT_QUEUE_MAX_ITEMS,
        queue_payload_bytes: int = DEFAULT_QUEUE_PAYLOAD_BYTES,
        queue_retention: float = DEFAULT_QUEUE_RETENTION,
    ) -> None:
        self._life = Lifecycle()
        self._db = _Database(
            path,
            namespace=namespace,
            clock=clock or SystemClock(),
            lifecycle=self._life,
            busy_timeout=busy_timeout,
        )
        self.cursors = SqliteCursorStore(self._db)
        self.dedup = SqliteDedupStore(self._db, ttl=dedup_ttl, capacity=dedup_capacity)
        self.state = SqliteStateStore(self._db)
        self.queue = SqliteEventQueue(
            self._db,
            max_items=queue_max_items,
            max_payload_bytes=queue_payload_bytes,
            retention=queue_retention,
        )

    def close(self) -> None:
        """Close the connection; further use raises :class:`StorageClosedError`."""
        if self._life.close():
            self._db.close()

    async def aclose(self) -> None:
        await asyncio.to_thread(self.close)
