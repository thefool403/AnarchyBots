"""AsyncTransport specifics: cancellation safety, bounded concurrency, total timeout, graceful close."""

from __future__ import annotations

import asyncio
from typing import Any

import httpx
import pytest

from AnarchyBots.auth import StaticCredentialProvider
from AnarchyBots.config import CircuitBreakerConfig
from AnarchyBots.exceptions import (
    CircuitOpenError,
    ClosedClientError,
    DeliveryUncertainError,
    NetworkError,
    RequestTimeoutError,
)
from AnarchyBots.testing.clock import FakeClock
from AnarchyBots.transport import AsyncTransport


def build(k: Any, handler: Any, *, config: Any = None, clock: Any = None) -> AsyncTransport:
    return AsyncTransport(
        config if config is not None else k.make_config(),
        StaticCredentialProvider(k.TOKEN),
        httpx_transport=httpx.MockTransport(handler),
        clock=clock if clock is not None else FakeClock(),
    )


async def test_cancellation_mid_request_releases_slot_and_surfaces_cancelled_error(transport_kit):
    k = transport_kit
    entered = asyncio.Event()
    never = asyncio.Event()
    hang = True

    async def handler(_request: httpx.Request) -> httpx.Response:
        if hang:
            entered.set()
            await never.wait()
        return k.ok()

    transport = build(k, handler, config=k.make_config(http={"max_concurrency": 1}))
    task = asyncio.create_task(transport.request(k.send_message(key="cancel-1")))
    await entered.wait()
    assert transport.pool_stats().in_flight == 1

    task.cancel()
    with pytest.raises(asyncio.CancelledError):  # NOT swallowed into DeliveryUncertainError
        await task
    assert transport.pool_stats().in_flight == 0

    hang = False  # the single concurrency slot must be free again
    response = await asyncio.wait_for(transport.request(k.get_me()), 1.0)
    assert response.http_status == 200
    await transport.aclose()


async def test_cancellation_during_retry_sleep(transport_kit):
    k = transport_kit
    clock = FakeClock(auto_advance=False)  # sleepers really block until advanced
    transport = build(k, k.Script(k.fixture_response("errors/unavailable.json")), clock=clock)
    task = asyncio.create_task(transport.request(k.get_me()))
    for _ in range(100):
        await asyncio.sleep(0)
        if clock.pending_sleepers:
            break
    assert clock.pending_sleepers == 1
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert transport.pool_stats().in_flight == 0
    await transport.aclose()


async def test_cancelled_half_open_probe_frees_the_breaker_slot(transport_kit):
    k = transport_kit
    cfg = k.make_config(
        max_attempts=1,
        circuit_breaker=CircuitBreakerConfig(failure_threshold=1, recovery_timeout=30.0),
    )
    clock = FakeClock()
    mode = "fail"
    entered = asyncio.Event()
    never = asyncio.Event()

    async def handler(_request: httpx.Request) -> httpx.Response:
        if mode == "fail":
            raise httpx.ReadError("down")
        if mode == "hang":
            entered.set()
            await never.wait()
        return k.ok()

    transport = build(k, handler, config=cfg, clock=clock)
    with pytest.raises(NetworkError):
        await transport.request(k.get_me())
    with pytest.raises(CircuitOpenError):
        await transport.request(k.get_me())

    clock.advance(31.0)
    mode = "hang"
    probe = asyncio.create_task(transport.request(k.get_me()))
    await entered.wait()
    probe.cancel()
    with pytest.raises(asyncio.CancelledError):
        await probe

    mode = "ok"  # the probe slot was released: the next call is admitted as the new probe
    assert (await transport.request(k.get_me())).http_status == 200
    assert transport.executor.breaker.state == "closed"
    await transport.aclose()


async def test_concurrency_is_bounded_by_max_concurrency(transport_kit):
    k = transport_kit
    current = 0
    peak = 0

    async def handler(_request: httpx.Request) -> httpx.Response:
        nonlocal current, peak
        current += 1
        peak = max(peak, current)
        await asyncio.sleep(0.005)
        current -= 1
        return k.ok()

    transport = build(k, handler, config=k.make_config(http={"max_concurrency": 3}))
    results = await asyncio.gather(*(transport.request(k.get_me()) for _ in range(12)))
    assert len(results) == 12
    assert peak == 3
    assert transport.pool_stats().in_flight == 0
    await transport.aclose()


async def test_total_timeout_interrupts_a_slow_request(transport_kit):
    k = transport_kit

    async def handler(_request: httpx.Request) -> httpx.Response:
        await asyncio.sleep(5)
        return k.ok()

    transport = build(k, handler, config=k.make_config(http={"total_timeout": 0.05}))
    with pytest.raises(RequestTimeoutError) as info:
        await transport.request(k.get_me())
    assert info.value.phase == "total"
    with pytest.raises(DeliveryUncertainError) as unsure:
        await transport.request(k.send_message(key="slow-1"))
    assert isinstance(unsure.value.__cause__, RequestTimeoutError)
    assert unsure.value.idempotency_key == "slow-1"
    assert transport.pool_stats().in_flight == 0
    await transport.aclose()


async def test_aclose_grace_lets_in_flight_requests_finish(transport_kit):
    k = transport_kit
    entered = asyncio.Event()
    release = asyncio.Event()

    async def handler(_request: httpx.Request) -> httpx.Response:
        entered.set()
        await release.wait()
        return k.ok()

    transport = build(k, handler)
    task = asyncio.create_task(transport.request(k.get_me()))
    await entered.wait()

    closer = asyncio.create_task(transport.aclose(grace=2.0))
    await asyncio.sleep(0)
    with pytest.raises(ClosedClientError):  # new work is refused immediately
        await transport.request(k.get_me())
    assert not closer.done()  # still waiting for the in-flight request

    release.set()
    assert (await task).http_status == 200
    await closer
    assert transport.closed


async def test_request_failing_while_closing_is_not_retried(transport_kit):
    k = transport_kit
    entered = asyncio.Event()
    release = asyncio.Event()
    calls = 0

    async def handler(_request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        entered.set()
        await release.wait()
        raise httpx.ReadError("connection closed by shutdown")

    transport = build(k, handler)
    task = asyncio.create_task(transport.request(k.get_me()))
    await entered.wait()
    closer = asyncio.create_task(transport.aclose(grace=2.0))
    await asyncio.sleep(0)
    release.set()
    with pytest.raises(ClosedClientError):
        await task
    await closer
    assert calls == 1


async def test_async_context_manager_closes(transport_kit):
    k = transport_kit
    async with build(k, k.Script(k.ok())) as transport:
        await transport.request(k.get_me())
    assert transport.closed


async def test_in_flight_ambiguous_state_change_during_close_is_uncertain(transport_kit):
    k = transport_kit
    cfg = k.make_config(max_attempts=3)
    entered = asyncio.Event()
    release = asyncio.Event()
    attempt = 0

    async def handler(_request: httpx.Request) -> httpx.Response:
        nonlocal attempt
        attempt += 1
        if attempt == 1:
            raise httpx.ReadTimeout("first attempt timed out")
        entered.set()
        await release.wait()
        raise httpx.ReadError("closed")

    transport = build(k, handler, config=cfg)
    task = asyncio.create_task(transport.request(k.send_message(key="k-close")))
    await entered.wait()
    closer = asyncio.create_task(transport.aclose(grace=2.0))
    await asyncio.sleep(0)
    release.set()
    with pytest.raises(DeliveryUncertainError) as info:
        await task
    assert isinstance(info.value.__cause__, ClosedClientError)
    await closer
