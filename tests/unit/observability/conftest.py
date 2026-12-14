"""Fixtures for the observability tests (builders for the transport's redacted hook views)."""

from __future__ import annotations

import logging
from dataclasses import dataclass
from types import MappingProxyType
from typing import TYPE_CHECKING, Any

import pytest

from AnarchyBots.exceptions import NetworkError
from AnarchyBots.transport.hooks import ErrorInfo, RequestInfo, ResponseInfo, RetryInfo

if TYPE_CHECKING:
    from collections.abc import Iterator

SEND = "POST /threads/:threadId/messages"
TOKEN = "anb_test_0123456789abcdef0123456789abcdef"  # synthetic


@dataclass
class Builders:
    """Factory for the frozen hook views the transport hands to hooks."""

    def request(
        self,
        *,
        request_id: str = "req-1",
        method: str = "POST",
        endpoint: str = SEND,
        attempt: int = 1,
        safety: str = "keyed",
        bot_id: str | None = "6f1c2b9e-3d4a-4e5f-8a7b-1c2d3e4f5a6b",
        url: str = "https://api.anarchyapps.org/bot-api/v1/threads/48213/messages",
    ) -> RequestInfo:
        return RequestInfo(
            request_id=request_id,
            method=method,
            endpoint=endpoint,
            url=url,
            attempt=attempt,
            safety=safety,
            headers=MappingProxyType({"Authorization": "***"}),
            body_size=17,
            bot_id=bot_id,
        )

    def response(
        self,
        request: RequestInfo | None = None,
        *,
        http_status: int = 200,
        duration: float = 0.05,
        rule: str | None = None,
        cause: str | None = None,
        retry_after: float | None = None,
        replayed: bool = False,
        will_retry: bool = False,
    ) -> ResponseInfo:
        return ResponseInfo(
            request=request or self.request(),
            http_status=http_status,
            headers=MappingProxyType({}),
            duration=duration,
            replayed=replayed,
            retry_after=retry_after,
            rule=rule,
            cause=cause,
            will_retry=will_retry,
            retry_delay=1.0 if will_retry else None,
        )

    def error(
        self,
        request: RequestInfo | None = None,
        *,
        error: BaseException | None = None,
        error_type: str | None = None,
        message: str = "connection reset",
        duration: float = 0.2,
        will_retry: bool = False,
        reason: str = "network_error",
        cause: str | None = None,
        http_status: int | None = None,
    ) -> ErrorInfo:
        err = error if error is not None else NetworkError("connection reset")
        return ErrorInfo(
            request=request or self.request(),
            error=err,
            error_type=error_type or type(err).__name__,
            message=message,
            duration=duration,
            will_retry=will_retry,
            reason=reason,
            retry_delay=0.5 if will_retry else None,
            cause=cause,
            http_status=http_status,
        )

    def retry(
        self,
        request: RequestInfo | None = None,
        *,
        reason: str = "rate_limited",
        delay: float = 2.0,
        next_attempt: int = 2,
        http_status: int | None = 429,
        cause: str | None = "rate_limited",
    ) -> RetryInfo:
        return RetryInfo(
            request=request or self.request(),
            next_attempt=next_attempt,
            delay=delay,
            reason=reason,
            error_type="RateLimitError",
            http_status=http_status,
            cause=cause,
        )


@pytest.fixture
def build() -> Builders:
    return Builders()


@pytest.fixture
def token() -> str:
    return TOKEN


@pytest.fixture
def anarchy_logger_state() -> Iterator[logging.Logger]:
    """The ``AnarchyBots`` logger with its handlers/level restored after the test."""
    logger = logging.getLogger("AnarchyBots")
    handlers = list(logger.handlers)
    level = logger.level
    propagate = logger.propagate
    yield logger
    for h in list(logger.handlers):
        if h not in handlers:
            logger.removeHandler(h)
    logger.setLevel(level)
    logger.propagate = propagate


def fields_of(record: logging.LogRecord) -> dict[str, Any]:
    """Structured fields of a record produced by the observability logger."""
    msg = record.msg
    return dict(getattr(msg, "fields", {}))
