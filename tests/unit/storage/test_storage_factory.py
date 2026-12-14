"""create_storage(), lazy Redis import, purger protocol and misc package-level behaviour."""

from __future__ import annotations

import subprocess
import sys
from typing import TYPE_CHECKING

import fakeredis
import fakeredis.aioredis
import pytest

import AnarchyBots.storage as storage_pkg
from AnarchyBots.config import StorageConfig
from AnarchyBots.exceptions import ConfigurationError
from AnarchyBots.storage import (
    MemoryStorage,
    MessageContentPurger,
    SqliteStorage,
    create_storage,
    new_owner_token,
)
from AnarchyBots.storage.redis import RedisStorage
from AnarchyBots.testing.clock import FakeClock

if TYPE_CHECKING:
    from pathlib import Path

BOT = "6f1c2b9e-3d4a-4e5f-8a7b-1c2d3e4f5a6b"


def test_default_is_memory() -> None:
    with create_storage() as st:
        assert isinstance(st, MemoryStorage)
        assert st.backend == "memory"


def test_memory_gets_dedup_settings() -> None:
    with create_storage(StorageConfig(), dedup_capacity=2, dedup_ttl=5, clock=FakeClock()) as st:
        for i in range(4):
            st.dedup.seen_sync(BOT, f"e{i}")
        assert st.dedup.seen_sync(BOT, "e0") is False  # evicted: capacity 2


def test_sqlite_backend_uses_path_and_namespace(tmp_path: Path) -> None:
    path = tmp_path / "cfg.sqlite"
    cfg = StorageConfig(backend="sqlite", sqlite_path=str(path), namespace_prefix="ns1")
    with create_storage(cfg) as st:
        assert isinstance(st, SqliteStorage)
        st.cursors.set_sync(BOT, "3")
    with create_storage(cfg.model_copy(update={"namespace_prefix": "ns2"})) as other:
        assert other.cursors.get_sync(BOT) is None
    with create_storage(cfg) as again:
        assert again.cursors.get_sync(BOT) == "3"


def test_redis_backend_with_injected_clients(monkeypatch: pytest.MonkeyPatch) -> None:
    server = fakeredis.FakeServer()
    cfg = StorageConfig(
        backend="redis", redis_url="redis://localhost:6379/0", namespace_prefix="cfg"
    )
    st = create_storage(
        cfg,
        redis_client=fakeredis.FakeRedis(server=server),
        redis_async_client=fakeredis.aioredis.FakeRedis(server=server),
        clock=FakeClock(),
    )
    assert isinstance(st, RedisStorage)
    st.cursors.set_sync(BOT, "9")
    assert fakeredis.FakeRedis(server=server).get(f"cfg:{{{BOT}}}:cursor") == b"9"


def test_redis_url_never_appears_in_reprs() -> None:
    cfg = StorageConfig(backend="redis", redis_url="redis://:s3cr3t@cache:6379/0")
    st = create_storage(cfg)
    assert "s3cr3t" not in repr(st)
    assert "s3cr3t" not in repr(cfg)
    assert "s3cr3t" not in str(cfg.model_dump())


def test_redis_storage_attribute_is_lazy_and_correct() -> None:
    assert storage_pkg.RedisStorage is RedisStorage
    with pytest.raises(AttributeError):
        _ = storage_pkg.DoesNotExist  # type: ignore[attr-defined]


def test_importing_the_package_does_not_import_redis() -> None:
    code = (
        "import sys, AnarchyBots.storage as s\n"
        "s.create_storage()\n"
        "assert 'redis' not in sys.modules, 'redis was imported eagerly'\n"
        "assert 'AnarchyBots.storage.redis' not in sys.modules\n"
    )
    result = subprocess.run(  # noqa: S603 - fixed argv, no user input
        [sys.executable, "-I", "-c", code], capture_output=True, text=True, check=False
    )
    assert result.returncode == 0, result.stderr


def test_unknown_backend_is_rejected() -> None:
    class Fake:
        backend = "mongo"

    with pytest.raises(ConfigurationError):
        create_storage(Fake())  # type: ignore[arg-type]


def test_owner_tokens_are_unique_and_valid() -> None:
    tokens = {new_owner_token() for _ in range(200)}
    assert len(tokens) == 200
    st = MemoryStorage()
    assert all(
        st.state.acquire_lease_sync(BOT, f"l{i}", owner=t, ttl=5) for i, t in enumerate(tokens)
    )


# --------------------------------------------------------------------------- purger protocol
class _Purger:
    def __init__(self) -> None:
        self.calls: list[tuple[str, str, str]] = []

    async def purge(self, bot_id: str, thread_id: str, message_id: str) -> None:
        self.calls.append((bot_id, thread_id, message_id))

    def purge_sync(self, bot_id: str, thread_id: str, message_id: str) -> None:
        self.calls.append((bot_id, thread_id, message_id))


def test_purger_protocol_is_structural() -> None:
    assert isinstance(_Purger(), MessageContentPurger)
    assert not isinstance(object(), MessageContentPurger)


async def test_purger_receives_ids_only() -> None:
    purger = _Purger()
    await purger.purge(BOT, "48213", "90210")
    purger.purge_sync(BOT, "48213", "90210")
    assert purger.calls == [(BOT, "48213", "90210")] * 2
