"""Client construction, credentials, isolation, lifecycle, sync/async parity and the lazy package exports."""

from __future__ import annotations

import inspect
import subprocess
import sys
from typing import TYPE_CHECKING, Any

import httpx
import pytest
from rest_harness import ME_BODY, TOKEN, Script, build_client, envelope

import AnarchyBots
from AnarchyBots import AnarchyClient, AsyncAnarchyClient
from AnarchyBots.auth import CallableCredentialProvider, SecretToken
from AnarchyBots.config import ClientConfig, RateLimitConfig
from AnarchyBots.exceptions import ConfigurationError, InvalidTokenError
from AnarchyBots.observability import InMemoryMetrics, InstanceLogger
from AnarchyBots.observability.metrics import HTTP_REQUESTS
from AnarchyBots.storage import MemoryStorage
from AnarchyBots.testing import FakeClock

if TYPE_CHECKING:
    from collections.abc import Callable

    from rest_harness import Api

OTHER_TOKEN = "anb_test_ffffffffffffffffffffffffffffffff"


# --------------------------------------------------------------------------- construction
@pytest.mark.parametrize("cls", [AsyncAnarchyClient, AnarchyClient])
def test_credentials_are_required_and_exclusive(cls: Any) -> None:
    with pytest.raises(ConfigurationError, match="no credentials"):
        cls()
    with pytest.raises(ConfigurationError, match="not both"):
        cls(token=TOKEN, credentials=CallableCredentialProvider(lambda: TOKEN))


@pytest.mark.parametrize("cls", [AsyncAnarchyClient, AnarchyClient])
@pytest.mark.parametrize("bad", ["", "   ", "anb_x\r\nX-Evil: 1", "tok en", "tök"])
def test_unusable_tokens_are_rejected_at_construction(cls: Any, bad: str) -> None:
    with pytest.raises(ConfigurationError):
        cls(token=bad)


@pytest.mark.parametrize("cls", [AsyncAnarchyClient, AnarchyClient])
def test_the_environment_is_never_read_implicitly(
    cls: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("ANARCHY_BOT_TOKEN", TOKEN)
    monkeypatch.setenv("BOT_TOKEN", TOKEN)
    monkeypatch.setenv("ANARCHY_API", "http://evil.example.test")
    with pytest.raises(ConfigurationError):
        cls()
    client = cls(token=TOKEN)
    assert client.config.http.base_url == "https://api.anarchyapps.org"


async def test_token_never_appears_in_repr_str_or_urls(api: Api, script: Script) -> None:
    script.push(ME_BODY)
    await api("me")
    for text in (repr(api.client), str(api.client), repr(api.client.config), str(script.last.url)):
        assert TOKEN not in text
        assert "0123456789abcdef" not in text
    assert str(script.last.url) == "https://api.anarchyapps.org/bot-api/v1/me"
    assert script.last.headers["authorization"] == f"Bot {TOKEN}"


def test_secret_token_objects_are_accepted_and_stay_hidden() -> None:
    client = AnarchyClient(token=SecretToken(TOKEN), config=ClientConfig())
    assert TOKEN not in repr(client)
    client.close()


# --------------------------------------------------------------------------- credentials
async def test_replace_token_takes_effect_on_the_next_request_and_drops_the_identity(
    api: Api, script: Script
) -> None:
    script.push(ME_BODY, times=2)
    await api("me")
    assert api.client.identity is not None
    api.client.replace_token(OTHER_TOKEN)
    assert api.client.identity is None
    await api("me")
    assert [r.headers["authorization"] for r in script.requests] == [
        f"Bot {TOKEN}",
        f"Bot {OTHER_TOKEN}",
    ]


async def test_replace_token_with_garbage_changes_nothing(api: Api, script: Script) -> None:
    with pytest.raises(ConfigurationError):
        api.client.replace_token("bad token")
    script.push(ME_BODY)
    await api("me")
    assert script.last.headers["authorization"] == f"Bot {TOKEN}"


async def test_a_credential_provider_is_asked_before_every_attempt(script: Script) -> None:
    current = [TOKEN]
    provider = CallableCredentialProvider(lambda: current[0])
    api = build_client("async", script, token=None, credentials=provider)
    try:
        script.push(ME_BODY, times=2)
        await api("me")
        current[0] = OTHER_TOKEN  # e.g. a secret manager rotated it
        await api("me")
        assert [r.headers["authorization"] for r in script.requests] == [
            f"Bot {TOKEN}",
            f"Bot {OTHER_TOKEN}",
        ]
    finally:
        await api.aclose()


async def test_an_invalid_token_error_is_not_retried(api: Api, script: Script) -> None:
    script.push_error("invalid_token", 401, times=3)
    with pytest.raises(InvalidTokenError):
        await api("me")
    assert len(script.requests) == 1
    assert TOKEN not in str(InvalidTokenError("x " + TOKEN))


# --------------------------------------------------------------------------- isolation
async def test_clients_share_nothing(script: Script) -> None:
    other = Script()
    a = build_client("async", script)
    b = build_client("async", other)
    try:
        assert a.client._ctx is not b.client._ctx
        assert a.client.media.guard is not b.client.media.guard
        assert a.client.rate_limiter is not b.client.rate_limiter
        a.client.media.trust_url("https://media.example.test/media/only-a.webp")
        assert a.client.media.is_trusted("https://media.example.test/media/only-a.webp")
        assert not b.client.media.is_trusted("https://media.example.test/media/only-a.webp")
        script.push(ME_BODY)
        await a("me")
        assert a.client.identity is not None
        assert b.client.identity is None
        assert a.client._ctx.poller_registry is not b.client._ctx.poller_registry
    finally:
        await a.aclose()
        await b.aclose()


async def test_injected_storage_is_shared_on_purpose_and_never_closed_by_the_client(
    make_api: Callable[..., Api],
) -> None:
    storage = MemoryStorage()
    api = make_api(storage=storage)
    assert api.client._storage() is storage
    await api.aclose()
    storage.cursors.set_sync("bot", "1")  # still usable: not closed


async def test_owned_storage_is_created_lazily_and_closed_with_the_client(
    make_api: Callable[..., Api],
) -> None:
    api = make_api()
    assert api.client._storage_obj is None
    storage = api.client._storage()
    assert api.client._storage() is storage
    await api.aclose()
    from AnarchyBots.exceptions import ClosedClientError

    with pytest.raises(ClosedClientError):
        api.client._storage()


# --------------------------------------------------------------------------- observability
async def test_metrics_are_opt_in_and_bound_to_the_verified_bot(
    make_api: Callable[..., Api], script: Script
) -> None:
    metrics = InMemoryMetrics(bot_kind_label=True)
    api = make_api(metrics=metrics)
    try:
        script.push(ME_BODY)
        await api("me")
        total = sum(
            value for (spec, _labels), value in metrics._counters.items() if spec is HTTP_REQUESTS
        )
        assert total >= 1
    finally:
        await api.aclose()


async def test_custom_hooks_receive_redacted_views(
    make_api: Callable[..., Api], script: Script
) -> None:
    seen: list[Any] = []

    class Hook:
        def on_request(self, info: Any) -> None:
            seen.append(info)

    api = make_api(hooks=[Hook()])
    try:
        script.push(ME_BODY)
        await api("me")
        assert seen
        assert TOKEN not in repr(seen[0])
        assert all(TOKEN not in str(v) for v in dict(seen[0].headers).values())
    finally:
        await api.aclose()


async def test_logger_arguments(make_api: Callable[..., Api], script: Script) -> None:
    import logging

    stdlib = logging.getLogger("tests.anarchy.client")
    api = make_api(logger=stdlib)
    try:
        assert isinstance(api.client._ctx.log, InstanceLogger)
    finally:
        await api.aclose()
    instance = InstanceLogger(stdlib)
    api = make_api(logger=instance)
    try:
        assert api.client._ctx.log is instance
        script.push(ME_BODY)
        await api("me")
        assert instance.bot_id == ME_BODY["bot"]["botId"]  # bound after the first verified GET /me
    finally:
        await api.aclose()


# --------------------------------------------------------------------------- rate limiting
async def test_default_limiter_spaces_out_bursts_and_reports_stats(script: Script) -> None:
    clock = FakeClock()
    api = build_client("async", script, config=ClientConfig(), clock=clock)
    try:
        script.push({"message": {"messageId": "1", "threadId": "48213"}}, times=7)
        for i in range(7):  # bot-send: burst 5, then 1 / s
            await api("messages.send", "48213", f"m{i}")
        assert sum(clock.sleeps) >= 1.0
        stats = api.client.rate_limit_stats()
        assert stats is not None
        assert api.client.pool_stats().requests_total == 7
    finally:
        await api.aclose()


async def test_a_custom_gate_is_used_as_is(script: Script) -> None:
    calls: list[str] = []

    class Gate:
        async def acquire(self, endpoint: str, **_kw: Any) -> object:
            calls.append(endpoint)
            return object()

        def acquire_sync(self, endpoint: str, **_kw: Any) -> object:
            calls.append(endpoint)
            return object()

        def note_response(self, endpoint: str, **_kw: Any) -> None:
            return None

    gate = Gate()
    for flavor in ("async", "sync"):
        script.push(ME_BODY)
        api = build_client(flavor, script, rate_limiter=gate)
        try:
            assert api.client.rate_limiter is gate
            assert api.client.rate_limit_stats() is None
            await api("me")
        finally:
            await api.aclose()
    assert calls == ["GET /me", "GET /me"]


def test_rate_limiter_and_backend_options_are_mutually_exclusive() -> None:
    from AnarchyBots.rate_limits import MemoryBackend, RateLimiter

    limiter = RateLimiter(RateLimitConfig(), bot_key="k")
    with pytest.raises(ConfigurationError, match="not both"):
        AnarchyClient(token=TOKEN, rate_limiter=limiter, rate_limit_backend=MemoryBackend())


# --------------------------------------------------------------------------- capabilities
async def test_capabilities_are_cached_and_refreshable(api: Api, script: Script) -> None:
    script.push(ME_BODY, times=2)
    caps = await api("capabilities")
    assert (caps.kind, caps.is_developer, caps.can_join_live_rooms, caps.max_live_rooms) == (
        "developer",
        True,
        False,
        0,
    )
    assert caps.receives_all_chat_messages is True
    assert caps.can_poll_events is True
    assert caps.thread_count == 1
    assert caps.webhook_paused is None
    await api("capabilities")
    assert len(script.requests) == 1
    await api("capabilities", refresh=True)
    assert len(script.requests) == 2
    with pytest.raises(AnarchyBots.CapabilityError):
        caps.require_live_rooms()


async def test_a_community_bot_has_live_rooms_but_reads_only_what_is_directed_at_it(
    api: Api, script: Script
) -> None:
    body = {**ME_BODY, "bot": {**ME_BODY["bot"], "kind": "community", "readAllMessages": False}}
    script.push(body)
    caps = await api("capabilities")
    assert (caps.can_join_live_rooms, caps.max_live_rooms) == (True, 3)
    assert caps.receives_all_chat_messages is False
    caps.require_live_rooms()  # does not raise


# --------------------------------------------------------------------------- lifecycle
async def test_context_managers_close_the_client(script: Script) -> None:
    script.push(ME_BODY, times=2)
    config = ClientConfig(rate_limit=RateLimitConfig(enabled=False))
    transport = httpx.MockTransport(script)
    async with AsyncAnarchyClient(token=TOKEN, config=config, httpx_transport=transport) as bot:
        await bot.me()
    assert bot.closed is True
    with AnarchyClient(token=TOKEN, config=config, httpx_transport=transport) as sync_bot:
        sync_bot.me()
    assert sync_bot.closed is True


async def test_close_waits_for_in_flight_requests_up_to_the_grace_period(script: Script) -> None:
    import asyncio

    release = asyncio.Event()

    async def slow(request: httpx.Request) -> httpx.Response:
        script.requests.append(request)
        await release.wait()
        return httpx.Response(200, json=envelope(ME_BODY))

    client = AsyncAnarchyClient(
        token=TOKEN,
        config=ClientConfig(rate_limit=RateLimitConfig(enabled=False)),
        httpx_transport=httpx.MockTransport(slow),
    )
    task = asyncio.create_task(client.me())
    await asyncio.sleep(0.05)
    closer = asyncio.create_task(client.aclose(grace=5.0))
    await asyncio.sleep(0.05)
    assert not closer.done()  # still waiting for the in-flight request
    release.set()
    await closer
    assert (await task).bot.name == "DJ"


async def test_cancelling_a_call_leaves_the_client_usable(script: Script) -> None:
    import asyncio

    gate = asyncio.Event()

    async def handler(request: httpx.Request) -> httpx.Response:
        script.requests.append(request)
        if len(script.requests) == 1:
            await gate.wait()
        return httpx.Response(200, json=envelope(ME_BODY))

    client = AsyncAnarchyClient(
        token=TOKEN,
        config=ClientConfig(rate_limit=RateLimitConfig(enabled=False)),
        httpx_transport=httpx.MockTransport(handler),
    )
    task = asyncio.create_task(client.me())
    await asyncio.sleep(0.05)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert (await client.me()).bot.name == "DJ"
    await client.aclose()


# --------------------------------------------------------------------------- parity
def _public(cls: type) -> dict[str, Any]:
    return {n: getattr(cls, n) for n in dir(cls) if not n.startswith("_")}


def _shape(fn: Any) -> list[tuple[str, Any, Any]]:
    return [(p.name, p.kind, p.default) for p in inspect.signature(fn).parameters.values()]


NAMESPACES = ("profile", "messages", "threads", "media", "events", "webhooks", "live")
SYNC_ONLY = {("events", "stream"): {"should_stop"}}
RENAMED = {"aclose": "close"}
# The event runtime (dispatcher, command framework, webhook workers) needs an event loop: async only by design
# (docs/events.md). The sync client offers REST + polling iteration instead (`events.stream`, `run_polling`).
ASYNC_ONLY = {
    "runtime",
    "dispatcher",
    "commands",
    "configure_runtime",
    "on",
    "add_handler",
    "remove_handler",
    "command",
    "group",
    "button",
    "use",
    "on_error",
    "on_poll_error",
    "on_missed",
    "on_message_deleted",
    "start_polling",
    "wait_polling",
    "stop_polling",
    "feed_event",
    "feed_webhook",
    "runtime_stats",
}
# Same name, deliberately different shape: async `run_polling(**options)` drives the dispatcher; sync
# `run_polling(handler, **options)` is a blocking loop that calls a plain function.
DIFFERENT_SHAPE = {"run_polling"}


def test_both_clients_expose_the_same_public_surface() -> None:
    a = {n: m for n, m in _public(AsyncAnarchyClient).items() if n not in ASYNC_ONLY}
    s = _public(AnarchyClient)
    assert {RENAMED.get(n, n) for n in a} == set(s)
    inverse = {v: k for k, v in RENAMED.items()}
    plain = {"replace_token", "rate_limit_stats", "pool_stats", "use_request"}
    for name, member in s.items():
        if name in NAMESPACES:
            continue
        a_member = a[inverse.get(name, name)]
        if not callable(member):
            continue
        assert not inspect.iscoroutinefunction(member), name
        if name in DIFFERENT_SHAPE:
            assert inspect.iscoroutinefunction(a_member), name
            continue
        assert _shape(member) == _shape(a_member), name
        if name not in plain:
            assert inspect.iscoroutinefunction(a_member), name


def test_the_event_runtime_is_async_only() -> None:
    sync_names = set(_public(AnarchyClient))
    assert not ASYNC_ONLY & sync_names
    assert set(_public(AsyncAnarchyClient)) >= ASYNC_ONLY
    assert "run_polling" in sync_names  # blocking handler loop, no event loop involved
    assert "stream" in set(_public(type(build_client("sync", Script()).client.events)))


def test_both_clients_expose_the_same_resource_namespaces_and_signatures() -> None:
    async_client = build_client("async", Script()).client
    sync_client = build_client("sync", Script()).client
    for ns in NAMESPACES:
        a, s = _public(type(getattr(async_client, ns))), _public(type(getattr(sync_client, ns)))
        assert set(a) == set(s), ns
        for name, member in s.items():
            if not callable(member):
                continue
            extra = SYNC_ONLY.get((ns, name), set())
            assert [p for p in _shape(member) if p[0] not in extra] == _shape(a[name]), (
                f"{ns}.{name}"
            )
            assert not inspect.iscoroutinefunction(member), f"{ns}.{name}"
            assert not inspect.isasyncgenfunction(member), f"{ns}.{name}"


# --------------------------------------------------------------------------- package exports
def test_lazy_exports_and_unknown_names() -> None:
    assert AnarchyBots.AsyncAnarchyClient is AsyncAnarchyClient
    assert AnarchyBots.Button.__name__ == "Button"
    assert (
        AnarchyBots.InvalidTokenError is InvalidTokenError
    )  # reachable although not listed in __all__
    assert AnarchyBots.UNSET is AnarchyBots.UNSET
    assert "AsyncAnarchyClient" in dir(AnarchyBots)
    assert AnarchyBots.__version__
    with pytest.raises(AttributeError):
        _ = AnarchyBots.DoesNotExist
    with pytest.raises(AttributeError):
        _ = AnarchyBots.ERROR_CLASSES  # internals of exceptions are not part of the root namespace
    namespace: dict[str, Any] = {}
    exec("from AnarchyBots import *", namespace)  # noqa: S102 - exercising the public star-import
    assert {"AsyncAnarchyClient", "AnarchyClient", "Button", "Embed"} <= set(namespace)


def test_importing_the_package_is_cheap_and_never_pulls_optional_dependencies() -> None:
    code = (
        "import sys, AnarchyBots\n"
        "optional = {'redis','PIL','livekit','starlette','fastapi','flask','prometheus_client','opentelemetry'}\n"
        "assert not optional & set(sys.modules), optional & set(sys.modules)\n"
        "assert 'httpx' not in sys.modules and 'pydantic' not in sys.modules\n"
        "from AnarchyBots import AsyncAnarchyClient, AnarchyClient, Button, Embed\n"
        "assert not optional & set(sys.modules), optional & set(sys.modules)\n"
    )
    result = subprocess.run(  # noqa: S603 - fixed argv: our own interpreter and a constant script
        [sys.executable, "-I", "-c", code], capture_output=True, text=True, check=False
    )
    assert result.returncode == 0, result.stderr
