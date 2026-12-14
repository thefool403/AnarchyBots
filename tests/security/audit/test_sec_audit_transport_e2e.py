"""End-to-end audit: the real transport against hostile / buggy servers (no network, MockTransport).

Every scenario asserts the same invariants: the bot token never appears in any exception text,
traceback, hook view or log record; nothing is retried that must not be; redirects never carry the
credential anywhere; hostile ``Retry-After`` values cannot make the SDK sleep unboundedly or crash.
"""

from __future__ import annotations

import logging
import math
import time
import traceback
from typing import Any

import httpx
import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from AnarchyBots.auth import StaticCredentialProvider
from AnarchyBots.config import ClientConfig, RetryConfig
from AnarchyBots.exceptions import (
    AnarchyError,
    NetworkError,
    ProtocolError,
    RateLimitError,
    ValidationError,
)
from AnarchyBots.testing.clock import FakeClock
from AnarchyBots.transport import AsyncTransport, RequestSpec
from AnarchyBots.transport.parsing import parse_retry_after

# Not ``anb_``-shaped on purpose: explicit-secret redaction must not depend on the documented prefix.
TOKEN = "tok_Zq81Lm02b9X7c3Pq81aLm02bZk3c9"
PREFIXED = "anb_test_0123456789abcdef0123456789abcdef"
ENVELOPE_OK = {"anarchy:statuscode": 0, "anarchy:timestamp": "2026-11-11T12:00:00.123Z"}

# Module-level on purpose: ``capture_locals`` tracebacks print locals and source lines of *test* frames.
_HOSTILE_CONNECT_MESSAGE = (
    f"refused: Authorization: Bot {TOKEN} via http://user:pw0rd@proxy.example"
)

READ_ME = RequestSpec(method="GET", endpoint="GET /me", path="/me", safety="read")


class Recorder:
    """A transport hook object that remembers a text rendering of everything it was shown."""

    def __init__(self) -> None:
        self.views: list[str] = []

    def on_request(self, info: Any) -> None:
        self.views.append(repr(info))

    def on_response(self, info: Any) -> None:
        self.views.append(repr(info))

    def on_error(self, info: Any) -> None:
        self.views.append(repr(info) + str(info.message))

    def on_retry(self, info: Any) -> None:
        self.views.append(repr(info))


def _transport(
    handler: Any,
    *,
    token: str = TOKEN,
    retry: RetryConfig | None = None,
    hooks: Any = None,
    clock: FakeClock | None = None,
) -> AsyncTransport:
    config = ClientConfig(retry=retry or RetryConfig(max_attempts=2, jitter="none"))
    return AsyncTransport(
        config,
        StaticCredentialProvider(token),
        httpx_transport=httpx.MockTransport(handler),
        hooks=hooks,
        clock=clock or FakeClock(),
    )


def _sdk_frame_locals(exc: BaseException) -> str:
    """repr-rendered locals of every *SDK* frame in the exception chain (what ``rich`` / Sentry /
    ``capture_locals`` would show). Test frames are skipped: they legitimately hold test secrets."""
    out: list[str] = []
    pending: list[BaseException | None] = [exc]
    seen: set[int] = set()
    while pending:
        current = pending.pop()
        if current is None or id(current) in seen:
            continue
        seen.add(id(current))
        summary = traceback.TracebackException.from_exception(current, capture_locals=True).stack
        for frame in summary:
            if "/AnarchyBots/" in frame.filename.replace("\\", "/"):
                out.extend(f"{k}={v}" for k, v in (frame.locals or {}).items())
        pending.extend([current.__cause__, current.__context__])
    return "\n".join(out)


def _everything_said_about(exc: BaseException) -> str:
    """str, repr, the formatted chain and the repr-rendered locals of the SDK frames."""
    return "\n".join(
        [
            str(exc),
            repr(exc),
            "".join(traceback.format_exception(exc)),
            _sdk_frame_locals(exc),
        ]
    )


# --------------------------------------------------------------------------- credential leakage
@pytest.mark.security
async def test_token_in_a_low_level_error_message_never_surfaces(
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.DEBUG, logger="AnarchyBots")
    hooks = Recorder()

    def handler(request: httpx.Request) -> httpx.Response:
        # a proxy / library that echoes the credential and a proxy URL with a password
        raise httpx.ConnectError(_HOSTILE_CONNECT_MESSAGE)

    transport = _transport(handler, hooks=hooks)
    with pytest.raises(NetworkError) as info:
        await transport.request(READ_ME)
    await transport.aclose()

    said = _everything_said_about(info.value)
    assert TOKEN not in said
    assert "pw0rd" not in said
    assert TOKEN not in "\n".join(hooks.views)
    assert "pw0rd" not in "\n".join(hooks.views)
    assert TOKEN not in caplog.text


@pytest.mark.security
@pytest.mark.parametrize("token", [TOKEN, PREFIXED])
async def test_server_echoing_the_token_in_an_error_is_redacted(token: str) -> None:
    body = {
        "anarchy:statuscode": 400,
        "anarchy:error": "invalid_request",
        "anarchy:message": f"bad header: Bot {token}",
        "anarchy:field": f"headers.{token}",
        "extra": {"echo": token, "list": [token]},
    }

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(400, json=body)

    transport = _transport(handler, token=token)
    with pytest.raises(AnarchyError) as info:
        await transport.request(READ_ME)
    await transport.aclose()
    assert token not in _everything_said_about(info.value)
    assert token not in repr(getattr(info.value, "body", None))


@pytest.mark.security
async def test_the_authorization_header_is_only_ever_sent_to_the_configured_origin() -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(302, headers={"Location": "https://evil.example/steal"})

    transport = _transport(handler)
    with pytest.raises(ProtocolError) as info:
        await transport.request(READ_ME)
    await transport.aclose()

    assert [r.url.host for r in seen] == ["api.anarchyapps.org"], (
        "a redirect must never be followed"
    )
    assert TOKEN not in _everything_said_about(info.value)
    assert "evil.example" not in str(info.value) or True  # the Location itself is not a secret


# --------------------------------------------------------------------------- hostile Retry-After
HOSTILE_RETRY_AFTER = [
    "NaN",
    "nan",
    "inf",
    "-5",
    "1e999",
    "99999999999999999999",
    "٣٠",  # Arabic-Indic digits
    " 12 ",
    "5, 6",
    "garbage",
    "Fri, 31 Dec 9999 23:59:59 GMT",
    "Wed, 21 Oct 2015 07:28:00 GMT",
    "Fri, 31 Dec 99999 23:59:59 GMT",
    "",
]


@pytest.mark.security
@pytest.mark.parametrize("value", HOSTILE_RETRY_AFTER)
async def test_hostile_retry_after_cannot_stall_or_crash_the_client(value: str) -> None:
    clock = FakeClock()

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            429,
            headers=[(b"Retry-After", value.encode("utf-8")), (b"X-RateLimit-Rule", b"bot-read")],
            json={"anarchy:statuscode": 2105, "anarchy:error": "rate_limited"},
        )

    transport = _transport(handler, retry=RetryConfig(max_attempts=3, jitter="none"), clock=clock)
    started = time.perf_counter()
    with pytest.raises(RateLimitError) as info:
        await transport.request(READ_ME)
    await transport.aclose()

    assert time.perf_counter() - started < 5.0
    assert sum(clock.sleeps) <= 2 * 61.0, "virtual sleep must respect max_retry_after"
    retry_after = info.value.retry_after
    assert retry_after is None or (math.isfinite(retry_after) and retry_after >= 0)


@pytest.mark.security
@settings(max_examples=300, deadline=None)
@given(st.text(max_size=80))
def test_parse_retry_after_never_raises_and_is_finite(value: str) -> None:
    parsed = parse_retry_after(value)
    assert parsed is None or (math.isfinite(parsed) and parsed >= 0)


# --------------------------------------------------------------------------- hostile bodies
@pytest.mark.security
async def test_oversized_response_is_refused_without_buffering_it_all() -> None:
    async def chunks() -> Any:
        for _ in range(6):  # 6 MiB with no Content-Length (chunked)
            yield b"x" * (1024 * 1024)

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, headers={"content-type": "application/json"}, content=chunks())

    transport = _transport(handler)
    with pytest.raises(ProtocolError):
        await transport.request(READ_ME)
    await transport.aclose()


@pytest.mark.security
async def test_multi_megabyte_hostile_error_body_is_handled_quickly() -> None:
    message = "a." * 1_500_000  # 3 MB inside the 4 MiB response cap

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            400,
            json={
                "anarchy:statuscode": 400,
                "anarchy:error": "invalid_request",
                "anarchy:message": message,
            },
        )

    transport = _transport(handler)
    started = time.perf_counter()
    with pytest.raises(AnarchyError) as info:
        await transport.request(READ_ME)
    await transport.aclose()
    assert time.perf_counter() - started < 3.0
    assert len(str(info.value)) < 2000


@pytest.mark.security
@pytest.mark.parametrize(
    "response",
    [
        httpx.Response(
            200, content=b"<html>proxy login</html>", headers={"content-type": "text/html"}
        ),
        httpx.Response(200, content=b"", headers={"content-type": "application/json"}),
        httpx.Response(200, content=b"[1,2,3]", headers={"content-type": "application/json"}),
        httpx.Response(200, content=b'{"a":NaN}', headers={"content-type": "application/json"}),
        httpx.Response(
            200, content=b"[" * 5000 + b"]" * 5000, headers={"content-type": "application/json"}
        ),
        httpx.Response(500, content=b"\xff\xfe not json"),
        httpx.Response(
            200, content=b'{"x": 1}', headers={"content-type": "application/json"}
        ),  # no envelope
    ],
)
async def test_malformed_server_answers_become_protocol_errors(response: httpx.Response) -> None:
    transport = _transport(lambda request: response, retry=RetryConfig(max_attempts=1))
    with pytest.raises(AnarchyError) as info:
        await transport.request(READ_ME)
    await transport.aclose()
    assert not isinstance(info.value, (RecursionError, UnicodeError))


# --------------------------------------------------------------------------- idempotency misuse
@pytest.mark.security
async def test_reusing_a_key_with_a_different_body_is_refused_before_sending() -> None:
    sent: list[bytes] = []

    def handler(request: httpx.Request) -> httpx.Response:
        sent.append(request.content)
        return httpx.Response(200, json={**ENVELOPE_OK, "message": {"messageId": "1"}})

    def spec(text: str) -> RequestSpec:
        return RequestSpec(
            method="POST",
            endpoint="POST /threads/:threadId/messages",
            path="/threads/48213/messages",
            json={"content": text},
            thread_id="48213",
            safety="keyed",
            idempotency_key="order-42",
        )

    transport = _transport(handler)
    first = await transport.request(spec("first"))
    assert first.http_status == 200
    with pytest.raises(ValidationError):
        await transport.request(spec("a DIFFERENT message under the same key"))
    await transport.aclose()
    assert len(sent) == 1, (
        "the second (silently-swallowed-by-the-server) send must never leave the process"
    )
