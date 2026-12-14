"""Security: the bot token, proxy credentials and other secrets never leak from the transport."""

from __future__ import annotations

import json
import logging
import traceback
from typing import Any

import httpx
import pytest

from AnarchyBots.config import ClientConfig, NetworkConfig
from AnarchyBots.exceptions import AnarchyError
from AnarchyBots.transport import TransportHooks

PROXY_PASSWORD = "s3cr3tpr0xypass"
PROXY_URL = f"http://proxyuser:{PROXY_PASSWORD}@proxy.example.test:3128"


def everything_about(exc: BaseException) -> str:
    """str + repr + args + full formatted traceback chain + public attributes of an exception chain."""
    parts: list[str] = []
    seen: set[int] = set()
    cur: BaseException | None = exc
    while cur is not None and id(cur) not in seen:
        seen.add(id(cur))
        parts += [str(cur), repr(cur), repr(cur.args)]
        parts += ["".join(traceback.format_exception(type(cur), cur, cur.__traceback__))]
        for name in ("body", "body_preview", "safe_message", "message", "field", "cause"):
            parts.append(repr(getattr(cur, name, None)))
        cur = cur.__cause__ or cur.__context__
    return "\n".join(parts)


def failure_steps(k: Any) -> dict[str, Any]:
    token = k.TOKEN
    return {
        "api_error_echoing_token": k.fixture_response(
            "errors/_http/error_message_echoes_token.json"
        ),
        "echo_in_message": lambda r: k.api_error(
            403, "not_in_chat", message=f"denied for Authorization: Bot {token}"
        ),
        "echo_in_field": lambda r: k.api_error(400, "invalid_request", field=f"body.{token}"),
        "html_body_with_token": lambda r: httpx.Response(
            502,
            content=f"<html>bad gateway for Bot {token}</html>".encode(),
            headers={"content-type": "text/html"},
        ),
        "malformed_json_with_token": lambda r: httpx.Response(
            200,
            content=f'{{"token": "{token}"'.encode(),
            headers={"content-type": "application/json"},
        ),
        "wrong_content_type_with_token": lambda r: httpx.Response(
            200, content=f"token={token}".encode(), headers={"content-type": "text/plain"}
        ),
        "network_error_echoing_token": httpx.ConnectError(
            f"connect failed; Authorization: Bot {token}"
        ),
        "read_error_echoing_token": httpx.ReadError(f"reset while sending Bot {token}"),
        "timeout_echoing_token": httpx.ReadTimeout(f"timeout for {token}"),
        "tls_error_echoing_token": k.chained(
            httpx.ConnectError(f"tls failed for {token}"), RuntimeError(f"inner error with {token}")
        ),
        "proxy_error": httpx.ProxyError(f"proxy {PROXY_URL} refused"),
    }


@pytest.mark.parametrize(
    "name",
    [
        "api_error_echoing_token",
        "echo_in_message",
        "echo_in_field",
        "html_body_with_token",
        "malformed_json_with_token",
        "wrong_content_type_with_token",
        "network_error_echoing_token",
        "read_error_echoing_token",
        "timeout_echoing_token",
        "tls_error_echoing_token",
        "proxy_error",
    ],
)
@pytest.mark.parametrize("spec_name", ["get_me", "send_message", "patch_me"])
async def test_no_secret_in_any_exception_in_any_failure_mode(name, spec_name, make, transport_kit):
    k = transport_kit
    config = ClientConfig(network=NetworkConfig(admin_approved=True, proxy_url=PROXY_URL))
    config = config.model_copy(
        update={"retry": config.retry.model_copy(update={"max_attempts": 1})}
    )
    step = failure_steps(k)[name]
    h = make(step, config=config)
    with pytest.raises(AnarchyError) as info:
        await h.request(getattr(k, spec_name)())
    text = everything_about(info.value)
    assert k.TOKEN not in text
    assert PROXY_PASSWORD not in text
    assert "Bot anb_" not in text


async def test_token_is_redacted_in_hook_views_on_failures(make, transport_kit):
    k = transport_kit
    seen: list[Any] = []
    hooks = TransportHooks(
        on_request=(seen.append,), on_response=(seen.append,), on_error=(seen.append,)
    )
    h = make(
        k.api_error(403, "not_in_chat", message=f"denied Authorization: Bot {k.TOKEN}"),
        hooks=hooks,
        config=k.make_config(max_attempts=1),
    )
    with pytest.raises(AnarchyError):
        await h.request(k.get_me())
    assert seen
    for view in seen:
        assert k.TOKEN not in repr(view)
    error_view = next(v for v in seen if hasattr(v, "error"))
    assert k.TOKEN not in error_view.message
    assert error_view.request.headers["Authorization"] == "***"


async def test_token_never_in_url_query_or_log_records(make, transport_kit, caplog):
    k = transport_kit
    caplog.set_level(logging.DEBUG)
    for name in ("AnarchyBots", "httpx", "httpcore"):
        logging.getLogger(name).setLevel(logging.DEBUG)
    h = make(
        k.ok(),
        httpx.ReadError(f"boom {k.TOKEN}"),
        k.ok(),
        k.fixture_response("errors/rate_limited.json"),
        k.ok(),
        hooks=TransportHooks(
            on_request=(lambda i: logging.getLogger("AnarchyBots.test").debug("req %r", i),)
        ),
    )
    await h.request(k.get_me())
    await h.request(k.get_me())  # one network failure then success
    await h.request(k.send_message())  # 429 then success
    for request in h.script.requests:
        assert k.TOKEN not in str(request.url)
        assert k.TOKEN not in request.url.query.decode()
        assert request.headers["authorization"].endswith(k.TOKEN)  # only ever in the header
    for record in caplog.records:
        assert k.TOKEN not in record.getMessage()
        assert k.TOKEN not in str(record.args)
        assert k.TOKEN not in (record.exc_text or "")


async def test_internal_objects_do_not_render_the_token(make, transport_kit):
    k = transport_kit
    h = make(k.ok())
    ex = h.transport.executor
    state = ex.start(k.send_message())
    plan = ex.begin_attempt(state)
    for obj in (h.transport, ex, state, plan, plan.info, h.transport.pool_stats()):
        assert k.TOKEN not in repr(obj)
        assert k.TOKEN not in str(obj)
    assert "Authorization" not in plan.headers
    await h.close()


async def test_authorization_header_goes_only_to_the_configured_origin(make, transport_kit):
    k = transport_kit
    config = ClientConfig.model_validate(
        {
            "http": {"base_url": "https://bots.internal.example.test"},
            "network": {"admin_approved": True, "allow_custom_base_url": True},
        }
    )
    h = make(k.ok(), config=config)
    await h.request(k.get_me())
    request = h.script.requests[0]
    assert request.url.host == "bots.internal.example.test"
    assert request.url.scheme == "https"


async def test_redirect_to_another_host_is_never_requested_nor_given_the_token(make, transport_kit):
    k = transport_kit
    h = make(k.fixture_response("errors/_http/redirect_302.json"), k.ok())
    with pytest.raises(AnarchyError):
        await h.request(k.get_me())
    assert h.script.calls == 1
    assert all(r.url.host == "api.anarchyapps.org" for r in h.script.requests)


async def test_server_set_cookies_are_never_replayed(make, transport_kit):
    k = transport_kit
    h = make(
        k.ok(headers={"Set-Cookie": "sid=attacker-session; Domain=api.anarchyapps.org; Path=/"}),
        k.ok(),
    )
    await h.request(k.get_me())
    await h.request(k.get_me())
    assert "cookie" not in h.script.requests[1].headers


def test_environment_proxies_and_ca_variables_are_ignored(monkeypatch, transport_kit):
    from AnarchyBots.auth import StaticCredentialProvider
    from AnarchyBots.transport import AsyncTransport, Transport
    from AnarchyBots.transport._httpx import build_client_kwargs

    k = transport_kit
    for var in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "http_proxy", "https_proxy"):
        monkeypatch.setenv(var, "http://evil-proxy.example.test:8080")
    monkeypatch.setenv("SSL_CERT_FILE", "/nonexistent/evil.pem")
    monkeypatch.setenv("SSL_CERT_DIR", "/nonexistent")

    kwargs = build_client_kwargs(ClientConfig(), injected_transport=False)
    assert kwargs["trust_env"] is False
    assert kwargs["follow_redirects"] is False
    assert kwargs["verify"] is True  # TLS verification is on by default
    assert "proxy" not in kwargs

    sync = Transport(ClientConfig(), StaticCredentialProvider(k.TOKEN))
    assert sync._client.trust_env is False
    assert sync._client._mounts == {}
    assert sync._client.follow_redirects is False
    sync.close()

    async_t = AsyncTransport(ClientConfig(), StaticCredentialProvider(k.TOKEN))
    assert async_t._client.trust_env is False
    assert async_t._client._mounts == {}
    # no running loop needed to close an unused client in this check
    import asyncio

    asyncio.run(async_t.aclose())


def test_proxy_comes_only_from_the_admin_approved_network_config():
    from AnarchyBots.transport._httpx import build_client_kwargs

    cfg = ClientConfig(network=NetworkConfig(admin_approved=True, proxy_url=PROXY_URL))
    assert build_client_kwargs(cfg, injected_transport=False)["proxy"] == PROXY_URL
    # an injected transport (tests) bypasses proxy / TLS construction entirely
    assert "proxy" not in build_client_kwargs(cfg, injected_transport=True)


async def test_clients_never_share_credentials_or_state(transport_kit):
    import asyncio

    from AnarchyBots.auth import StaticCredentialProvider
    from AnarchyBots.testing.clock import FakeClock
    from AnarchyBots.transport import AsyncTransport

    k = transport_kit
    tokens = [f"anb_test_bot{i:03d}_" + "x" * 20 for i in range(20)]
    scripts = [k.Script(k.ok({"i": i}), repeat=True) for i in range(20)]
    transports = [
        AsyncTransport(
            k.make_config(),
            StaticCredentialProvider(tokens[i]),
            httpx_transport=httpx.MockTransport(scripts[i]),
            clock=FakeClock(),
            bot_id_getter=lambda i=i: f"bot-{i}",
        )
        for i in range(20)
    ]
    await asyncio.gather(
        *(t.request(k.send_message(key=f"key-{i}")) for i, t in enumerate(transports))
    )
    for i, script in enumerate(scripts):
        assert script.calls == 1
        assert script.requests[0].headers["authorization"] == f"Bot {tokens[i]}"
        assert script.requests[0].headers["idempotency-key"] == f"key-{i}"
    assert len({id(t.executor.tracker) for t in transports}) == 20
    assert len({id(t.executor.policy) for t in transports}) == 20
    assert all(len(t.executor.tracker) == 1 for t in transports)
    await asyncio.gather(*(t.aclose() for t in transports))


def test_no_module_level_mutable_state_in_transport_or_retry():
    import importlib
    import pkgutil
    from collections import OrderedDict, deque

    import AnarchyBots.retry
    import AnarchyBots.transport

    mutable = (dict, list, set, bytearray, OrderedDict, deque)
    offenders: list[str] = []
    for package in (AnarchyBots.transport, AnarchyBots.retry):
        for info in pkgutil.iter_modules(package.__path__, package.__name__ + "."):
            module = importlib.import_module(info.name)
            for name, value in vars(module).items():
                if name.startswith("__"):
                    continue
                if isinstance(value, mutable):
                    offenders.append(f"{info.name}.{name}")
    assert offenders == []


async def test_error_body_is_a_redacted_copy_not_the_live_response(make, transport_kit):
    k = transport_kit
    h = make(k.fixture_response("errors/_http/error_message_echoes_token.json"))
    with pytest.raises(AnarchyError) as info:
        await h.request(k.get_me())
    body = info.value.body
    assert body is not None
    assert k.TOKEN not in json.dumps(body)
    assert k.TOKEN not in (info.value.safe_message or "")
