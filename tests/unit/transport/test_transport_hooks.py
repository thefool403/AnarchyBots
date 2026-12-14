"""Request / response / error / retry hooks: ordering, redaction, exception policy."""

from __future__ import annotations

import dataclasses
import logging
from typing import Any

import httpx
import pytest

from AnarchyBots.exceptions import ConfigurationError
from AnarchyBots.transport import Transport, TransportHooks
from AnarchyBots.transport.hooks import HookRunner


def recording_hooks(events: list[tuple[Any, ...]]) -> TransportHooks:
    return TransportHooks(
        on_request=(lambda i: events.append(("req", i.attempt, i.method, i.endpoint)),),
        on_response=(lambda i: events.append(("resp", i.http_status, i.will_retry)),),
        on_error=(lambda i: events.append(("err", i.error_type, i.will_retry, i.reason)),),
        on_retry=(lambda i: events.append(("retry", i.next_attempt, i.delay, i.reason)),),
    )


async def test_hook_order_across_a_retry(make, transport_kit):
    k = transport_kit
    events: list[tuple[Any, ...]] = []
    h = make(k.fixture_response("errors/rate_limited.json"), k.ok(), hooks=recording_hooks(events))
    await h.request(k.send_message())
    endpoint = "POST /threads/:threadId/messages"
    assert events == [
        ("req", 1, "POST", endpoint),
        ("resp", 429, True),
        ("err", "RateLimitedError", True, "rate_limited"),
        ("retry", 2, 2.0, "rate_limited"),
        ("req", 2, "POST", endpoint),
        ("resp", 200, False),
    ]


async def test_error_hook_sees_the_final_error_when_not_retrying(make, transport_kit):
    k = transport_kit
    seen: list[Any] = []
    hooks = TransportHooks(on_error=(seen.append,))
    h = make(k.fixture_response("errors/chat_not_found.json"), hooks=hooks)
    with pytest.raises(Exception, match=r"chat_not_found|Chat"):
        await h.request(k.get_me())
    (info,) = seen
    assert info.will_retry is False
    assert info.cause == "chat_not_found"
    assert info.http_status == 404
    assert info.retry_delay is None
    assert type(info.error).__name__ == "ChatNotFoundError"
    assert info.duration >= 0


async def test_network_failures_reach_the_error_hook_without_a_response_hook(make, transport_kit):
    k = transport_kit
    resp: list[Any] = []
    err: list[Any] = []
    hooks = TransportHooks(on_response=(resp.append,), on_error=(err.append,))
    h = make(httpx.ReadError("reset"), k.ok(), hooks=hooks)
    await h.request(k.get_me())
    assert [e.error_type for e in err] == ["NetworkError"]
    assert err[0].will_retry is True
    assert [r.http_status for r in resp] == [200]


async def test_hook_views_are_redacted_frozen_and_body_free(make, transport_kit):
    k = transport_kit
    requests: list[Any] = []
    responses: list[Any] = []
    hooks = TransportHooks(on_request=(requests.append,), on_response=(responses.append,))
    h = make(k.ok({"secret": "response-body-content"}), hooks=hooks)
    await h.request(k.send_message("private message text", key="key-1"))

    req = requests[0]
    assert req.headers["Authorization"] == "***"
    assert req.idempotency_key == "key-1"
    assert req.body_size == len('{"content":"private message text"}')
    assert req.bot_id == "6f1c2b9e-3d4a-4e5f-8a7b-1c2d3e4f5a6b"
    rendered = repr(req) + repr(responses[0])
    assert k.TOKEN not in rendered
    assert "private message text" not in rendered  # no request body
    assert "response-body-content" not in rendered  # no response body
    with pytest.raises(dataclasses.FrozenInstanceError):
        req.attempt = 5  # type: ignore[misc]
    with pytest.raises(TypeError):
        req.headers["X-Evil"] = "1"  # type: ignore[index]


async def test_request_hook_exception_aborts_the_call(make, transport_kit):
    k = transport_kit

    class PolicyViolationError(Exception):
        pass

    def veto(info: Any) -> None:
        raise PolicyViolationError(info.endpoint)

    h = make(k.ok(), hooks=TransportHooks(on_request=(veto,)))
    with pytest.raises(PolicyViolationError):
        await h.request(k.get_me())
    assert h.script.calls == 0


async def test_response_hook_exception_is_logged_not_propagated(make, transport_kit, caplog):
    k = transport_kit

    def broken(_info: Any) -> None:
        raise RuntimeError("metrics backend down")

    caplog.set_level(logging.WARNING, logger="AnarchyBots.transport")
    h = make(
        k.ok(), hooks=TransportHooks(on_response=(broken,), on_error=(broken,), on_retry=(broken,))
    )
    assert (await h.request(k.get_me())).http_status == 200
    assert any("hook" in r.getMessage() and r.exc_info for r in caplog.records)


async def test_duck_typed_hook_objects(make, transport_kit):
    k = transport_kit

    class Observer:
        def __init__(self) -> None:
            self.seen: list[str] = []

        def on_request(self, info: Any) -> None:
            self.seen.append(f"req:{info.endpoint}")

        def on_response(self, info: Any) -> None:
            self.seen.append(f"resp:{info.http_status}")

    obs = Observer()
    h = make(k.ok(), hooks=[obs])
    await h.request(k.get_me())
    assert obs.seen == ["req:GET /me", "resp:200"]


def test_collect_merges_bundles_and_rejects_foreign_objects():
    a = TransportHooks(on_request=(print,))
    b = TransportHooks(on_response=(print,))
    merged = TransportHooks.collect([a, b])
    assert merged.on_request == (print,)
    assert merged.on_response == (print,)
    assert TransportHooks.collect(None).is_empty
    assert TransportHooks.collect(a).on_request == (print,)
    with pytest.raises(TypeError, match="hooks"):
        TransportHooks.collect([object()])


def test_sync_transport_rejects_coroutine_hooks_at_construction(transport_kit):
    from AnarchyBots.auth import StaticCredentialProvider
    from AnarchyBots.config import ClientConfig

    async def hook(_info: Any) -> None:
        return None

    with pytest.raises(ConfigurationError, match="coroutine"):
        Transport(
            ClientConfig(),
            StaticCredentialProvider(transport_kit.TOKEN),
            httpx_transport=httpx.MockTransport(lambda r: httpx.Response(200)),
            hooks=TransportHooks(on_request=(hook,)),
        )


async def test_sync_transport_rejects_hooks_returning_awaitables(transport_kit):
    from AnarchyBots.auth import StaticCredentialProvider
    from AnarchyBots.config import ClientConfig

    async def coro() -> None:
        return None

    k = transport_kit
    transport = Transport(
        ClientConfig(),
        StaticCredentialProvider(k.TOKEN),
        httpx_transport=httpx.MockTransport(k.Script(k.ok())),
        hooks=TransportHooks(on_request=(lambda _i: coro(),)),
    )
    with pytest.raises(TypeError, match="awaitable"):
        transport.request(k.get_me())
    transport.close()


async def test_async_hooks_are_awaited_on_the_async_transport(transport_kit):
    from AnarchyBots.auth import StaticCredentialProvider
    from AnarchyBots.config import ClientConfig
    from AnarchyBots.transport import AsyncTransport

    k = transport_kit
    seen: list[str] = []

    async def on_request(info: Any) -> None:
        seen.append(f"req{info.attempt}")

    async def on_response(info: Any) -> None:
        seen.append(f"resp{info.http_status}")

    transport = AsyncTransport(
        ClientConfig(),
        StaticCredentialProvider(k.TOKEN),
        httpx_transport=httpx.MockTransport(k.Script(k.ok())),
        hooks=TransportHooks(on_request=(on_request,), on_response=(on_response,)),
    )
    await transport.request(k.get_me())
    await transport.aclose()
    assert seen == ["req1", "resp200"]


def test_empty_runner_is_a_noop():
    runner = HookRunner()
    runner.run_soft("on_response", object())
    assert runner.hooks.is_empty
