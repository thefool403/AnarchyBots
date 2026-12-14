"""Synchronous Transport specifics: threads, blocking close, no event-loop requirement."""

from __future__ import annotations

import threading
import time
from typing import Any

import httpx
import pytest

from AnarchyBots.auth import StaticCredentialProvider
from AnarchyBots.exceptions import ClosedClientError, RequestTimeoutError
from AnarchyBots.testing.clock import FakeClock
from AnarchyBots.transport import Transport


def build(k: Any, handler: Any, *, config: Any = None, clock: Any = None) -> Transport:
    return Transport(
        config if config is not None else k.make_config(),
        StaticCredentialProvider(k.TOKEN),
        httpx_transport=httpx.MockTransport(handler),
        clock=clock if clock is not None else FakeClock(),
    )


def test_works_without_any_event_loop(transport_kit):
    k = transport_kit
    with build(k, k.Script(k.ok({"bot": {"name": "x"}}))) as transport:
        assert transport.request(k.get_me()).data == {"bot": {"name": "x"}}
    assert transport.closed


def test_shared_between_threads_with_exact_accounting(transport_kit):
    k = transport_kit
    lock = threading.Lock()
    seen_keys: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        with lock:
            seen_keys.append(request.headers.get("idempotency-key", ""))
        return k.ok()

    transport = build(k, handler)
    errors: list[BaseException] = []

    def worker(n: int) -> None:
        try:
            for i in range(10):
                transport.request(k.send_message(f"m{n}-{i}"))
        except BaseException as exc:
            errors.append(exc)

    threads = [threading.Thread(target=worker, args=(n,)) for n in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(10)
    assert not errors
    stats = transport.pool_stats()
    assert stats.requests_total == 80
    assert stats.attempts_total == 80
    assert stats.in_flight == 0
    assert len(set(seen_keys)) == 80  # one distinct idempotency key per logical send
    transport.close()


def test_concurrency_bound_applies_to_threads(transport_kit):
    k = transport_kit
    lock = threading.Lock()
    current = 0
    peak = 0

    def handler(_request: httpx.Request) -> httpx.Response:
        nonlocal current, peak
        with lock:
            current += 1
            peak = max(peak, current)
        time.sleep(0.01)
        with lock:
            current -= 1
        return k.ok()

    transport = build(k, handler, config=k.make_config(http={"max_concurrency": 2}))
    threads = [threading.Thread(target=transport.request, args=(k.get_me(),)) for _ in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(10)
    assert peak == 2
    transport.close()


def test_close_with_grace_waits_for_in_flight(transport_kit):
    k = transport_kit
    entered = threading.Event()
    release = threading.Event()

    def handler(_request: httpx.Request) -> httpx.Response:
        entered.set()
        release.wait(5)
        return k.ok()

    transport = build(k, handler)
    result: list[Any] = []
    worker = threading.Thread(target=lambda: result.append(transport.request(k.get_me())))
    worker.start()
    assert entered.wait(5)

    closer = threading.Thread(target=lambda: transport.close(grace=5.0))
    closer.start()
    time.sleep(0.02)
    with pytest.raises(ClosedClientError):
        transport.request(k.get_me())
    assert closer.is_alive()  # still waiting for the in-flight request
    release.set()
    worker.join(5)
    closer.join(5)
    assert result
    assert result[0].http_status == 200
    assert transport.closed
    transport.close()  # idempotent


def test_total_timeout_is_enforced_between_attempts(transport_kit):
    k = transport_kit
    clock = FakeClock()

    def timeout_then_advance(_request: httpx.Request) -> httpx.Response:
        clock.advance(10.0)
        raise httpx.ReadTimeout("slow")

    transport = build(
        k,
        k.Script(timeout_then_advance, timeout_then_advance, k.ok()),
        config=k.make_config(max_attempts=5, http={"total_timeout": 15.0}),
        clock=clock,
    )
    with pytest.raises(RequestTimeoutError) as info:
        transport.request(k.get_me())
    assert info.value.phase in {"read", "total"}
    transport.close()


def test_repr_never_contains_the_token(transport_kit):
    k = transport_kit
    transport = build(k, k.Script(k.ok()))
    assert k.TOKEN not in repr(transport)
    assert "Transport(" in repr(transport)
    transport.close()
