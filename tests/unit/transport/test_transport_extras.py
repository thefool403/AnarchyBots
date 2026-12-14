"""Edge paths: non-JSON 401/429, deadlines, shutdown during retries, credential/TLS plumbing."""

from __future__ import annotations

import asyncio
import ssl
import sys
import threading
from typing import Any

import httpx
import pytest

from AnarchyBots.auth import CallableCredentialProvider, StaticCredentialProvider
from AnarchyBots.config import CircuitBreakerConfig, ClientConfig, HTTPConfig, NetworkConfig
from AnarchyBots.exceptions import (
    AnarchyError,
    AuthenticationError,
    ClosedClientError,
    ConfigurationError,
    DeliveryUncertainError,
    MissingDependencyError,
    NetworkError,
    RateLimitError,
    ValidationError,
)
from AnarchyBots.retry import CircuitBreaker, Outcome
from AnarchyBots.testing.clock import FakeClock
from AnarchyBots.transport import RequestSpec, Transport, TransportHooks
from AnarchyBots.transport._httpx import build_client_kwargs


# ----------------------------------------------------------------------------- non-JSON 401 / 429
async def test_non_json_429_keeps_the_typed_error_and_retry_after(make, transport_kit):
    k = transport_kit
    gateway = httpx.Response(
        429,
        content=b"Too Many Requests",
        headers={"Retry-After": "3", "content-type": "text/plain"},
    )
    h = make(gateway, config=k.make_config(max_attempts=1))
    with pytest.raises(RateLimitError) as info:
        await h.request(k.get_me())
    assert info.value.retry_after == 3.0
    assert info.value.http_status == 429
    assert info.value.cause is None  # the server named no cause: the SDK does not invent one


async def test_non_json_429_is_retried_with_its_retry_after(make, transport_kit):
    k = transport_kit
    gateway = httpx.Response(429, content=b"slow down", headers={"Retry-After": "4"})
    h = make(gateway, k.ok())
    assert (await h.request(k.get_me())).attempts == 2
    assert h.clock.sleeps == [4.0]


async def test_http_date_retry_after_is_honoured(make, transport_kit):
    k = transport_kit
    h = make(
        httpx.Response(
            429,
            json=k.envelope(**{"anarchy:error": "rate_limited"}),
            headers={"Retry-After": "Fri, 26 Apr 2030 10:00:30 GMT"},
        ),
        k.ok(),
    )
    h.clock.set_wall_time(1_903_428_000.0)  # Fri, 26 Apr 2030 10:00:00 GMT
    await h.request(k.get_me())
    assert h.clock.sleeps == [pytest.approx(30.0)]


async def test_non_json_401_is_an_authentication_error(make, transport_kit):
    k = transport_kit
    h = make(
        httpx.Response(401, content=b"Unauthorized", headers={"content-type": "text/plain"}),
        repeat=True,
    )
    with pytest.raises(AuthenticationError) as info:
        await h.request(k.get_me())
    assert info.value.http_status == 401
    assert info.value.cause is None
    assert h.script.calls == 1


# ----------------------------------------------------------------------------- deadlines
async def test_total_timeout_cuts_off_retries_whose_delay_would_overrun_it(make, transport_kit):
    k = transport_kit
    cfg = k.make_config(
        base_delay=5.0, max_delay=30.0, max_elapsed=1000.0, http={"total_timeout": 2.0}
    )
    h = make(httpx.ReadError("x"), k.ok(), config=cfg)
    with pytest.raises(NetworkError):
        await h.request(k.get_me())
    assert h.script.calls == 1
    assert h.clock.sleeps == []


async def test_total_timeout_cut_off_on_a_keyed_send_is_uncertain(make, transport_kit):
    k = transport_kit
    cfg = k.make_config(
        base_delay=5.0, max_delay=30.0, max_elapsed=1000.0, http={"total_timeout": 2.0}
    )
    h = make(httpx.ReadTimeout("x"), k.ok(), config=cfg)
    with pytest.raises(DeliveryUncertainError):
        await h.request(k.send_message(key="k-total"))


# ----------------------------------------------------------------------------- breaker plumbing
async def test_tls_failures_do_not_count_as_outages(make, transport_kit):
    k = transport_kit
    cfg = k.make_config(
        max_attempts=1,
        circuit_breaker=CircuitBreakerConfig(failure_threshold=1, recovery_timeout=30.0),
    )
    h = make(k.tls_error(), k.tls_error(), k.ok(), config=cfg)
    for _ in range(2):
        with pytest.raises(NetworkError):
            await h.request(k.get_me())
    assert h.transport.executor.breaker.snapshot().consecutive_failures == 0
    assert (await h.request(k.get_me())).http_status == 200


async def test_5xx_and_unreadable_2xx_count_as_outages(make, transport_kit):
    k = transport_kit
    cfg = k.make_config(
        max_attempts=1,
        circuit_breaker=CircuitBreakerConfig(failure_threshold=3, recovery_timeout=30.0),
    )
    h = make(
        k.fixture_response("errors/internal.json"),
        k.fixture_response("errors/_http/malformed_json_200.json"),
        k.fixture_response("errors/_http/non_json_502.json"),
        config=cfg,
    )
    for _ in range(3):
        with pytest.raises(AnarchyError):
            await h.request(k.get_me())
    assert h.transport.executor.breaker.state == "open"


async def test_total_timeout_failures_feed_the_breaker(transport_kit):
    from AnarchyBots.transport import AsyncTransport

    k = transport_kit

    async def slow(_request: httpx.Request) -> httpx.Response:
        await asyncio.sleep(5)
        return k.ok()

    cfg = k.make_config(
        max_attempts=1,
        circuit_breaker=CircuitBreakerConfig(failure_threshold=1, recovery_timeout=30.0),
        http={"total_timeout": 0.03},
    )
    transport = AsyncTransport(
        cfg,
        StaticCredentialProvider(k.TOKEN),
        httpx_transport=httpx.MockTransport(slow),
        clock=FakeClock(),
    )
    with pytest.raises(AnarchyError):
        await transport.request(k.get_me())
    assert transport.executor.breaker.state == "open"
    await transport.aclose()


def test_injected_breaker_and_policy_objects_are_used(transport_kit):
    k = transport_kit
    breaker = CircuitBreaker(failure_threshold=1)
    transport = Transport(
        k.make_config(),
        StaticCredentialProvider(k.TOKEN),
        httpx_transport=httpx.MockTransport(k.Script(k.ok())),
        breaker=breaker,
    )
    assert transport.executor.breaker is breaker
    assert transport.config.retry.max_attempts == 3
    transport.close()


# ----------------------------------------------------------------------------- shutdown during retries
async def test_shutdown_between_attempts_stops_the_retry_loop(flavor, transport_kit):
    k = transport_kit
    holder: dict[str, Any] = {}
    if flavor == "async":

        async def on_retry(_info: Any) -> None:
            await holder["h"].transport.aclose()

    else:

        def on_retry(_info: Any) -> None:  # type: ignore[misc]
            holder["h"].transport.close()

    script = k.Script(k.fixture_response("errors/unavailable.json"), k.ok())
    h = k.Harness(flavor, script, hooks=TransportHooks(on_retry=(on_retry,)))
    holder["h"] = h
    with pytest.raises(ClosedClientError):
        await h.request(k.get_me())
    assert script.calls == 1


async def test_shutdown_between_attempts_of_a_keyed_send_is_uncertain(flavor, transport_kit):
    k = transport_kit
    holder: dict[str, Any] = {}
    if flavor == "async":

        async def on_retry(_info: Any) -> None:
            await holder["h"].transport.aclose()

    else:

        def on_retry(_info: Any) -> None:  # type: ignore[misc]
            holder["h"].transport.close()

    script = k.Script(httpx.ReadTimeout("t"), k.ok())
    h = k.Harness(flavor, script, hooks=TransportHooks(on_retry=(on_retry,)))
    holder["h"] = h
    with pytest.raises(DeliveryUncertainError) as info:
        await h.request(k.send_message(key="k-shut"))
    assert isinstance(info.value.__cause__, ClosedClientError)


def test_sync_close_during_in_flight_failure_is_a_closed_client_error(transport_kit):
    k = transport_kit
    entered = threading.Event()
    release = threading.Event()
    calls = 0

    def handler(_request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        entered.set()
        release.wait(5)
        raise httpx.ReadError("closed by shutdown")

    transport = Transport(
        k.make_config(),
        StaticCredentialProvider(k.TOKEN),
        httpx_transport=httpx.MockTransport(handler),
        clock=FakeClock(),
    )
    outcome: list[BaseException] = []

    def worker() -> None:
        try:
            transport.request(k.get_me())
        except BaseException as exc:
            outcome.append(exc)

    t = threading.Thread(target=worker)
    t.start()
    assert entered.wait(5)
    closer = threading.Thread(target=lambda: transport.close(grace=5.0))
    closer.start()
    for _ in range(200):
        if transport.closed:
            break
        threading.Event().wait(0.005)
    release.set()
    t.join(5)
    closer.join(5)
    assert len(outcome) == 1
    assert isinstance(outcome[0], ClosedClientError)
    assert calls == 1


# ----------------------------------------------------------------------------- credential plumbing
async def test_provider_failing_while_redacting_still_yields_a_clean_error(flavor, transport_kit):
    k = transport_kit
    calls = {"n": 0}

    def flaky() -> str:
        calls["n"] += 1
        if calls["n"] > 1:
            raise RuntimeError("secret store unavailable")
        return k.TOKEN

    script = k.Script(httpx.ReadError(f"boom {k.TOKEN}"))
    h = k.Harness(flavor, script, config=k.make_config(max_attempts=1))
    h.transport.replace_credentials(CallableCredentialProvider(flaky))
    with pytest.raises(NetworkError) as info:
        await h.request(k.get_me())
    assert k.TOKEN not in str(info.value)  # the shape-based redaction still removes anb_ tokens
    await h.close()


@pytest.mark.parametrize("value", ["abc", "-5", "1e3"])
async def test_bogus_content_length_header_is_tolerated(value, make, transport_kit):
    k = transport_kit
    resp = httpx.Response(
        200,
        content=b'{"anarchy:statuscode":0}',
        headers={"content-type": "application/json", "content-length": value},
    )
    h = make(resp)
    assert (await h.request(k.get_me())).statuscode == 0


async def test_non_bytes_content_is_rejected(transport_kit):
    with pytest.raises(ValidationError, match="bytes"):
        RequestSpec(
            "POST",
            "POST /media",
            "/media",
            content="text",
            content_type="image/png",
            safety="unsafe",
        )  # type: ignore[arg-type]


def test_hooks_collect_accepts_a_single_non_iterable_object():
    class Obs:
        def on_request(self, info: Any) -> None:
            return None

    assert len(TransportHooks.collect(Obs()).on_request) == 1


def test_outcome_success_status_helper():
    assert Outcome("response", status=204).is_success_status
    assert not Outcome("response", status=404).is_success_status
    assert not Outcome("network").is_success_status


# ----------------------------------------------------------------------------- httpx client factory
def test_custom_ca_bundle_builds_an_ssl_context():
    certifi = pytest.importorskip("certifi")
    cfg = ClientConfig(
        http=HTTPConfig(verify_tls=certifi.where()), network=NetworkConfig(admin_approved=True)
    )
    kwargs = build_client_kwargs(cfg, injected_transport=False)
    assert isinstance(kwargs["verify"], ssl.SSLContext)
    assert kwargs["verify"].verify_mode == ssl.CERT_REQUIRED


def test_unreadable_ca_bundle_is_a_configuration_error(tmp_path):
    bad = tmp_path / "missing.pem"
    cfg = ClientConfig(
        http=HTTPConfig(verify_tls=str(bad)), network=NetworkConfig(admin_approved=True)
    )
    with pytest.raises(ConfigurationError, match="CA bundle"):
        build_client_kwargs(cfg, injected_transport=False)


def test_http2_requires_the_optional_dependency(monkeypatch):
    cfg = ClientConfig(http=HTTPConfig(http2=True))
    kwargs = build_client_kwargs(
        cfg, injected_transport=False
    )  # h2 is installed in the dev environment
    assert kwargs["http2"] is True
    monkeypatch.setitem(sys.modules, "h2", None)
    with pytest.raises(MissingDependencyError, match=r"AnarchyBots\[http2\]"):
        build_client_kwargs(cfg, injected_transport=False)


async def test_http2_client_can_be_constructed(transport_kit):
    from AnarchyBots.transport import AsyncTransport

    k = transport_kit
    transport = AsyncTransport(
        ClientConfig(http=HTTPConfig(http2=True)), StaticCredentialProvider(k.TOKEN)
    )
    assert transport.pool_stats().max_connections == 100
    await transport.aclose()


def test_unsupported_hook_types_are_rejected_by_the_transport(transport_kit):
    k = transport_kit
    with pytest.raises(TypeError):
        Transport(
            k.make_config(),
            StaticCredentialProvider(k.TOKEN),
            httpx_transport=httpx.MockTransport(k.Script(k.ok())),
            hooks=[42],
        )
