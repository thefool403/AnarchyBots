"""Redis-backend specifics (fakeredis): key layout, atomic scripts, client ownership, failures."""

from __future__ import annotations

import json
from typing import Any

import fakeredis
import fakeredis.aioredis
import pytest
import redis
from pydantic import SecretStr

from AnarchyBots.exceptions import ConfigurationError, MissingDependencyError
from AnarchyBots.storage import QueueFullError, StorageUnavailableError
from AnarchyBots.storage.redis import RedisStorage
from AnarchyBots.testing.clock import FakeClock

BOT = "6f1c2b9e-3d4a-4e5f-8a7b-1c2d3e4f5a6b"


@pytest.fixture
def server() -> fakeredis.FakeServer:
    return fakeredis.FakeServer()


@pytest.fixture
def storage(server: fakeredis.FakeServer) -> RedisStorage:
    return RedisStorage(
        client=fakeredis.FakeRedis(server=server),
        async_client=fakeredis.aioredis.FakeRedis(server=server),
        clock=FakeClock(),
        namespace="tests",
    )


def all_keys(server: fakeredis.FakeServer) -> list[str]:
    return sorted(k.decode() for k in fakeredis.FakeRedis(server=server).keys("*"))


def test_keys_use_namespace_and_a_hash_tag_per_bot(storage: RedisStorage, server) -> None:
    storage.cursors.set_sync(BOT, "5")
    storage.dedup.seen_sync(BOT, "evt-1")
    storage.state.set_sync(BOT, "k", "v")
    storage.state.acquire_lease_sync(BOT, "poller", owner="o1", ttl=30)
    storage.queue.put_sync(BOT, b"{}")
    keys = all_keys(server)
    prefix = f"tests:{{{BOT}}}:"
    assert keys
    assert all(k.startswith(prefix) for k in keys)
    assert f"{prefix}cursor" in keys
    assert f"{prefix}dd:evt-1" in keys
    assert f"{prefix}st:k" in keys
    assert f"{prefix}ls:poller" in keys


def test_everything_is_removed_after_ack_and_expiry(storage: RedisStorage, server) -> None:
    receipt = storage.queue.put_sync(BOT, b"{}")
    storage.queue.get_sync(BOT)
    storage.queue.ack_sync(BOT, [receipt])
    leftovers = [k for k in all_keys(server) if k.endswith(("q:vis", "q:age", "q:data", "q:att"))]
    assert leftovers == []  # no orphaned payloads or bookkeeping once acked


def test_retention_purge_also_removes_payload_and_bookkeeping(server) -> None:
    clock = FakeClock()
    st = RedisStorage(client=fakeredis.FakeRedis(server=server), clock=clock, queue_retention=50)
    st.queue.put_sync(BOT, b"{}")
    st.queue.get_sync(BOT)  # creates attempts bookkeeping
    clock.advance(60)
    assert st.queue.size_sync(BOT) == 0
    assert [k for k in all_keys(server) if ":q:" in k and not k.endswith(":q:seq")] == []


def test_lease_value_is_the_owner_token_with_a_ttl(storage: RedisStorage, server) -> None:
    storage.state.acquire_lease_sync(BOT, "poller", owner="owner-1", ttl=45)
    raw = fakeredis.FakeRedis(server=server)
    key = f"tests:{{{BOT}}}:ls:poller"
    assert raw.get(key) == b"owner-1"
    assert 40_000 < raw.pttl(key) <= 45_000


def test_dedup_key_has_a_ttl(storage: RedisStorage, server) -> None:
    storage.dedup.seen_sync(BOT, "evt", ttl=120)
    raw = fakeredis.FakeRedis(server=server)
    assert 100_000 < raw.pttl(f"tests:{{{BOT}}}:dd:evt") <= 120_000


def test_clear_removes_more_keys_than_one_scan_batch(storage: RedisStorage, server) -> None:
    for i in range(1200):
        storage.dedup.seen_sync(BOT, f"e{i}")
    storage.dedup.seen_sync("another-bot", "keep")
    storage.dedup.clear_sync(BOT)
    assert all_keys(server) == ["tests:{another-bot}:dd:keep"]


def test_receipts_are_zero_padded_so_fifo_survives_numeric_rollover(storage: RedisStorage) -> None:
    receipts = [storage.queue.put_sync(BOT, str(i).encode()) for i in range(12)]
    assert receipts == sorted(receipts)
    assert all(len(r) == 20 and r.isdigit() for r in receipts)
    order = [int(i.payload) for i in storage.queue.get_sync(BOT, limit=12)]
    assert order == list(range(12))  # "10" must not sort before "9"


def test_enqueued_at_is_reported_in_seconds(storage: RedisStorage) -> None:
    storage.queue.put_sync(BOT, b"{}")
    (item,) = storage.queue.get_sync(BOT)
    assert item.enqueued_at == pytest.approx(FakeClock().time(), abs=1)


# --------------------------------------------------------------------------- clients
def test_requires_some_way_to_reach_redis() -> None:
    with pytest.raises(ConfigurationError):
        RedisStorage()


def test_missing_flavour_is_a_configuration_error(server) -> None:
    import asyncio

    only_sync = RedisStorage(client=fakeredis.FakeRedis(server=server))
    with pytest.raises(ConfigurationError, match="asyncio"):
        asyncio.run(only_sync.cursors.get(BOT))
    only_async = RedisStorage(async_client=fakeredis.aioredis.FakeRedis(server=server))
    with pytest.raises(ConfigurationError, match="synchronous"):
        only_async.cursors.get_sync(BOT)


class _SpyRedis(fakeredis.FakeRedis):
    """Records whether it was closed."""

    closed = False

    def close(self, *args: Any, **kwargs: Any) -> None:
        self.closed = True
        super().close(*args, **kwargs)


def test_url_creates_lazy_clients_and_close_closes_only_those(monkeypatch, server) -> None:
    created: list[tuple[str, _SpyRedis]] = []

    def from_url(url: str, **kw: Any) -> _SpyRedis:
        client = _SpyRedis(server=server)
        created.append((url, client))
        return client

    monkeypatch.setattr(redis.Redis, "from_url", staticmethod(from_url))
    secret_url = SecretStr("redis://:hunter2@cache.internal:6379/3")
    st = RedisStorage(secret_url, namespace="lazy")
    assert created == []  # nothing connected yet
    st.cursors.set_sync(BOT, "1")
    assert created[0][0] == "redis://:hunter2@cache.internal:6379/3"
    st.cursors.get_sync(BOT)
    assert len(created) == 1  # reused
    assert "hunter2" not in repr(st)
    assert "hunter2" not in str(st)
    st.close()
    st.close()
    assert created[0][1].closed is True


async def test_async_url_client_is_created_lazily_and_closed(monkeypatch, server) -> None:
    import redis.asyncio as aredis

    made: list[Any] = []

    def from_url(url: str, **kw: Any) -> Any:
        client = fakeredis.aioredis.FakeRedis(server=server)
        made.append(client)
        return client

    monkeypatch.setattr(aredis.Redis, "from_url", staticmethod(from_url))
    st = RedisStorage("redis://localhost:6379/0")
    await st.cursors.set(BOT, "7")
    assert await st.cursors.get(BOT) == "7"
    assert len(made) == 1
    await st.aclose()
    await st.aclose()


async def test_injected_clients_are_not_closed(server) -> None:
    sync_client = fakeredis.FakeRedis(server=server)
    async_client = fakeredis.aioredis.FakeRedis(server=server)
    st = RedisStorage(client=sync_client, async_client=async_client)
    await st.aclose()
    assert sync_client.ping() is True
    assert await async_client.ping() is True
    await async_client.aclose()


def test_missing_redis_package_gives_an_actionable_error(monkeypatch) -> None:
    import AnarchyBots.storage.redis as module

    def boom(*a: Any, **k: Any) -> Any:
        raise MissingDependencyError(extra="redis", package="redis")

    monkeypatch.setattr(module, "require", boom)
    st = RedisStorage("redis://localhost:6379/0")
    with pytest.raises(MissingDependencyError) as exc:
        st.cursors.get_sync(BOT)
    assert "AnarchyBots[redis]" in str(exc.value)


# --------------------------------------------------------------------------- failures
class _Broken:
    """A redis client whose every call fails like a dropped connection."""

    def __getattr__(self, name: str) -> Any:
        def fail(*a: Any, **k: Any) -> Any:
            raise redis.exceptions.ConnectionError("Error 111 connecting to secret-host:6379")

        return fail


def test_redis_errors_become_storage_unavailable_without_leaking_details() -> None:
    st = RedisStorage(client=_Broken())
    with pytest.raises(StorageUnavailableError) as exc:
        st.cursors.get_sync(BOT)
    assert "secret-host" not in str(exc.value)
    assert isinstance(exc.value.__cause__, redis.exceptions.ConnectionError)


def test_put_raises_when_redis_is_down() -> None:
    st = RedisStorage(client=_Broken())
    with pytest.raises(StorageUnavailableError):
        st.queue.put_sync(BOT, b"{}")  # the HTTP layer must not ack this delivery


async def test_async_redis_errors_become_storage_unavailable() -> None:
    class BrokenAsync:
        def register_script(self, source: str) -> Any:
            async def call(**kw: Any) -> Any:
                raise redis.exceptions.TimeoutError("timed out")

            return call

        async def set(self, *a: Any, **k: Any) -> Any:
            raise redis.exceptions.ConnectionError("down")

    st = RedisStorage(async_client=BrokenAsync())
    with pytest.raises(StorageUnavailableError):
        await st.queue.put(BOT, b"{}")
    with pytest.raises(StorageUnavailableError):
        await st.dedup.seen(BOT, "e")


def test_full_queue_is_decided_atomically_inside_the_script(server) -> None:
    st = RedisStorage(
        client=fakeredis.FakeRedis(server=server), clock=FakeClock(), queue_max_items=2
    )
    st.queue.put_sync(BOT, b"1")
    st.queue.put_sync(BOT, b"2")
    with pytest.raises(QueueFullError):
        st.queue.put_sync(BOT, b"3")
    assert [i.payload for i in st.queue.get_sync(BOT)] == [b"1", b"2"]


def test_payload_roundtrip_is_binary_safe(storage: RedisStorage) -> None:
    raw = json.dumps({"text": "héllo ✓", "n": [1, 2]}).encode()
    storage.queue.put_sync(BOT, raw)
    (item,) = storage.queue.get_sync(BOT)
    assert item.payload == raw


def test_constructor_bounds_and_empty_receipt_lists(storage: RedisStorage) -> None:
    from AnarchyBots.storage.redis import RedisEventQueue

    with pytest.raises(ValueError, match="max_items"):
        RedisEventQueue(storage._backend, max_items=0)
    assert storage.queue.nack_sync(BOT, []) == 0
    assert storage.queue.ack_sync(BOT, []) == 0


def test_forget_deletes_the_dedup_key(storage: RedisStorage, server) -> None:
    storage.dedup.seen_sync(BOT, "evt")
    storage.dedup.forget_sync(BOT, "evt")
    assert storage.dedup.seen_sync(BOT, "evt") is False
