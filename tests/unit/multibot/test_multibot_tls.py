"""The manager shares ONE TLS context across the clients it creates (instance state, never module state)."""

# ruff: noqa: PT018

from __future__ import annotations

import ssl
import time
from typing import Any

import httpx
import pytest

from AnarchyBots.config import ClientConfig, HTTPConfig, NetworkConfig
from AnarchyBots.exceptions import ConfigurationError
from AnarchyBots.multibot import MultiBotManager

N = 100


def token(i: int) -> str:
    return f"anb_test_{i:032x}"


def pool_context(client: Any) -> ssl.SSLContext | None:
    return client._transport._client._transport._pool._ssl_context  # type: ignore[no-any-return]


async def test_100_created_clients_share_one_context() -> None:
    manager = MultiBotManager()
    assert manager.tls_context is None  # lazy: nothing is built before the first real-socket client
    started = time.perf_counter()
    clients = [manager.create_client(f"bot{i}", token(i)) for i in range(N)]
    elapsed = time.perf_counter() - started
    try:
        shared = manager.tls_context
        assert shared is not None
        assert {id(pool_context(c)) for c in clients} == {id(shared)}
        assert shared.verify_mode == ssl.CERT_REQUIRED and shared.check_hostname
        # one context for the whole fleet: far below the ~44 ms per client of N private contexts
        assert elapsed < 4.0
    finally:
        await manager.shutdown()
    shared.cert_store_stats()  # shutting the fleet down never closes or breaks the shared context


async def test_a_second_manager_has_its_own_context() -> None:
    first, second = MultiBotManager(), MultiBotManager()
    try:
        a = first.create_client("a", token(1))
        b = second.create_client("b", token(2))
        assert pool_context(a) is first.tls_context
        assert pool_context(b) is second.tls_context
        assert first.tls_context is not second.tls_context
    finally:
        await first.shutdown()
        await second.shutdown()


async def test_a_supplied_context_is_used_as_is() -> None:
    ctx = ssl.create_default_context()
    manager = MultiBotManager(tls_context=ctx)
    try:
        client = manager.create_client("a", token(1))
        assert manager.tls_context is ctx
        assert pool_context(client) is ctx
    finally:
        await manager.shutdown()


async def test_a_weak_supplied_context_is_rejected_and_nothing_is_registered() -> None:
    weak = ssl.create_default_context()
    weak.check_hostname = False
    weak.verify_mode = ssl.CERT_NONE
    manager = MultiBotManager(tls_context=weak)
    try:
        with pytest.raises(ConfigurationError):
            manager.create_client("a", token(1))
        assert "a" not in manager
    finally:
        await manager.shutdown()


async def test_injected_transport_means_no_context_is_built() -> None:
    manager = MultiBotManager(httpx_transport=httpx.MockTransport(lambda r: httpx.Response(204)))
    try:
        manager.create_client("a", token(1))
        assert manager.tls_context is None
    finally:
        await manager.shutdown()


async def test_a_client_that_disables_verification_does_not_get_the_shared_context() -> None:
    insecure = ClientConfig(
        http=HTTPConfig(verify_tls=False),
        network=NetworkConfig(admin_approved=True, allow_insecure_tls=True),
    )
    manager = MultiBotManager()
    try:
        odd = manager.create_client("odd", token(1), config=insecure)
        assert manager.tls_context is None  # nothing was built for it, nothing shared
        normal = manager.create_client("normal", token(2))
        assert pool_context(normal) is manager.tls_context
        assert pool_context(odd) is not manager.tls_context
    finally:
        await manager.shutdown()


async def test_clients_added_from_outside_keep_their_own_context() -> None:
    from AnarchyBots import AsyncAnarchyClient

    manager = MultiBotManager()
    outside = AsyncAnarchyClient(token(1))
    try:
        manager.add("outside", outside)
        assert pool_context(outside) is not manager.tls_context
    finally:
        await manager.shutdown()
        await outside.aclose()


async def test_clients_with_a_different_http_version_do_not_share_the_context() -> None:
    """httpcore sets ALPN protocols on the context at connect time, so http2 and http/1.1 clients must not mix."""
    h2_cfg = ClientConfig(http=HTTPConfig(http2=True))
    manager = MultiBotManager()
    try:
        plain = manager.create_client("plain", token(1))
        h2 = manager.create_client("h2", token(2), config=h2_cfg)
        assert pool_context(plain) is manager.tls_context
        assert pool_context(h2) is not manager.tls_context
        assert pool_context(h2) is not None
    finally:
        await manager.shutdown()
