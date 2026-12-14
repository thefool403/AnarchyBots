"""Redis-backed rate-limit backend for distributed workers (extra: ``AnarchyBots[redis]``).

Workers that run the **same bot** in several processes/containers share one set of buckets through
Redis, so the bot's quota is respected as a whole. The reservation of all buckets of a request is
**one Lua script**, hence atomic across any number of concurrent workers; it implements exactly the
algorithm of :class:`~AnarchyBots.rate_limits.memory.MemoryBackend` (the shared conformance tests
run against both).

* Time comes from the Redis server (``TIME``), never from the workers, so clock skew between hosts
  is irrelevant. ``server_time=False`` uses the caller's clock instead -- only for tests and
  single-host setups.
* State per bucket: a hash ``{key}`` (token balance, timestamp, cool-down) and a sorted set
  ``{key}:log`` (window log). Keys expire on their own once idle.
* Works with a synchronous client (``redis.Redis``) *and* an asyncio client
  (``redis.asyncio.Redis``); a sync client is driven from async code through a worker thread. An
  asyncio client cannot serve blocking calls (``supports_sync`` is false).
* **Redis Cluster**: all keys of one script call must hash to one slot; put a hash tag in the
  limiter namespace (``namespace="{anarchy}"``).
* Namespacing: keys contain the verified bot id (``<ns>:rl:bot:<bot_id>:<rule>``), so bots never see
  each other.
* The redis package is imported lazily; creating the backend from an existing client needs no import
  at all.

.. warning::

   A shared quota must be *respected*, not evaded: do not route a bot through several
   proxies/addresses to obtain more capacity -- the server enforces its limits regardless of how
   requests arrive.
"""

from __future__ import annotations

import asyncio
import inspect
import secrets
from typing import TYPE_CHECKING, Any

from AnarchyBots.exceptions import ConfigurationError
from AnarchyBots.rate_limits.protocols import BucketRequest, Grant, Reservation
from AnarchyBots.utils.optional import require

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence

    from AnarchyBots.rate_limits.rules import RateLimitRule

__all__ = ["RedisBackend"]

# Reserve: KEYS = [state, log] * n.  ARGV = now_ms|-1, min_wait_ms, max_wait_ms|-1, uid, n,
# then per bucket: burst, interval_ms, window_cap, window_ms, cost.   Returns {ok, wait_ms}.
_RESERVE_LUA = """
pcall(redis.replicate_commands)
local function fmt(x) return string.format('%.3f', x) end
local now
if ARGV[1] == '-1' then
  local t = redis.call('TIME')
  now = tonumber(t[1]) * 1000 + tonumber(t[2]) / 1000
else
  now = tonumber(ARGV[1])
end
local min_wait = tonumber(ARGV[2])
local max_wait = tonumber(ARGV[3])
local uid = ARGV[4]
local n = tonumber(ARGV[5])
local lower = now
if min_wait > 0 then lower = now + min_wait end
local tstar = lower
local tokens_at, ts_at = {}, {}
for i = 1, n do
  local o = 5 + (i - 1) * 5
  local burst = tonumber(ARGV[o + 1])
  local interval = tonumber(ARGV[o + 2])
  local cap = tonumber(ARGV[o + 3])
  local window = tonumber(ARGV[o + 4])
  local cost = tonumber(ARGV[o + 5])
  local sk = KEYS[2 * i - 1]
  local lk = KEYS[2 * i]
  local h = redis.call('HMGET', sk, 'tokens', 'ts', 'pen')
  local tokens = tonumber(h[1])
  local ts = tonumber(h[2])
  local pen = tonumber(h[3]) or 0
  if tokens == nil or ts == nil then tokens = burst; ts = now end
  local base = math.max(now, ts, pen)
  redis.call('ZREMRANGEBYSCORE', lk, '-inf', fmt(base - window))
  local lo = math.max(base, lower)
  local tk = math.min(burst, tokens + (lo - ts) / interval)
  local t = lo
  if tk + 1e-6 < cost then t = lo + (cost - tk) * interval end
  local need = cap - cost + 1
  local count = redis.call('ZCARD', lk)
  if count >= need then
    local e = redis.call('ZRANGE', lk, count - need, count - need, 'WITHSCORES')
    local tw = tonumber(e[2]) + window
    if tw > t then t = tw end
  end
  if t > tstar then tstar = t end
  tokens_at[i] = tokens
  ts_at[i] = ts
end
local wait = tstar - now
if wait < 0.001 then wait = 0 end
if max_wait >= 0 and wait > max_wait + 0.001 then
  return {'0', fmt(wait)}
end
for i = 1, n do
  local o = 5 + (i - 1) * 5
  local burst = tonumber(ARGV[o + 1])
  local interval = tonumber(ARGV[o + 2])
  local window = tonumber(ARGV[o + 4])
  local cost = tonumber(ARGV[o + 5])
  local sk = KEYS[2 * i - 1]
  local lk = KEYS[2 * i]
  local tokens = math.min(burst, tokens_at[i] + (tstar - ts_at[i]) / interval) - cost
  if tokens < 0 then tokens = 0 end
  redis.call('HSET', sk, 'tokens', fmt(tokens), 'ts', fmt(tstar))
  redis.call('ZREMRANGEBYSCORE', lk, '-inf', fmt(tstar - window))
  for k = 1, cost do
    redis.call('ZADD', lk, fmt(tstar), uid .. ':' .. k)
  end
  local ttl = math.ceil(math.max(window, burst * interval) + wait + 60000)
  redis.call('PEXPIRE', sk, ttl)
  redis.call('PEXPIRE', lk, ttl)
end
return {'1', fmt(wait)}
"""

# Release: KEYS = [state, log] * n.  ARGV = n, then per bucket: burst, cost, uid.  Idempotent:
# only entries that
# are really removed from the window log are refunded.
_RELEASE_LUA = """
local n = tonumber(ARGV[1])
for i = 1, n do
  local o = 1 + (i - 1) * 3
  local burst = tonumber(ARGV[o + 1])
  local cost = tonumber(ARGV[o + 2])
  local uid = ARGV[o + 3]
  local removed = 0
  for k = 1, cost do
    removed = removed + redis.call('ZREM', KEYS[2 * i], uid .. ':' .. k)
  end
  if removed > 0 then
    local tk = tonumber(redis.call('HGET', KEYS[2 * i - 1], 'tokens'))
    if tk ~= nil then
      local refunded = string.format('%.3f', math.min(burst, tk + removed))
      redis.call('HSET', KEYS[2 * i - 1], 'tokens', refunded)
    end
  end
end
return n
"""

# Penalize: KEYS = [state].  ARGV = now_ms|-1, duration_ms, burst.
_PENALIZE_LUA = """
pcall(redis.replicate_commands)
local now
if ARGV[1] == '-1' then
  local t = redis.call('TIME')
  now = tonumber(t[1]) * 1000 + tonumber(t[2]) / 1000
else
  now = tonumber(ARGV[1])
end
local duration = tonumber(ARGV[2])
local burst = tonumber(ARGV[3])
local h = redis.call('HMGET', KEYS[1], 'tokens', 'ts', 'pen')
local tokens = tonumber(h[1])
local ts = tonumber(h[2])
local pen = tonumber(h[3]) or 0
if tokens == nil or ts == nil then tokens = burst; ts = now end
local untl = now + duration
if untl > pen then pen = untl end
if untl > ts then ts = untl end
if tokens > 1 then tokens = 1 end
local f = function(x) return string.format('%.3f', x) end
redis.call('HSET', KEYS[1], 'tokens', f(tokens), 'ts', f(ts), 'pen', f(pen))
redis.call('PEXPIRE', KEYS[1], math.ceil(duration + 3600000))
return 1
"""


def _text(value: Any) -> str:
    return value.decode() if isinstance(value, (bytes, bytearray)) else str(value)


def _ms(seconds: float) -> str:
    return f"{seconds * 1000.0:.3f}"


class RedisBackend:
    """Distributed :class:`~AnarchyBots.rate_limits.protocols.RateLimitBackend` on Redis (see module
    docs).

    Args:
        client: A ``redis.Redis`` or ``redis.asyncio.Redis`` instance (or compatible, e.g.
            ``fakeredis``). The backend never closes a client it was given.
        server_time: Use the Redis server clock (default, required for real deployments).
        owns_client: Close ``client`` in :meth:`aclose` (set by :meth:`from_url`).
    """

    def __init__(self, client: Any, *, server_time: bool = True, owns_client: bool = False) -> None:
        self._client = client
        self._server_time = server_time
        self._owns_client = owns_client
        self._is_async = inspect.iscoroutinefunction(client.execute_command)
        self._reserve_script = client.register_script(_RESERVE_LUA)
        self._release_script = client.register_script(_RELEASE_LUA)
        self._penalize_script = client.register_script(_PENALIZE_LUA)

    @classmethod
    def from_url(cls, url: str, *, use_asyncio: bool = True, **kwargs: Any) -> RedisBackend:
        """Create a backend (and the client) from a Redis URL. The URL may contain a password: it is
        never logged.

        Raises:
            MissingDependencyError: the ``redis`` extra is not installed.
        """
        redis = require("redis", extra="redis", package="redis")
        if use_asyncio:
            aio = require("redis.asyncio", extra="redis", package="redis")
            client = aio.Redis.from_url(url, **kwargs)
        else:
            client = redis.Redis.from_url(url, **kwargs)
        return cls(client, owns_client=True)

    def __repr__(self) -> str:
        return f"RedisBackend(asyncio={self._is_async}, server_time={self._server_time})"

    @property
    def supports_sync(self) -> bool:
        return not self._is_async

    # -- argument building / result parsing -----------------------------------------------------

    def _reserve_args(
        self,
        requests: Sequence[BucketRequest],
        now: float,
        min_wait: float,
        max_wait: float | None,
    ) -> tuple[list[str], list[str], str]:
        n = len(requests)
        if n > 1 and len({r.key for r in requests}) != n:
            raise ValueError("duplicate bucket keys in one reservation")
        uid = secrets.token_hex(8)
        keys: list[str] = []
        argv: list[str] = [
            "-1" if self._server_time else _ms(now),
            _ms(max(0.0, min_wait)),
            "-1" if max_wait is None else _ms(max(0.0, max_wait)),
            uid,
            str(n),
        ]
        for req in requests:
            rule = req.rule
            if req.cost < 1 or req.cost > rule.burst or req.cost > rule.window_cap:
                raise ValueError(f"invalid cost {req.cost} for rule {rule.name!r}")
            keys.append(req.key)
            keys.append(f"{req.key}:log")
            argv += [
                str(rule.burst),
                _ms(rule.refill_interval),
                str(rule.window_cap),
                _ms(rule.window_seconds),
                str(req.cost),
            ]
        return keys, argv, uid

    @staticmethod
    def _parse(raw: Any, requests: Sequence[BucketRequest], uid: str) -> Reservation:
        ok = _text(raw[0]) == "1"
        wait = float(_text(raw[1])) / 1000.0
        if not ok:
            return Reservation(granted=False, wait=wait)
        grants = tuple(Grant(r.key, r.rule, r.cost, wait, uid) for r in requests)
        return Reservation(granted=True, wait=wait, grants=grants)

    @staticmethod
    def _release_args(grants: Sequence[Grant]) -> tuple[list[str], list[str]]:
        keys: list[str] = []
        argv: list[str] = [str(len(grants))]
        for g in grants:
            keys += [g.key, f"{g.key}:log"]
            argv += [str(g.rule.burst), str(g.cost), g.token or ""]
        return keys, argv

    def _penalize_args(
        self, key: str, rule: RateLimitRule, duration: float, now: float
    ) -> tuple[list[str], list[str]]:
        return [key], [
            "-1" if self._server_time else _ms(now),
            _ms(max(0.0, duration)),
            str(rule.burst),
        ]

    def _require_sync(self) -> None:
        if self._is_async:
            raise ConfigurationError(
                "this RedisBackend wraps an asyncio Redis client; use the async methods"
            )

    # -- async API ------------------------------------------------------------------------------

    async def _run(self, script: Any, keys: list[str], args: list[str]) -> Any:
        if self._is_async:
            return await script(keys=keys, args=args)
        return await asyncio.to_thread(script, keys=keys, args=args)

    async def reserve(
        self,
        requests: Sequence[BucketRequest],
        *,
        now: float,
        min_wait: float = 0.0,
        max_wait: float | None = None,
    ) -> Reservation:
        keys, argv, uid = self._reserve_args(requests, now, min_wait, max_wait)
        return self._parse(await self._run(self._reserve_script, keys, argv), requests, uid)

    async def release(self, grants: Sequence[Grant]) -> None:
        if not grants:
            return
        keys, argv = self._release_args(grants)
        await self._run(self._release_script, keys, argv)

    async def penalize(self, key: str, rule: RateLimitRule, *, duration: float, now: float) -> None:
        keys, argv = self._penalize_args(key, rule, duration, now)
        await self._run(self._penalize_script, keys, argv)

    async def stats(self) -> Mapping[str, Any]:
        return {"backend": "redis", "asyncio": self._is_async, "server_time": self._server_time}

    async def aclose(self) -> None:
        if not self._owns_client:
            return
        closer = getattr(self._client, "aclose", None) or getattr(self._client, "close", None)
        if closer is None:
            return
        result = closer()
        if inspect.isawaitable(result):
            await result

    # -- sync API -------------------------------------------------------------------------------

    def reserve_sync(
        self,
        requests: Sequence[BucketRequest],
        *,
        now: float,
        min_wait: float = 0.0,
        max_wait: float | None = None,
    ) -> Reservation:
        self._require_sync()
        keys, argv, uid = self._reserve_args(requests, now, min_wait, max_wait)
        return self._parse(self._reserve_script(keys=keys, args=argv), requests, uid)

    def release_sync(self, grants: Sequence[Grant]) -> None:
        self._require_sync()
        if not grants:
            return
        keys, argv = self._release_args(grants)
        self._release_script(keys=keys, args=argv)

    def penalize_sync(self, key: str, rule: RateLimitRule, *, duration: float, now: float) -> None:
        self._require_sync()
        keys, argv = self._penalize_args(key, rule, duration, now)
        self._penalize_script(keys=keys, args=argv)
