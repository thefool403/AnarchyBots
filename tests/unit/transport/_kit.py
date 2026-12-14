"""Shared helpers for the transport / retry / security tests (loaded by path from the conftests)."""

from __future__ import annotations

import json
import ssl
from collections.abc import Callable
from pathlib import Path
from typing import Any

import httpx

from AnarchyBots.auth import StaticCredentialProvider
from AnarchyBots.config import ClientConfig, HTTPConfig, RetryConfig
from AnarchyBots.testing.clock import FakeClock
from AnarchyBots.transport import AsyncTransport, RequestSpec, Transport

TOKEN = "anb_test_0123456789abcdef0123456789abcdef"
FIXTURES = Path(__file__).resolve().parents[2] / "fixtures"
THREAD = "48213"

Step = httpx.Response | BaseException | Callable[[httpx.Request], httpx.Response | BaseException]


def envelope(**data: Any) -> dict[str, Any]:
    return {
        "anarchy:statuscode": 0,
        "anarchy:timestamp": "2026-11-11T12:00:00.123Z",
        "anarchy:duration": "4",
        **data,
    }


def ok(
    data: dict[str, Any] | None = None, *, headers: dict[str, str] | None = None
) -> httpx.Response:
    return httpx.Response(
        200, json=envelope(**(data if data is not None else {"ok": True})), headers=headers
    )


def api_error(
    status: int,
    cause: str,
    *,
    code: int | None = None,
    message: str = "boom",
    field: str | None = None,
    headers: dict[str, str] | None = None,
) -> httpx.Response:
    body: dict[str, Any] = {
        "anarchy:statuscode": code if code is not None else status,
        "anarchy:timestamp": "2026-11-11T12:00:00.123Z",
        "anarchy:duration": "2",
        "anarchy:message": message,
        "anarchy:error": cause,
    }
    if field:
        body["anarchy:field"] = field
    return httpx.Response(status, json=body, headers=headers)


def chained(outer: BaseException, inner: BaseException) -> BaseException:
    """``outer`` with ``__cause__ = inner`` (as httpx does for wrapped socket/ssl errors)."""
    outer.__cause__ = inner
    return outer


def tls_error() -> BaseException:
    return chained(
        httpx.ConnectError("[SSL: CERTIFICATE_VERIFY_FAILED]"),
        ssl.SSLCertVerificationError("certificate verify failed"),
    )


def fixture_response(relative: str) -> Callable[[httpx.Request], httpx.Response]:
    """A step that replays an upstream-shaped fixture (``errors/..json`` / ``responses/..json``)."""
    spec = json.loads((FIXTURES / relative).read_text(encoding="utf-8"))["response"]

    def step(_request: httpx.Request) -> httpx.Response:
        headers = dict(spec.get("headers", {}))
        if "body_file" in spec:
            return httpx.Response(
                spec["status"], content=(FIXTURES / spec["body_file"]).read_bytes(), headers=headers
            )
        return httpx.Response(spec["status"], json=spec["body"], headers=headers)

    return step


class Script:
    """A scripted ``httpx`` handler: each call consumes the next step; the last step repeats if ``repeat``."""

    def __init__(self, *steps: Step, repeat: bool = False) -> None:
        self.steps = list(steps)
        self.repeat = repeat
        self.requests: list[httpx.Request] = []
        self.bodies: list[bytes] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        index = len(self.requests)
        self.requests.append(request)
        self.bodies.append(request.read())
        if index >= len(self.steps):
            if not self.repeat:
                msg = f"script exhausted at request #{index + 1}: {request.method} {request.url}"
                raise AssertionError(msg)
            index = len(self.steps) - 1
        step = self.steps[index]
        if callable(step) and not isinstance(step, (httpx.Response, BaseException)):
            step = step(request)
        if isinstance(step, BaseException):
            raise step
        if isinstance(step, httpx.Response) and index == len(self.steps) - 1 and self.repeat:
            # httpx responses are single-use: rebuild an identical one for repeats
            return httpx.Response(step.status_code, headers=step.headers, content=step.content)
        return step

    @property
    def calls(self) -> int:
        return len(self.requests)


def make_config(
    *,
    max_attempts: int = 3,
    jitter: str = "none",
    base_delay: float = 0.5,
    max_elapsed: float = 60.0,
    max_retry_after: float = 60.0,
    max_delay: float = 30.0,
    retry_unsafe_on_503: bool = False,
    retry_reads: bool = True,
    allow_retry_beyond_dedup: bool = False,
    circuit_breaker: Any = None,
    http: dict[str, Any] | None = None,
) -> ClientConfig:
    retry = RetryConfig(
        max_attempts=max_attempts,
        jitter=jitter,  # type: ignore[arg-type]
        base_delay=base_delay,
        max_elapsed=max_elapsed,
        max_retry_after=max_retry_after,
        max_delay=max_delay,
        retry_unsafe_on_503=retry_unsafe_on_503,
        retry_reads=retry_reads,
        allow_retry_beyond_dedup=allow_retry_beyond_dedup,
        circuit_breaker=circuit_breaker,
    )
    return ClientConfig(retry=retry, http=HTTPConfig(**(http or {})))


class StubLimiter:
    """A recording :class:`RateLimitGate`."""

    def __init__(self, *, fail_on: int | None = None, error: BaseException | None = None) -> None:
        self.acquired: list[tuple[str, str | None]] = []
        self.sync_acquired: list[tuple[str, str | None]] = []
        self.notes: list[dict[str, Any]] = []
        self.fail_on = fail_on
        self.error = error

    def _maybe_fail(self, count: int) -> None:
        if self.fail_on is not None and count == self.fail_on and self.error is not None:
            raise self.error

    async def acquire(
        self, endpoint: str, *, thread_id: str | None = None, max_wait: float | None = None
    ) -> object:
        self.acquired.append((endpoint, thread_id))
        self._maybe_fail(len(self.acquired))
        return object()

    def acquire_sync(
        self, endpoint: str, *, thread_id: str | None = None, max_wait: float | None = None
    ) -> object:
        self.sync_acquired.append((endpoint, thread_id))
        self._maybe_fail(len(self.sync_acquired))
        return object()

    def note_response(
        self,
        endpoint: str,
        *,
        status: int,
        rule: str | None,
        retry_after: float | None,
        thread_id: str | None = None,
    ) -> None:
        self.notes.append(
            {
                "endpoint": endpoint,
                "status": status,
                "rule": rule,
                "retry_after": retry_after,
                "thread_id": thread_id,
            }
        )

    @property
    def charged(self) -> int:
        return len(self.acquired) + len(self.sync_acquired)


class Harness:
    """One transport (sync or async) wired to a :class:`Script`, with a uniform ``await request()``."""

    def __init__(
        self,
        flavor: str,
        script: Script,
        *,
        config: ClientConfig | None = None,
        clock: FakeClock | None = None,
        limiter: Any = None,
        hooks: Any = None,
        token: str = TOKEN,
        **kwargs: Any,
    ) -> None:
        self.flavor = flavor
        self.script = script
        self.clock = clock if clock is not None else FakeClock()
        self.config = config if config is not None else make_config()
        mock = httpx.MockTransport(script)
        creds = StaticCredentialProvider(token)
        common: dict[str, Any] = {
            "limiter": limiter,
            "hooks": hooks,
            "clock": self.clock,
            "bot_id_getter": lambda: "6f1c2b9e-3d4a-4e5f-8a7b-1c2d3e4f5a6b",
            **kwargs,
        }
        self.transport: AsyncTransport | Transport
        if flavor == "async":
            self.transport = AsyncTransport(self.config, creds, httpx_transport=mock, **common)
        else:
            self.transport = Transport(self.config, creds, httpx_transport=mock, **common)

    async def request(self, spec: RequestSpec) -> Any:
        if isinstance(self.transport, AsyncTransport):
            return await self.transport.request(spec)
        return self.transport.request(spec)

    async def close(self) -> None:
        if isinstance(self.transport, AsyncTransport):
            await self.transport.aclose()
        else:
            self.transport.close()


# ---------------------------------------------------------------------------- canned specs
def get_me() -> RequestSpec:
    return RequestSpec("GET", "GET /me", "/me", safety="read")


def send_message(
    content: str = "hi", *, key: str | None = None, thread: str = THREAD
) -> RequestSpec:
    return RequestSpec(
        "POST",
        "POST /threads/:threadId/messages",
        f"/threads/{thread}/messages",
        json={"content": content},
        thread_id=thread,
        safety="keyed",
        idempotency_key=key,
    )


def upload_media(data: bytes = b"\x89PNG\r\n\x1a\nfake") -> RequestSpec:
    return RequestSpec(
        "POST",
        "POST /media",
        "/media",
        content=data,
        content_type="image/png",
        safety="unsafe",
    )


def patch_me(**body: Any) -> RequestSpec:
    return RequestSpec("PATCH", "PATCH /me", "/me", json=body or {"status": "x"}, safety="unsafe")


def delete_message(message_id: str = "90211") -> RequestSpec:
    return RequestSpec(
        "DELETE",
        "DELETE /threads/:threadId/messages/:messageId",
        f"/threads/{THREAD}/messages/{message_id}",
        thread_id=THREAD,
        safety="idempotent",
        allow_empty=True,
    )
