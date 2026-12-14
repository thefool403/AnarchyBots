"""End to end: real AsyncTransport / Transport (httpx.MockTransport) driving ObservabilityHooks."""

from __future__ import annotations

import json
import logging
from typing import Any

import httpx
import pytest

from AnarchyBots.auth import StaticCredentialProvider
from AnarchyBots.config import ClientConfig
from AnarchyBots.observability import metrics as mdef
from AnarchyBots.observability.hooks import ObservabilityHooks
from AnarchyBots.observability.logging import InstanceLogger, get_logger
from AnarchyBots.observability.metrics import InMemoryMetrics
from AnarchyBots.observability.tracing import RecordingTracer
from AnarchyBots.testing.clock import FakeClock
from AnarchyBots.transport import AsyncTransport, RequestSpec, Transport

from .conftest import TOKEN

ME = "GET /me"
SEND = "POST /threads/:threadId/messages"
ENVELOPE = {
    "anarchy:statuscode": 0,
    "anarchy:timestamp": "2026-12-01T00:00:00.000Z",
    "anarchy:duration": "1",
}


def ok(**body: Any) -> httpx.Response:
    return httpx.Response(200, json={**ENVELOPE, **body})


def error(
    status: int, cause: str, code: int, *, headers: dict[str, str] | None = None
) -> httpx.Response:
    body = {
        **ENVELOPE,
        "anarchy:statuscode": code,
        "anarchy:error": cause,
        "anarchy:message": cause,
    }
    return httpx.Response(status, json=body, headers=headers or {})


def me_spec() -> RequestSpec:
    return RequestSpec(method="GET", endpoint=ME, path="/me", safety="read")


def send_spec() -> RequestSpec:
    return RequestSpec(
        method="POST", endpoint=SEND, path="/threads/48213/messages", thread_id="48213",
        safety="keyed", json={"content": "hello"},
    )  # fmt: skip


def fixture_parts() -> tuple[InMemoryMetrics, RecordingTracer, ObservabilityHooks]:
    metrics, tracer = InMemoryMetrics(), RecordingTracer()
    return metrics, tracer, ObservabilityHooks(metrics=metrics, tracer=tracer)


def transport_kwargs(handler: Any, hooks: ObservabilityHooks) -> dict[str, Any]:
    return {
        "config": ClientConfig(),
        "credentials": StaticCredentialProvider(TOKEN),
        "httpx_transport": handler,
        "hooks": [hooks],
        "clock": FakeClock(),
    }


class TestAsyncTransport:
    async def test_success(self) -> None:
        metrics, tracer, hooks = fixture_parts()
        transport = AsyncTransport(
            **transport_kwargs(httpx.MockTransport(lambda r: ok(bot={})), hooks)
        )
        try:
            await transport.request(me_spec())
        finally:
            await transport.aclose()
        assert metrics.counter(mdef.HTTP_REQUESTS, (ME, "GET", "2xx")) == 1
        assert metrics.histogram(mdef.HTTP_REQUEST_DURATION, (ME, "GET")) is not None
        assert hooks.in_flight == 0
        assert hooks.faults == 0
        (span,) = tracer.spans
        assert span.name == ME
        assert span.end_count == 1
        assert span.attributes["http.response.status_code"] == 200

    async def test_429_then_success_is_one_retry_and_two_attempts(self) -> None:
        metrics, tracer, hooks = fixture_parts()
        calls = iter(
            [
                error(
                    429,
                    "rate_limited",
                    2105,
                    headers={"Retry-After": "2", "X-RateLimit-Rule": "bot-read"},
                ),
                ok(bot={}),
            ]
        )
        transport = AsyncTransport(
            **transport_kwargs(httpx.MockTransport(lambda r: next(calls)), hooks)
        )
        try:
            await transport.request(me_spec())
        finally:
            await transport.aclose()
        assert metrics.counter(mdef.HTTP_REQUESTS, (ME, "GET", "4xx")) == 1
        assert metrics.counter(mdef.HTTP_REQUESTS, (ME, "GET", "2xx")) == 1
        assert metrics.counter(mdef.RATE_LIMIT_429, ("bot-read",)) == 1
        assert metrics.counter(mdef.API_ERRORS, (ME, "rate_limited")) == 1
        assert metrics.counter(mdef.HTTP_RETRIES, (ME, "rate_limited")) == 1
        assert [s.end_count for s in tracer.spans] == [1, 1]
        assert tracer.spans[0].error_type == "rate_limited"
        assert tracer.spans[1].error_type is None
        assert hooks.in_flight == 0
        assert hooks.faults == 0

    async def test_api_error_is_counted_once_and_raised(self) -> None:
        from AnarchyBots.exceptions import NotInChatError

        metrics, _, hooks = fixture_parts()
        handler = httpx.MockTransport(lambda r: error(403, "not_in_chat", 3210))
        transport = AsyncTransport(**transport_kwargs(handler, hooks))
        try:
            with pytest.raises(NotInChatError):
                await transport.request(send_spec())
        finally:
            await transport.aclose()
        assert metrics.counter(mdef.HTTP_REQUESTS, (SEND, "POST", "4xx")) == 1
        assert metrics.counter(mdef.API_ERRORS, (SEND, "not_in_chat")) == 1
        assert metrics.series(mdef.HTTP_RETRIES) == []

    async def test_network_failure_then_success(self) -> None:
        metrics, tracer, hooks = fixture_parts()
        state = {"n": 0}

        def handler(request: httpx.Request) -> httpx.Response:
            state["n"] += 1
            if state["n"] == 1:
                raise httpx.ConnectError("boom", request=request)
            return ok(bot={})

        transport = AsyncTransport(**transport_kwargs(httpx.MockTransport(handler), hooks))
        try:
            await transport.request(me_spec())
        finally:
            await transport.aclose()
        assert metrics.counter(mdef.HTTP_REQUESTS, (ME, "GET", "none")) == 1
        assert metrics.counter(mdef.HTTP_REQUESTS, (ME, "GET", "2xx")) == 1
        assert metrics.counter(mdef.HTTP_FAILURES, (ME, "NetworkError")) == 1
        assert metrics.counter(mdef.HTTP_RETRIES, (ME, "network_error_unsent")) == 1
        assert hooks.in_flight == 0
        assert [s.end_count for s in tracer.spans] == [1, 1]

    async def test_secrets_urls_and_ids_never_appear_in_telemetry(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        metrics, tracer = InMemoryMetrics(), RecordingTracer()
        hooks = ObservabilityHooks(
            metrics=metrics,
            tracer=tracer,
            logger=InstanceLogger(get_logger("transport"), level="DEBUG", secrets=[TOKEN]),
        )
        calls = iter([error(503, "unavailable", 503, headers={"Retry-After": "1"}), ok(bot={})])
        transport = AsyncTransport(
            **transport_kwargs(httpx.MockTransport(lambda r: next(calls)), hooks)
        )
        try:
            with caplog.at_level(logging.DEBUG, logger="AnarchyBots"):
                await transport.request(me_spec())
        finally:
            await transport.aclose()
        series = [str(s) for spec in mdef.ALL_METRICS for s in metrics.series(spec)]
        spans = [(s.name, s.attributes, s.error_type) for s in tracer.spans]
        sdk_logs = [r.getMessage() for r in caplog.records if r.name.split(".")[0] == "AnarchyBots"]
        assert sdk_logs, "the SDK logged nothing, so this test would pass vacuously"

        # Secrets must not appear anywhere: not in the SDK's telemetry and not in ANY other logger's
        # records captured meanwhile (the capture sees the whole process).
        everything = json.dumps(
            {
                "logs": [r.getMessage() for r in caplog.records],
                "series": series,
                "spans": spans,
            },
            default=str,
        )
        assert TOKEN not in everything
        assert "anb_" not in everything
        assert "Authorization" not in everything

        # URLs must not appear in the SDK's own telemetry. Only ``AnarchyBots.*`` records count here:
        # httpx logs ``HTTP Request: GET https://...`` on its *own* logger whenever some earlier test in
        # the same worker left the root logger at INFO (e.g. an example calling ``basicConfig``); that
        # line is third-party output, carries no secret, and is not what this test is about.
        sdk_only = json.dumps({"logs": sdk_logs, "series": series, "spans": spans}, default=str)
        assert "https://" not in sdk_only


class TestSyncTransport:
    def test_success_error_and_retry(self) -> None:
        metrics, tracer, hooks = fixture_parts()
        calls = iter([error(503, "unavailable", 503, headers={"Retry-After": "1"}), ok(bot={})])
        transport = Transport(**transport_kwargs(httpx.MockTransport(lambda r: next(calls)), hooks))
        try:
            transport.request(me_spec())
        finally:
            transport.close()
        assert metrics.counter(mdef.HTTP_REQUESTS, (ME, "GET", "5xx")) == 1
        assert metrics.counter(mdef.HTTP_REQUESTS, (ME, "GET", "2xx")) == 1
        assert metrics.counter(mdef.API_ERRORS, (ME, "unavailable")) == 1
        assert metrics.counter(mdef.HTTP_RETRIES, (ME, "service_unavailable")) == 1
        assert [s.end_count for s in tracer.spans] == [1, 1]
        assert hooks.in_flight == 0
        assert hooks.faults == 0

    def test_pool_stats_feed_the_pool_gauges(self) -> None:
        _metrics, _, hooks = fixture_parts()
        transport = Transport(**transport_kwargs(httpx.MockTransport(lambda r: ok(bot={})), hooks))
        try:
            transport.request(me_spec())
            hooks.observe_pool(
                transport.pool_stats()
            )  # MockTransport: connection counts unknown -> skipped
        finally:
            transport.close()
        assert hooks.faults == 0
