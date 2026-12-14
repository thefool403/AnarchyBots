"""Turn SDK exceptions into short, actionable, **secret-free** CLI messages."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from AnarchyBots.cli._output import safe_text
from AnarchyBots.exceptions import (
    AnarchyError,
    APIError,
    AuthenticationError,
    CapabilityError,
    CircuitOpenError,
    ConfigurationError,
    DeliveryUncertainError,
    LocalRateLimitError,
    NetworkError,
    ProtocolError,
    RateLimitError,
    RequestTimeoutError,
    ServiceUnavailableError,
    ValidationError,
    WebhookModeError,
)
from AnarchyBots.utils.redact import redact_text

__all__ = ["ErrorReport", "describe_error"]


@dataclass(frozen=True, slots=True)
class ErrorReport:
    """A printable view of an exception: ``summary`` always, ``hint`` when we know what to try."""

    type: str
    summary: str
    hint: str | None = None
    cause: str | None = None
    http_status: int | None = None

    def as_dict(self) -> dict[str, Any]:
        """JSON-ready form (used with ``--json`` on stderr)."""
        return {
            "error": {
                "type": self.type,
                "cause": self.cause,
                "httpStatus": self.http_status,
                "message": self.summary,
                "hint": self.hint,
            }
        }


def _api_summary(exc: APIError) -> str:
    parts = [exc.cause or "api_error"]
    if exc.http_status is not None:
        parts.append(f"(HTTP {exc.http_status})")
    text = " ".join(parts)
    if exc.safe_message:
        text += f": {safe_text(exc.safe_message, 200)}"
    if exc.field:
        text += f" [field {safe_text(exc.field, 80)}]"
    return text


def describe_error(exc: BaseException) -> ErrorReport:  # noqa: PLR0911 - one branch per error family
    """Summarise ``exc`` for a human: what happened and, where known, what to try next."""
    name = type(exc).__name__
    if isinstance(exc, WebhookModeError):
        return ErrorReport(
            name,
            f"polling refused: {_api_summary(exc)}",
            "This bot receives events by webhook; polling and webhooks are exclusive. Remove the "
            "webhook in the app/portal to poll, or inspect deliveries with `webhook-failures` "
            "and `webhook-test`.",
            exc.cause,
            exc.http_status,
        )
    if isinstance(exc, AuthenticationError):
        return ErrorReport(
            name,
            f"the token was rejected: {_api_summary(exc)}",
            "Check the token in your environment variable. A rotated token, or the token of a "
            "deleted or banned bot, stops working at once.",
            exc.cause,
            exc.http_status,
        )
    if isinstance(exc, RateLimitError):
        wait = f"; retry after {exc.retry_after:g} s" if exc.retry_after is not None else ""
        rule = f" (rule {safe_text(exc.rule, 40)})" if exc.rule else ""
        return ErrorReport(
            name,
            f"rate limited{rule}{wait}",
            "Wait before trying again; the limits are listed in docs/upstream-contract.md.",
            exc.cause,
            exc.http_status,
        )
    if isinstance(exc, ServiceUnavailableError):
        return ErrorReport(
            name,
            _api_summary(exc),
            "The service may be restarting; try again in a few seconds.",
            exc.cause,
            exc.http_status,
        )
    if isinstance(exc, APIError):
        hint = (
            "Only community bots can use live rooms." if isinstance(exc, CapabilityError) else None
        )
        return ErrorReport(name, _api_summary(exc), hint, exc.cause, exc.http_status)
    if isinstance(exc, RequestTimeoutError):
        return ErrorReport(
            name,
            f"the request timed out ({safe_text(getattr(exc, 'phase', None))})",
            "Check connectivity or raise --timeout.",
        )
    if isinstance(exc, NetworkError):
        return ErrorReport(
            name,
            "could not reach the API (network, DNS or TLS error)",
            "Check your connection, proxy and system clock; the SDK verifies TLS certificates.",
        )
    if isinstance(exc, DeliveryUncertainError):
        return ErrorReport(
            name,
            "the request may or may not have taken effect (the connection failed mid-request)",
            "Check the result before repeating a state-changing call.",
        )
    if isinstance(exc, (ProtocolError, CircuitOpenError, LocalRateLimitError)):
        return ErrorReport(name, safe_text(redact_text(str(exc)), 300))
    if isinstance(exc, (ConfigurationError, ValidationError)):
        return ErrorReport(name, safe_text(redact_text(str(exc)), 600))
    if isinstance(exc, AnarchyError):
        return ErrorReport(name, safe_text(redact_text(str(exc)), 300))
    return ErrorReport(name, f"unexpected {name}: {safe_text(redact_text(str(exc)), 300)}")
