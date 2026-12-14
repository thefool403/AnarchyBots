"""Shared REST test harness: a scripted MockTransport and a flavour-agnostic ``Api`` wrapper.

Imported by the conftest files of ``tests/unit/resources``, ``tests/contract`` and ``tests/integration/rest`` (they
put this directory on ``sys.path``; there are deliberately no ``__init__.py`` files under ``tests/``).
"""

from __future__ import annotations

import inspect
import json
from collections import deque
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

import httpx

from AnarchyBots import AnarchyClient, AsyncAnarchyClient
from AnarchyBots.config import ClientConfig, RateLimitConfig
from AnarchyBots.testing import FakeClock

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping

TOKEN = "anb_test_0123456789abcdef0123456789abcdef"
ME_BODY = {
    "bot": {
        "botId": "6f1c2b9e-3d4a-4e5f-8a7b-1c2d3e4f5a6b",
        "uid": "b0715e2c-8a3f-4c6d-9e1b-2a3c4d5e6f70",
        "name": "DJ",
        "webhookUrl": None,
        "status": 0,
        "ndcId": 12,
        "readAllMessages": False,
        "commandPrefix": "!",
        "statusText": None,
        "createdTime": "2026-11-11T12:00:00.000Z",
        "icon": None,
        "kind": "developer",
        "eventsMode": "polling",
    },
    "threadIds": ["48213"],
    "threadList": [
        {
            "threadId": "48213",
            "ndcId": 12,
            "title": "General",
            "icon": None,
            "addedTime": "2026-11-11T12:00:00.000Z",
        }
    ],
    "webhook": None,
}


def envelope(body: Mapping[str, Any] | None = None) -> dict[str, Any]:
    """A success answer with the ``anarchy:*`` envelope."""
    return {
        "anarchy:statuscode": 0,
        "anarchy:timestamp": "2026-11-11T12:00:00.123Z",
        "anarchy:duration": "4",
        **(body or {}),
    }


def error_body(
    cause: str, status: int = 400, message: str = "boom", **extra: Any
) -> dict[str, Any]:
    return {
        "anarchy:statuscode": status,
        "anarchy:timestamp": "2026-11-11T12:00:00.123Z",
        "anarchy:duration": "2",
        "anarchy:message": message,
        "anarchy:error": cause,
        **extra,
    }


class Script:
    """A scripted HTTP handler that records every request."""

    def __init__(self) -> None:
        self.requests: list[httpx.Request] = []
        self._queue: deque[Callable[[httpx.Request], httpx.Response]] = deque()
        self.fallback: Callable[[httpx.Request], httpx.Response] | None = None

    def push(
        self,
        body: Any = None,
        *,
        status: int = 200,
        headers: Mapping[str, str] | None = None,
        raw: bytes | None = None,
        wrap: bool = True,
        times: int = 1,
    ) -> Script:
        for _ in range(times):
            if raw is not None:
                self._queue.append(
                    lambda _r, raw=raw: httpx.Response(status, content=raw, headers=headers)
                )
            else:
                payload = envelope(body) if wrap and status < 400 else body
                self._queue.append(
                    lambda _r, payload=payload: httpx.Response(
                        status, json=payload, headers=headers
                    )
                )
        return self

    def push_error(self, cause: str, status: int, **kw: Any) -> Script:
        headers = kw.pop("headers", None)
        times = kw.pop("times", 1)
        return self.push(
            error_body(cause, status, **kw), status=status, headers=headers, wrap=False, times=times
        )

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if self._queue:
            return self._queue.popleft()(request)
        if self.fallback is not None:
            return self.fallback(request)
        return httpx.Response(500, json=error_body("internal", 500, "script exhausted"))

    # ---------------------------------------------------------------- inspection helpers
    @property
    def last(self) -> httpx.Request:
        return self.requests[-1]

    @staticmethod
    def json_body(request: httpx.Request) -> Any:
        return json.loads(request.content) if request.content else None

    @staticmethod
    def path(request: httpx.Request) -> str:
        return request.url.raw_path.decode().partition("?")[0].removeprefix("/bot-api/v1")


@dataclass
class Api:
    """Calls ``client.<dotted.path>(...)`` and awaits the result when the client is asynchronous."""

    client: Any
    is_async: bool
    script: Script

    async def __call__(self, dotted: str, /, *args: Any, **kwargs: Any) -> Any:
        target: Any = self.client
        for part in dotted.split("."):
            target = getattr(target, part)
        result = target(*args, **kwargs)
        if inspect.isawaitable(result):
            result = await result
        return result

    async def aclose(self) -> None:
        if self.is_async:
            await self.client.aclose()
        else:
            self.client.close()


def build_client(
    flavor: str,
    script: Script,
    *,
    clock: FakeClock | None = None,
    **kwargs: Any,
) -> Api:
    config = kwargs.pop("config", None) or ClientConfig(rate_limit=RateLimitConfig(enabled=False))
    transport = httpx.MockTransport(script)
    common: dict[str, Any] = {
        "token": TOKEN,
        "config": config,
        "httpx_transport": transport,
        "clock": clock if clock is not None else FakeClock(),
        **kwargs,
    }
    if flavor == "async":
        return Api(AsyncAnarchyClient(**common), True, script)
    return Api(AnarchyClient(**common), False, script)
