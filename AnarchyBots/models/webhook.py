"""Webhook diagnostics: ``POST /events/test`` and ``GET /webhook/failures``."""

from __future__ import annotations

# ruff: noqa: TC001
# (pydantic resolves field annotations at runtime, so these imports must stay at module level.)
from enum import StrEnum

from pydantic import Field

from AnarchyBots.models._base import ResponseModel
from AnarchyBots.models._types import IdStr, UtcDatetime, UuidStr

__all__ = [
    "DeliveryReason",
    "DeliveryResult",
    "DeliveryVia",
    "PingInfo",
    "TestDelivery",
    "WebhookFailure",
    "WebhookFailures",
]


class DeliveryVia(StrEnum):
    """Known values of ``delivery.via`` (the field stays a plain ``str``)."""

    WEBHOOK = "webhook"
    QUEUE = "queue"


class DeliveryReason(StrEnum):
    """Known ``reason`` values of a failed delivery (the field stays a plain ``str``: new reasons
    may appear).
    """

    HTTP_ERROR = "http_error"
    TIMEOUT = "timeout"
    NETWORK = "network"
    BUSY = "busy"
    URL_REJECTED = "url_rejected"


class DeliveryResult(ResponseModel):
    """How a test delivery went: via webhook or the polling queue, attempts, last HTTP status and
    failure reason.
    """

    via: str
    ok: bool
    attempts: int | None = None
    status: int | None = None
    reason: str | None = None
    detail: str | None = None
    duration_ms: int | None = None


class PingInfo(ResponseModel):
    """The ``ping`` event echoed by ``POST /events/test`` (the full typed event lives in
    :mod:`AnarchyBots.events`).
    """

    type: str = "ping"
    event_id: UuidStr
    event_time: UtcDatetime | None = None
    bot_id: UuidStr | None = None


class TestDelivery(ResponseModel):
    """Result of ``POST /events/test``: the ``ping`` that was sent and how the delivery went."""

    __test__ = False  # not a pytest test class

    event: PingInfo
    delivery: DeliveryResult


class WebhookFailure(ResponseModel):
    """A failed webhook delivery of the last 24 h (delivery data only, never the event content)."""

    event_id: UuidStr
    type: str
    thread_id: IdStr | None = None
    time: UtcDatetime | None = None
    reason: str | None = None
    status: int | None = None
    attempts: int | None = None


class WebhookFailures(ResponseModel):
    """Result of ``GET /webhook/failures`` (newest first)."""

    webhook_url: str | None = None
    failures: tuple[WebhookFailure, ...] = Field(default=(), alias="failureList")
