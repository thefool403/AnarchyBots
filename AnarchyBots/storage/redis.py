"""Redis storage (optional extra: ``pip install "AnarchyBots[redis]"``).

* Keys: ``{namespace}:{<bot_id>}:<kind>[:<name>]``. The braces are a Redis *hash tag*, so every key
  of one bot lives in the same cluster slot and multi-key Lua scripts stay atomic. ``bot_id`` and
  ``namespace`` are validated so they can never contain a separator, brace or glob character.
* Atomic primitives: dedup = ``SET key 1 NX PX ttl``; leases and the queue = small Lua scripts
  (compare-owner-then-act, bounded enqueue, visibility-timeout hand-out). Dedup/lease/state TTLs
  use the *server's* clock (``PX``); the queue's visibility/retention use the injected ``clock``
  (wall time) passed to the scripts, so deterministic tests are possible.
* Both ``redis.Redis`` (blocking ``*_sync`` methods) and ``redis.asyncio.Redis`` (``await``
  methods) are supported. Pass your own client(s) or a URL; with a URL the clients are created
  lazily and closed by :meth:`RedisStorage.close`. Injected clients are never closed here.
  An asyncio client is bound to the event loop that first used it.
* The dedup set is bounded by TTL only (no per-bot capacity), the queue by ``max_items``.
* Every Redis failure becomes a :class:`StorageUnavailableError` (the original is chained), so
  ``EventQueue.put`` always raises when an event was not durably stored.

Each operation is written **once** as a generator of commands; a tiny driver executes it with
either client flavour, so the sync and async paths cannot drift apart.
"""

from __future__ import annotations

import threading
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Final, TypeVar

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
from AnarchyBots.storage.errors import QueueFullError, StorageUnavailableError
from AnarchyBots.storage.protocols import QueuedEvent
from AnarchyBots.utils.clock import Clock, SystemClock
from AnarchyBots.utils.optional import require

if TYPE_CHECKING:
    from collections.abc import Generator, Sequence

    from pydantic import SecretStr

__all__ = ["RedisStorage"]

_T = TypeVar("_T")

# --------------------------------------------------------------------------- Lua scripts
_PURGE: Final = """
local function purge(age, vis, data, att, cutoff)
  local stale = redis.call('ZRANGEBYSCORE', age, '-inf', cutoff)
  for _, id in ipairs(stale) do
    redis.call('ZREM', age, id)
    redis.call('ZREM', vis, id)
    redis.call('HDEL', data, id)
    redis.call('HDEL', att, id)
  end
end
"""

_SCRIPTS: Final[dict[str, str]] = {
    # KEYS[1] lease key; ARGV owner, ttl_ms  -> 1 acquired/refreshed, 0 held by someone else
    "acquire": """
local cur = redis.call('GET', KEYS[1])
if cur == false or cur == ARGV[1] then
  redis.call('SET', KEYS[1], ARGV[1], 'PX', ARGV[2])
  return 1
end
return 0
""",
    # only the current owner may extend
    "renew": """
if redis.call('GET', KEYS[1]) == ARGV[1] then
  redis.call('PEXPIRE', KEYS[1], ARGV[2])
  return 1
end
return 0
""",
    "release": """
if redis.call('GET', KEYS[1]) == ARGV[1] then
  redis.call('DEL', KEYS[1])
  return 1
end
return 0
""",
    # KEYS vis, age, data, att, seq; ARGV payload, max_items, now_ms, retention_ms
    # -> receipt, or -1 when the queue is full
    "put": _PURGE
    + """
local now = tonumber(ARGV[3])
purge(KEYS[2], KEYS[1], KEYS[3], KEYS[4], now - tonumber(ARGV[4]))
if redis.call('ZCARD', KEYS[2]) >= tonumber(ARGV[2]) then
  return -1
end
local id = string.format('%020d', redis.call('INCR', KEYS[5]))
redis.call('HSET', KEYS[3], id, ARGV[1])
redis.call('ZADD', KEYS[1], now, id)
redis.call('ZADD', KEYS[2], now, id)
return id
""",
    # KEYS vis, age, data, att; ARGV now_ms, limit, hide_ms, retention_ms
    # -> [[id, payload, enq_ms, attempts], ...]
    "get": _PURGE
    + """
local now = tonumber(ARGV[1])
purge(KEYS[2], KEYS[1], KEYS[3], KEYS[4], now - tonumber(ARGV[4]))
local ids = redis.call('ZRANGEBYSCORE', KEYS[1], '-inf', now, 'LIMIT', 0, tonumber(ARGV[2]))
local out = {}
for _, id in ipairs(ids) do
  redis.call('ZADD', KEYS[1], now + tonumber(ARGV[3]), id)
  local attempts = redis.call('HINCRBY', KEYS[4], id, 1)
  out[#out + 1] = {id, redis.call('HGET', KEYS[3], id), redis.call('ZSCORE', KEYS[2], id), attempts}
end
return out
""",
    # KEYS vis, age, data, att ; ARGV id... -> removed count
    "ack": """
local removed = 0
for _, id in ipairs(ARGV) do
  if redis.call('ZREM', KEYS[2], id) == 1 then
    removed = removed + 1
    redis.call('ZREM', KEYS[1], id)
    redis.call('HDEL', KEYS[3], id)
    redis.call('HDEL', KEYS[4], id)
  end
end
return removed
""",
    # KEYS vis, age ; ARGV now_ms, id... -> released count
    "nack": """
local released = 0
local now = tonumber(ARGV[1])
for i = 2, #ARGV do
  if redis.call('ZSCORE', KEYS[2], ARGV[i]) then
    redis.call('ZADD', KEYS[1], now, ARGV[i])
    released = released + 1
  end
end
return released
""",
    # KEYS vis, age, data, att ; ARGV now_ms, retention_ms -> live item count
    "size": _PURGE
    + """
purge(KEYS[2], KEYS[1], KEYS[3], KEYS[4], tonumber(ARGV[1]) - tonumber(ARGV[2]))
return redis.call('ZCARD', KEYS[2])
""",
}


@dataclass(frozen=True, slots=True)
class _Call:
    """One Redis command or script invocation, independent of the client flavour."""

    kind: str  # "get" | "set" | "delete" | "script" | "scan"
    keys: tuple[str, ...] = ()
    args: tuple[Any, ...] = ()
    script: str = ""


def _text(value: object) -> str | None:
    if value is None:
        return None
    if isinstance(value, (bytes, bytearray)):
        return bytes(value).decode("utf-8")
    return str(value)


def _ms(seconds: float) -> int:
    return max(1, round(seconds * 1000))


class _Backend:
    """Key layout, command generators and the two drivers (sync / async)."""

    def __init__(
        self,
        *,
        url: SecretStr | str | None,
        client: Any,
        async_client: Any,
        namespace: str,
        clock: Clock,
        lifecycle: Lifecycle,
    ) -> None:
        self.ns = validate_namespace(namespace)
        self.clock = clock
        self.life = lifecycle
        self._url = url
        self._sync: Any = client
        self._async: Any = async_client
        self._own_sync = False
        self._own_async = False
        self._lock = threading.Lock()
        self._sync_scripts: dict[str, Any] = {}
        self._async_scripts: dict[str, Any] = {}
        if url is None and client is None and async_client is None:
            raise ConfigurationError("RedisStorage needs a url, a client or an async_client")

    # ---- clients
    @staticmethod
    def _url_text(url: SecretStr | str) -> str:
        return url if isinstance(url, str) else url.get_secret_value()

    def sync_client(self) -> Any:
        with self._lock:
            if self._sync is None:
                if self._url is None:
                    raise ConfigurationError("no synchronous redis client configured")
                redis = require("redis", extra="redis")
                self._sync = redis.Redis.from_url(self._url_text(self._url))
                self._own_sync = True
            return self._sync

    def async_client(self) -> Any:
        with self._lock:
            if self._async is None:
                if self._url is None:
                    raise ConfigurationError("no asyncio redis client configured")
                aredis = require("redis.asyncio", extra="redis", package="redis")
                self._async = aredis.Redis.from_url(self._url_text(self._url))
                self._own_async = True
            return self._async

    def _redis_error(self) -> type[BaseException]:
        try:
            return require("redis.exceptions", extra="redis", package="redis").RedisError  # type: ignore[no-any-return]
        except ConfigurationError:  # pragma: no cover - only if redis vanished at runtime
            return OSError

    # ---- drivers
    def _wrap(self, exc: BaseException) -> StorageUnavailableError:
        return StorageUnavailableError(f"redis operation failed: {type(exc).__name__}")

    def run_sync(self, op: Generator[_Call, Any, _T]) -> _T:
        self.life.check()
        client = self.sync_client()
        err = self._redis_error()
        try:
            call = next(op)
            while True:
                result = self._exec_sync(client, call)
                call = op.send(result)
        except StopIteration as stop:
            return stop.value  # type: ignore[no-any-return]
        except err as exc:
            raise self._wrap(exc) from exc

    async def run_async(self, op: Generator[_Call, Any, _T]) -> _T:
        self.life.check()
        client = self.async_client()
        err = self._redis_error()
        try:
            call = next(op)
            while True:
                result = await self._exec_async(client, call)
                call = op.send(result)
        except StopIteration as stop:
            return stop.value  # type: ignore[no-any-return]
        except err as exc:
            raise self._wrap(exc) from exc

    def _exec_sync(self, client: Any, call: _Call) -> Any:
        if call.kind == "get":
            return client.get(call.keys[0])
        if call.kind == "set":
            value, px, nx = call.args
            return client.set(call.keys[0], value, px=px, nx=nx)
        if call.kind == "delete":
            return client.delete(*call.keys) if call.keys else 0
        if call.kind == "scan":
            return list(client.scan_iter(match=call.args[0], count=500))
        script = self._sync_scripts.get(call.script)
        if script is None:
            script = self._sync_scripts[call.script] = client.register_script(_SCRIPTS[call.script])
        return script(keys=list(call.keys), args=list(call.args))

    async def _exec_async(self, client: Any, call: _Call) -> Any:
        if call.kind == "get":
            return await client.get(call.keys[0])
        if call.kind == "set":
            value, px, nx = call.args
            return await client.set(call.keys[0], value, px=px, nx=nx)
        if call.kind == "delete":
            return await client.delete(*call.keys) if call.keys else 0
        if call.kind == "scan":
            return [key async for key in client.scan_iter(match=call.args[0], count=500)]
        script = self._async_scripts.get(call.script)
        if script is None:
            script = self._async_scripts[call.script] = client.register_script(
                _SCRIPTS[call.script]
            )
        return await script(keys=list(call.keys), args=list(call.args))

    # ---- keys
    def base(self, bot_id: str) -> str:
        return f"{self.ns}:{{{bot_id}}}"

    def queue_keys(self, bot_id: str) -> tuple[str, str, str, str]:
        base = self.base(bot_id)
        return (f"{base}:q:vis", f"{base}:q:age", f"{base}:q:data", f"{base}:q:att")

    # ---- lifecycle
    def close_sync(self) -> None:
        """Close the blocking client if (and only if) this storage created it."""
        with self._lock:
            owned = self._sync if self._own_sync else None
            if self._own_sync:
                self._sync = None
        if owned is not None:
            owned.close()

    async def close_async(self) -> None:
        """Close both clients this storage created; injected ones stay open."""
        with self._lock:
            owned = self._async if self._own_async else None
            if self._own_async:
                self._async = None
        if owned is not None:
            await owned.aclose()
        self.close_sync()


class RedisCursorStore:
    """Events cursors as plain Redis strings."""

    def __init__(self, backend: _Backend) -> None:
        self._b = backend

    def _get(self, bot_id: str) -> Generator[_Call, Any, str | None]:
        return _gen_get(self._b.base(validate_bot_id(bot_id)) + ":cursor")

    def _set(self, bot_id: str, cursor: str) -> Generator[_Call, Any, None]:
        validate_bot_id(bot_id)
        validate_cursor(cursor)
        key = self._b.base(bot_id) + ":cursor"
        yield _Call("set", (key,), (cursor, None, False))

    def _delete(self, bot_id: str) -> Generator[_Call, Any, None]:
        validate_bot_id(bot_id)
        yield _Call("delete", (self._b.base(bot_id) + ":cursor",))

    def get_sync(self, bot_id: str) -> str | None:
        return self._b.run_sync(self._get(bot_id))

    def set_sync(self, bot_id: str, cursor: str) -> None:
        self._b.run_sync(self._set(bot_id, cursor))

    def delete_sync(self, bot_id: str) -> None:
        self._b.run_sync(self._delete(bot_id))

    async def get(self, bot_id: str) -> str | None:
        return await self._b.run_async(self._get(bot_id))

    async def set(self, bot_id: str, cursor: str) -> None:
        await self._b.run_async(self._set(bot_id, cursor))

    async def delete(self, bot_id: str) -> None:
        await self._b.run_async(self._delete(bot_id))


def _gen_get(key: str) -> Generator[_Call, Any, str | None]:
    raw = yield _Call("get", (key,))
    return _text(raw)


class RedisDedupStore:
    """Dedup marks as ``SET NX PX`` keys (atomic across any number of workers)."""

    def __init__(self, backend: _Backend, *, ttl: float = DEFAULT_DEDUP_TTL) -> None:
        self._b = backend
        self._ttl = validate_required_ttl(ttl)

    def _seen(self, bot_id: str, event_id: str, ttl: float | None) -> Generator[_Call, Any, bool]:
        validate_bot_id(bot_id)
        validate_event_id(event_id)
        life = self._ttl if ttl is None else validate_required_ttl(ttl)
        key = f"{self._b.base(bot_id)}:dd:{event_id}"
        created = yield _Call("set", (key,), (b"1", _ms(life), True))
        return not created

    def _forget(self, bot_id: str, event_id: str) -> Generator[_Call, Any, None]:
        validate_bot_id(bot_id)
        validate_event_id(event_id)
        yield _Call("delete", (f"{self._b.base(bot_id)}:dd:{event_id}",))

    def _clear(self, bot_id: str) -> Generator[_Call, Any, None]:
        validate_bot_id(bot_id)
        keys = yield _Call("scan", args=(f"{self._b.base(bot_id)}:dd:*",))
        for start in range(0, len(keys), 500):
            yield _Call("delete", tuple(_text(k) or "" for k in keys[start : start + 500]))

    def seen_sync(self, bot_id: str, event_id: str, *, ttl: float | None = None) -> bool:
        return self._b.run_sync(self._seen(bot_id, event_id, ttl))

    def forget_sync(self, bot_id: str, event_id: str) -> None:
        self._b.run_sync(self._forget(bot_id, event_id))

    def clear_sync(self, bot_id: str) -> None:
        self._b.run_sync(self._clear(bot_id))

    async def seen(self, bot_id: str, event_id: str, *, ttl: float | None = None) -> bool:
        return await self._b.run_async(self._seen(bot_id, event_id, ttl))

    async def forget(self, bot_id: str, event_id: str) -> None:
        await self._b.run_async(self._forget(bot_id, event_id))

    async def clear(self, bot_id: str) -> None:
        await self._b.run_async(self._clear(bot_id))


class RedisStateStore:
    """Runtime state (``SET PX``) and owner-token leases (Lua compare-and-act)."""

    def __init__(self, backend: _Backend) -> None:
        self._b = backend

    def _get(self, bot_id: str, key: str) -> Generator[_Call, Any, str | None]:
        validate_bot_id(bot_id)
        validate_name(key)
        return _gen_get(f"{self._b.base(bot_id)}:st:{key}")

    def _set(
        self, bot_id: str, key: str, value: str, ttl: float | None
    ) -> Generator[_Call, Any, None]:
        validate_bot_id(bot_id)
        validate_name(key)
        validate_state_value(value)
        life = validate_ttl(ttl)
        yield _Call(
            "set",
            (f"{self._b.base(bot_id)}:st:{key}",),
            (value, None if life is None else _ms(life), False),
        )

    def _delete(self, bot_id: str, key: str) -> Generator[_Call, Any, None]:
        validate_bot_id(bot_id)
        validate_name(key)
        yield _Call("delete", (f"{self._b.base(bot_id)}:st:{key}",))

    def _lease(
        self, script: str, bot_id: str, name: str, owner: str, ttl: float | None
    ) -> Generator[_Call, Any, bool]:
        validate_bot_id(bot_id)
        validate_name(name, "name")
        validate_owner(owner)
        args: tuple[Any, ...] = (owner,)
        if ttl is not None:
            args = (owner, _ms(validate_required_ttl(ttl)))
        result = yield _Call("script", (f"{self._b.base(bot_id)}:ls:{name}",), args, script=script)
        return bool(int(result))

    def _owner(self, bot_id: str, name: str) -> Generator[_Call, Any, str | None]:
        validate_bot_id(bot_id)
        validate_name(name, "name")
        return _gen_get(f"{self._b.base(bot_id)}:ls:{name}")

    def get_sync(self, bot_id: str, key: str) -> str | None:
        return self._b.run_sync(self._get(bot_id, key))

    def set_sync(self, bot_id: str, key: str, value: str, *, ttl: float | None = None) -> None:
        self._b.run_sync(self._set(bot_id, key, value, ttl))

    def delete_sync(self, bot_id: str, key: str) -> None:
        self._b.run_sync(self._delete(bot_id, key))

    def acquire_lease_sync(self, bot_id: str, name: str, *, owner: str, ttl: float) -> bool:
        return self._b.run_sync(self._lease("acquire", bot_id, name, owner, ttl))

    def renew_lease_sync(self, bot_id: str, name: str, *, owner: str, ttl: float) -> bool:
        return self._b.run_sync(self._lease("renew", bot_id, name, owner, ttl))

    def release_lease_sync(self, bot_id: str, name: str, *, owner: str) -> bool:
        return self._b.run_sync(self._lease("release", bot_id, name, owner, None))

    def lease_owner_sync(self, bot_id: str, name: str) -> str | None:
        return self._b.run_sync(self._owner(bot_id, name))

    async def get(self, bot_id: str, key: str) -> str | None:
        return await self._b.run_async(self._get(bot_id, key))

    async def set(self, bot_id: str, key: str, value: str, *, ttl: float | None = None) -> None:
        await self._b.run_async(self._set(bot_id, key, value, ttl))

    async def delete(self, bot_id: str, key: str) -> None:
        await self._b.run_async(self._delete(bot_id, key))

    async def acquire_lease(self, bot_id: str, name: str, *, owner: str, ttl: float) -> bool:
        return await self._b.run_async(self._lease("acquire", bot_id, name, owner, ttl))

    async def renew_lease(self, bot_id: str, name: str, *, owner: str, ttl: float) -> bool:
        return await self._b.run_async(self._lease("renew", bot_id, name, owner, ttl))

    async def release_lease(self, bot_id: str, name: str, *, owner: str) -> bool:
        return await self._b.run_async(self._lease("release", bot_id, name, owner, None))

    async def lease_owner(self, bot_id: str, name: str) -> str | None:
        return await self._b.run_async(self._owner(bot_id, name))


class RedisEventQueue:
    """Durable at-least-once queue built from a sorted set (visibility) + hash (payload)."""

    def __init__(
        self,
        backend: _Backend,
        *,
        max_items: int = DEFAULT_QUEUE_MAX_ITEMS,
        max_payload_bytes: int = DEFAULT_QUEUE_PAYLOAD_BYTES,
        retention: float = DEFAULT_QUEUE_RETENTION,
    ) -> None:
        if max_items < 1 or max_payload_bytes < 1:
            raise ValueError("max_items and max_payload_bytes must be >= 1")
        self._b = backend
        self._max_items = max_items
        self._max_payload = max_payload_bytes
        self._retention_ms = _ms(validate_required_ttl(retention, field="retention"))

    def _now_ms(self) -> int:
        return int(self._b.clock.time() * 1000)

    def _put(self, bot_id: str, payload: bytes | str) -> Generator[_Call, Any, str]:
        validate_bot_id(bot_id)
        data = validate_payload(payload, max_bytes=self._max_payload)
        keys = (*self._b.queue_keys(bot_id), f"{self._b.base(bot_id)}:q:seq")
        result = yield _Call(
            "script",
            keys,
            (data, self._max_items, self._now_ms(), self._retention_ms),
            script="put",
        )
        text = _text(result)
        if text is None or text == "-1":
            raise QueueFullError(f"event queue is full ({self._max_items} items)")
        return text

    def _get(
        self, bot_id: str, limit: int, visibility_timeout: float
    ) -> Generator[_Call, Any, list[QueuedEvent]]:
        validate_bot_id(bot_id)
        validate_limit(limit)
        hide = validate_required_ttl(visibility_timeout, field="visibility_timeout")
        rows: list[list[Any]] = (
            yield _Call(
                "script",
                self._b.queue_keys(bot_id),
                (self._now_ms(), limit, _ms(hide), self._retention_ms),
                script="get",
            )
        ) or []
        out: list[QueuedEvent] = []
        for row in rows:
            receipt, payload, enq_ms, attempts = row
            out.append(
                QueuedEvent(
                    _text(receipt) or "",
                    bot_id,
                    bytes(payload or b""),
                    float(_text(enq_ms) or 0) / 1000.0,
                    int(attempts),
                )
            )
        return out

    def _ack(self, bot_id: str, receipts: Sequence[str]) -> Generator[_Call, Any, int]:
        validate_bot_id(bot_id)
        ids = validate_receipts(receipts)
        if not ids:
            return 0
        removed = yield _Call("script", self._b.queue_keys(bot_id), tuple(ids), script="ack")
        return int(removed)

    def _nack(self, bot_id: str, receipts: Sequence[str]) -> Generator[_Call, Any, int]:
        validate_bot_id(bot_id)
        ids = validate_receipts(receipts)
        if not ids:
            return 0
        vis, age, _, _ = self._b.queue_keys(bot_id)
        released = yield _Call("script", (vis, age), (self._now_ms(), *ids), script="nack")
        return int(released)

    def _size(self, bot_id: str) -> Generator[_Call, Any, int]:
        validate_bot_id(bot_id)
        count = yield _Call(
            "script",
            self._b.queue_keys(bot_id),
            (self._now_ms(), self._retention_ms),
            script="size",
        )
        return int(count)

    def put_sync(self, bot_id: str, payload: bytes | str) -> str:
        return self._b.run_sync(self._put(bot_id, payload))

    def get_sync(
        self, bot_id: str, *, limit: int = 10, visibility_timeout: float = 30.0
    ) -> list[QueuedEvent]:
        return self._b.run_sync(self._get(bot_id, limit, visibility_timeout))

    def ack_sync(self, bot_id: str, receipts: Sequence[str]) -> int:
        return self._b.run_sync(self._ack(bot_id, receipts))

    def nack_sync(self, bot_id: str, receipts: Sequence[str]) -> int:
        return self._b.run_sync(self._nack(bot_id, receipts))

    def size_sync(self, bot_id: str) -> int:
        return self._b.run_sync(self._size(bot_id))

    async def put(self, bot_id: str, payload: bytes | str) -> str:
        return await self._b.run_async(self._put(bot_id, payload))

    async def get(
        self, bot_id: str, *, limit: int = 10, visibility_timeout: float = 30.0
    ) -> list[QueuedEvent]:
        return await self._b.run_async(self._get(bot_id, limit, visibility_timeout))

    async def ack(self, bot_id: str, receipts: Sequence[str]) -> int:
        return await self._b.run_async(self._ack(bot_id, receipts))

    async def nack(self, bot_id: str, receipts: Sequence[str]) -> int:
        return await self._b.run_async(self._nack(bot_id, receipts))

    async def size(self, bot_id: str) -> int:
        return await self._b.run_async(self._size(bot_id))


class RedisStorage(Storage):
    """All four stores on Redis. Pass a ``url`` (SecretStr or str) and/or ready-made clients.

    Args:
        url: ``redis://`` / ``rediss://`` / ``unix://`` URL; clients are created lazily.
        client: an existing blocking ``redis.Redis`` (used by the ``*_sync`` methods).
        async_client: an existing ``redis.asyncio.Redis`` (used by the ``await`` methods).
        namespace: key prefix (``StorageConfig.namespace_prefix``).
    """

    backend = "redis"

    def __init__(
        self,
        url: SecretStr | str | None = None,
        *,
        client: Any = None,
        async_client: Any = None,
        namespace: str = "anarchy",
        clock: Clock | None = None,
        dedup_ttl: float = DEFAULT_DEDUP_TTL,
        dedup_capacity: int = DEFAULT_DEDUP_CAPACITY,  # parity only; the TTL bounds Redis
        queue_max_items: int = DEFAULT_QUEUE_MAX_ITEMS,
        queue_payload_bytes: int = DEFAULT_QUEUE_PAYLOAD_BYTES,
        queue_retention: float = DEFAULT_QUEUE_RETENTION,
    ) -> None:
        del dedup_capacity
        self._life = Lifecycle()
        self._backend = _Backend(
            url=url,
            client=client,
            async_client=async_client,
            namespace=namespace,
            clock=clock or SystemClock(),
            lifecycle=self._life,
        )
        self.cursors = RedisCursorStore(self._backend)
        self.dedup = RedisDedupStore(self._backend, ttl=dedup_ttl)
        self.state = RedisStateStore(self._backend)
        self.queue = RedisEventQueue(
            self._backend,
            max_items=queue_max_items,
            max_payload_bytes=queue_payload_bytes,
            retention=queue_retention,
        )

    def close(self) -> None:
        """Close clients this storage created (injected clients are left open)."""
        if self._life.close():
            self._backend.close_sync()

    async def aclose(self) -> None:
        if self._life.close():
            await self._backend.close_async()
