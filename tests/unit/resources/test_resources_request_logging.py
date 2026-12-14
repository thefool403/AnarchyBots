"""Automatic request logging: on when a logger / a verbose ``LoggingConfig`` is given, otherwise off (and free)."""

# ruff: noqa: PT018

from __future__ import annotations

import contextlib
import logging
from typing import Any

import httpx
import pytest

from AnarchyBots import AnarchyClient, AsyncAnarchyClient
from AnarchyBots.config import ClientConfig, LoggingConfig
from AnarchyBots.observability import ObservabilityHooks
from AnarchyBots.resources._wiring import build_wiring
from AnarchyBots.testing import FakeAnarchyServer

SECRET_HEADER = "Bot "


def make_world(kind: str = "developer") -> tuple[FakeAnarchyServer, Any]:
    server = FakeAnarchyServer()
    thread = server.add_thread(thread_id="48213", title="General")
    bot = server.create_bot(kind=kind, name="Logger")
    server.add_bot_to_thread(bot, thread)
    return server, bot


def wiring_hooks(**kwargs: Any) -> list[object]:
    base: dict[str, Any] = {
        "token": "anb_test_0123456789abcdef0123456789abcdef",
        "credentials": None,
        "config": None,
        "bot_id": None,
        "rate_limiter": None,
        "rate_limit_backend": None,
        "ip_coordinator": None,
        "logger": None,
        "hooks": None,
        "metrics": None,
        "tracer": None,
        "media_cache": None,
        "media_guard": None,
        "upload_content_type": "sniffed",
        "clock": None,
        "use_asyncio": False,
    }
    base.update(kwargs)
    return build_wiring(**base).hooks


# --------------------------------------------------------------------------- what gets attached
def test_nothing_is_attached_at_the_default_level_without_logger_metrics_or_tracer() -> None:
    assert wiring_hooks() == []
    assert wiring_hooks(config=ClientConfig(logging=LoggingConfig(level="WARNING"))) == []
    assert wiring_hooks(config=ClientConfig(logging=LoggingConfig(level="ERROR"))) == []


@pytest.mark.parametrize("level", ["INFO", "DEBUG"])
def test_a_verbose_level_attaches_the_logging_hooks(level: str) -> None:
    hooks = wiring_hooks(config=ClientConfig(logging=LoggingConfig(level=level)))
    assert [type(h) for h in hooks] == [ObservabilityHooks]


def test_a_logger_attaches_the_logging_hooks_even_at_the_default_level() -> None:
    hooks = wiring_hooks(logger=logging.getLogger("my.app.anarchy"))
    assert [type(h) for h in hooks] == [ObservabilityHooks]


def test_a_caller_supplied_observability_hooks_is_not_doubled() -> None:
    mine = ObservabilityHooks()
    hooks = wiring_hooks(hooks=[mine], config=ClientConfig(logging=LoggingConfig(level="DEBUG")))
    assert hooks == [mine]


# --------------------------------------------------------------------------- what gets logged
def run_sync(config: ClientConfig | None, **kwargs: Any) -> None:
    server, bot = make_world()
    with AnarchyClient(
        bot.token, config=config, httpx_transport=server.sync_transport(), **kwargs
    ) as client:
        client.me()
        client.send_message(thread_id="48213", content="a private message body")


def test_default_client_emits_no_request_records(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.DEBUG, logger="AnarchyBots")
    run_sync(None)
    assert [r for r in caplog.records if "http." in r.getMessage()] == []


def test_debug_level_logs_every_request_and_response(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.DEBUG, logger="AnarchyBots")
    run_sync(ClientConfig(logging=LoggingConfig(level="DEBUG")))
    text = "\n".join(r.getMessage() for r in caplog.records)
    assert "http.request" in text and "http.response" in text
    assert "GET /me" in text and "POST /threads/:threadId/messages" in text
    assert "private message body" not in text  # chat content is never logged by default


async def test_async_client_logs_the_same_way(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.DEBUG, logger="AnarchyBots")
    server, bot = make_world()
    async with AsyncAnarchyClient(
        bot.token,
        config=ClientConfig(logging=LoggingConfig(level="DEBUG")),
        httpx_transport=server.async_transport(),
    ) as client:
        await client.me()
    text = "\n".join(r.getMessage() for r in caplog.records)
    assert "http.request" in text and "http.response" in text and "GET /me" in text


def test_a_passed_logger_receives_the_records(caplog: pytest.LogCaptureFixture) -> None:
    mine = logging.getLogger("my.app.anarchy")
    caplog.set_level(logging.DEBUG, logger="my.app.anarchy")
    run_sync(ClientConfig(logging=LoggingConfig(level="DEBUG")), logger=mine)
    assert any(
        r.name == "my.app.anarchy" and "http.response" in r.getMessage() for r in caplog.records
    )


def test_info_level_reports_failures_and_retries_not_every_request(
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.INFO, logger="AnarchyBots")
    calls = {"n": 0}

    def flaky(request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        if calls["n"] == 1:
            return httpx.Response(
                503,
                headers={"Retry-After": "0"},
                json={"anarchy:statuscode": 503, "anarchy:error": "unavailable"},
            )
        return httpx.Response(
            200,
            json={
                "anarchy:statuscode": 0,
                "bot": {"botId": "b", "uid": "u", "name": "n"},
                "threadIds": [],
                "threadList": [],
            },
        )

    with AnarchyClient(
        "anb_test_0123456789abcdef0123456789abcdef",
        config=ClientConfig(logging=LoggingConfig(level="INFO")),
        httpx_transport=httpx.MockTransport(flaky),
    ) as client:
        with contextlib.suppress(Exception):  # the shape of the final answer is irrelevant here
            client.me()
    text = "\n".join(r.getMessage() for r in caplog.records)
    assert "http.attempt_failed" in text or "http.retry" in text
    assert "http.request" not in text  # per-request lines are DEBUG only


# --------------------------------------------------------------------------- redaction
def test_no_secret_ever_reaches_a_log_line(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.DEBUG, logger="AnarchyBots")
    server, bot = make_world(kind="community")
    server.add_live_room(thread="48213")
    with AnarchyClient(
        bot.token,
        config=ClientConfig(logging=LoggingConfig(level="DEBUG")),
        httpx_transport=server.sync_transport(),
    ) as client:
        client.me()
        grant = client.live.join("48213")
        client.live.leave("48213")
    assert grant.reveal_token()  # a real LiveKit-style token existed
    blob = "\n".join(
        r.getMessage() + " " + str(r.__dict__.get("args", "")) + " " + (r.exc_text or "")
        for r in caplog.records
    )
    assert "http.response" in blob  # logging really was on
    assert bot.token not in blob
    assert grant.reveal_token() not in blob
    assert "Authorization" not in blob and SECRET_HEADER + bot.token not in blob
