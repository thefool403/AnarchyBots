"""Construction of per-client collaborators: Redis-backed limiting, the async cooldown gate, backend/flavour rules."""

from __future__ import annotations

import asyncio
import logging
from types import SimpleNamespace
from typing import Any

import fakeredis
import pytest
from pydantic import SecretStr
from rest_harness import ME_BODY, Script, build_client

from AnarchyBot import AnarchyClient, AsyncAnarchyClient
from AnarchyBot.config import ClientConfig, RateLimitConfig, StorageConfig
from AnarchyBot.exceptions import ConfigurationError, MissingDependencyError
from AnarchyBot.rate_limits import IPCoordinator, MemoryBackend, RateLimiter, RedisBackend
from AnarchyBot.resources import _wiring
from AnarchyBot.resources._wiring import AsyncLimiterGate

REDIS_CONFIG = ClientConfig(
    rate_limit=RateLimitConfig(enabled=True),
    storage=StorageConfig(backend="redis", redis_url=SecretStr("redis://localhost:6379/0")),
)


def _patch_redis(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """Make ``redis(.asyncio).Redis.from_url`` return fakeredis clients (no server needed)."""
    import redis
    import redis.asyncio

    created: dict[str, Any] = {}

    def sync_from_url(url: str, **_kw: Any) -> Any:
        created["sync_url"] = url
        created["sync"] = fakeredis.FakeRedis()
        return created["sync"]

    def async_from_url(url: str, **_kw: Any) -> Any:
        created["async_url"] = url
        created["async"] = fakeredis.FakeAsyncRedis()
        return created["async"]

    monkeypatch.setattr(redis.Redis, "from_url", staticmethod(sync_from_url))
    monkeypatch.setattr(redis.asyncio.Redis, "from_url", staticmethod(async_from_url))
    return created


async def test_redis_storage_config_selects_a_distributed_rate_limit_backend_for_the_async_client(
    monkeypatch: pytest.MonkeyPatch, script: Script
) -> None:
    created = _patch_redis(monkeypatch)
    api = build_client("async", script, config=REDIS_CONFIG)
    try:
        limiter = api.client.rate_limiter
        assert isinstance(limiter, RateLimiter)
        assert isinstance(limiter.backend, RedisBackend)
        assert created["async_url"] == "redis://localhost:6379/0"
        script.push(ME_BODY)
        await api("me")  # acquires quota through the Lua script
        assert api.client.rate_limit_stats() is not None
    finally:
        await api.aclose()


def test_redis_storage_config_selects_a_blocking_backend_for_the_sync_client(
    monkeypatch: pytest.MonkeyPatch, script: Script
) -> None:
    created = _patch_redis(monkeypatch)
    api = build_client("sync", script, config=REDIS_CONFIG)
    try:
        assert isinstance(api.client.rate_limiter.backend, RedisBackend)  # type: ignore[union-attr]
        assert "sync" in created
        script.push(ME_BODY)
        assert api.client.me().bot.name == "DJ"
    finally:
        api.client.close()


def test_a_sync_client_refuses_an_async_only_backend() -> None:
    backend = RedisBackend(fakeredis.FakeAsyncRedis())
    with pytest.raises(ConfigurationError, match="blocking"):
        AnarchyClient(token="anb_test_0123456789abcdef0123456789abcdef", rate_limit_backend=backend)


async def test_the_async_client_accepts_any_backend_and_shares_an_injected_one() -> None:
    backend = MemoryBackend()
    ip = IPCoordinator()
    a = AsyncAnarchyClient(
        token="anb_test_aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
        rate_limit_backend=backend,
        ip_coordinator=ip,
    )
    b = AsyncAnarchyClient(
        token="anb_test_bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb",
        rate_limit_backend=backend,
        ip_coordinator=ip,
    )
    try:
        assert a.rate_limiter.backend is b.rate_limiter.backend is backend  # type: ignore[union-attr]
        assert a.rate_limiter.ip_coordinator is b.rate_limiter.ip_coordinator is ip  # type: ignore[union-attr]
        assert a.rate_limiter.bot_key != b.rate_limiter.bot_key  # type: ignore[union-attr]
        assert "aaaa" not in a.rate_limiter.bot_key  # type: ignore[union-attr]  # a fingerprint, never the token
    finally:
        await a.aclose()
        await b.aclose()


async def test_a_known_bot_id_namespaces_the_buckets() -> None:
    client = AsyncAnarchyClient(
        token="anb_test_0123456789abcdef0123456789abcdef",
        bot_id="6f1c2b9e-3d4a-4e5f-8a7b-1c2d3e4f5a6b",
    )
    try:
        assert client.rate_limiter.bot_key == "6f1c2b9e-3d4a-4e5f-8a7b-1c2d3e4f5a6b"  # type: ignore[union-attr]
        assert client.bot_id == "6f1c2b9e-3d4a-4e5f-8a7b-1c2d3e4f5a6b"
    finally:
        await client.aclose()


def test_missing_redis_dependency_is_actionable(monkeypatch: pytest.MonkeyPatch) -> None:
    def boom(*_a: Any, **_kw: Any) -> Any:
        raise MissingDependencyError("pip install anarchy-bot-sdk[redis]")

    monkeypatch.setattr(_wiring, "require", boom)
    with pytest.raises(MissingDependencyError, match=r"anarchy-bot-sdk\[redis\]"):
        AsyncAnarchyClient(token="anb_test_0123456789abcdef0123456789abcdef", config=REDIS_CONFIG)


def test_stdlib_logger_and_instance_logger_are_both_accepted() -> None:
    client = AnarchyClient(
        token="anb_test_0123456789abcdef0123456789abcdef", logger=logging.getLogger("x")
    )
    assert client._ctx.log.logger.name == "x"
    client.close()


# --------------------------------------------------------------------------- AsyncLimiterGate
class StubLimiter:
    """Just enough of RateLimiter for the gate."""

    def __init__(self, *, supports_sync: bool, fail: bool = False) -> None:
        self.backend = SimpleNamespace(supports_sync=supports_sync)
        self.notes: list[tuple[str, int]] = []
        self.shared: list[tuple[str, int, str | None, float | None, str | None]] = []
        self.fail = fail

    async def acquire(self, endpoint: str, **kw: Any) -> str:
        return f"acquired {endpoint} {sorted(kw)}"

    def acquire_sync(self, endpoint: str, **kw: Any) -> str:
        return f"sync {endpoint} {sorted(kw)}"

    def note_response(self, endpoint: str, *, status: int, **_kw: Any) -> None:
        self.notes.append((endpoint, status))

    async def anote_response(
        self,
        endpoint: str,
        *,
        status: int,
        rule: str | None,
        retry_after: float | None,
        thread_id: str | None,
    ) -> None:
        if self.fail:
            raise RuntimeError("redis is down")
        self.shared.append((endpoint, status, rule, retry_after, thread_id))


async def test_gate_forwards_acquire_and_pushes_a_429_cooldown_to_async_only_backends() -> None:
    stub = StubLimiter(supports_sync=False)
    gate = AsyncLimiterGate(stub)  # type: ignore[arg-type]
    assert gate.limiter is stub
    assert "GET /me" in await gate.acquire("GET /me", thread_id="1", max_wait=2.0)  # type: ignore[operator]
    assert "sync GET /me" in gate.acquire_sync("GET /me")  # type: ignore[operator]
    gate.note_response("GET /me", status=200, rule=None, retry_after=None)
    gate.note_response("POST /x", status=429, rule="bot-send", retry_after=3.0, thread_id="9")
    await gate.drain()
    assert stub.notes == [
        ("GET /me", 200),
        ("POST /x", 429),
    ]  # the local limiter always sees the answer
    assert stub.shared == [
        ("POST /x", 429, "bot-send", 3.0, "9")
    ]  # only the 429 reaches the shared store


async def test_gate_does_not_spawn_tasks_for_blocking_capable_backends() -> None:
    stub = StubLimiter(supports_sync=True)
    gate = AsyncLimiterGate(stub)  # type: ignore[arg-type]
    gate.note_response("POST /x", status=429, rule="bot-send", retry_after=1.0)
    await gate.drain()
    assert stub.shared == []


async def test_a_failing_shared_store_never_breaks_the_request_path(
    caplog: pytest.LogCaptureFixture,
) -> None:
    stub = StubLimiter(supports_sync=False, fail=True)
    gate = AsyncLimiterGate(stub)  # type: ignore[arg-type]
    with caplog.at_level(logging.WARNING, logger="AnarchyBot.client"):
        gate.note_response("POST /x", status=429, rule=None, retry_after=None)
        await gate.drain()
    assert "could not share a rate-limit cooldown" in caplog.text
    assert (
        "redis is down" not in caplog.text
    )  # no exception details (could carry connection strings)


async def test_gate_outside_a_loop_is_harmless() -> None:
    stub = StubLimiter(supports_sync=False)
    gate = AsyncLimiterGate(stub)  # type: ignore[arg-type]
    await asyncio.to_thread(gate.note_response, "POST /x", status=429, rule=None, retry_after=None)
    assert stub.notes == [("POST /x", 429)]  # local state updated; no loop to propagate on
