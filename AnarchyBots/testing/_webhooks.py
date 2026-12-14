"""Simulated webhook delivery: URL rules, retries, the failure-streak pause, the failures list.

Semantics from upstream "Receiving events > Webhook":

* each event is ``POST``ed with ``X-Anarchy-Bot-Timestamp/-Signature/-Event-Id/-Attempt``; a
  network failure or 5xx is tried up to 3 times in all; a 4xx and a timeout are **not** retried;
* 10 failures in a row pause the webhook for 60 s (events during the pause are dropped, not
  retried, not recorded); after the pause a single probe delivery goes out and a success ends it;
* ``POST /events/test`` delivers even while paused.
"""

from __future__ import annotations

import ipaddress
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any
from urllib.parse import urlsplit

from AnarchyBots.testing import _spec as spec
from AnarchyBots.testing._util import JsonDict, dumps_bytes
from AnarchyBots.testing.signing import sign_webhook

if TYPE_CHECKING:
    from collections.abc import Callable

    from AnarchyBots.testing._state import FakeBot

__all__ = ["DeliveryOutcome", "deliver", "validate_webhook_url"]


@dataclass(slots=True)
class DeliveryOutcome:
    ok: bool
    attempts: int
    status: int | None = None
    reason: str | None = None
    detail: str | None = None
    duration_ms: int = 0

    def to_wire(self, via: str) -> JsonDict:
        """The ``delivery`` object of ``POST /events/test``."""
        out: JsonDict = {"via": via, "ok": self.ok, "attempts": self.attempts}
        if self.status is not None:
            out["status"] = self.status
        if self.reason is not None:
            out["reason"] = self.reason
        if self.detail is not None:
            out["detail"] = self.detail
        out["durationMs"] = self.duration_ms
        return out


def validate_webhook_url(url: str, *, allow_insecure: bool = False) -> None:
    """Raise ``ValueError`` with the upstream rejection text if the URL is not acceptable."""
    try:
        parts = urlsplit(url)
        host = parts.hostname
        _ = parts.port  # raises ValueError for a malformed port
    except ValueError as exc:
        raise ValueError("Invalid webhook URL") from exc
    if not parts.scheme or not host:
        raise ValueError("Invalid webhook URL")
    if parts.scheme != "https" and not (allow_insecure and parts.scheme == "http"):
        raise ValueError("The webhook must use https")
    if parts.username or parts.password:
        raise ValueError("The webhook URL cannot carry credentials")
    if allow_insecure:
        return
    lowered = host.lower()
    if (
        lowered == "localhost"
        or lowered.endswith((".local", ".internal", ".localhost"))
        or "." not in lowered
    ):
        try:
            ipaddress.ip_address(lowered)
        except ValueError:
            raise ValueError("The webhook must point to a public address") from None
    try:
        ip = ipaddress.ip_address(lowered)
    except ValueError:
        return
    if not ip.is_global:
        raise ValueError("The webhook must point to a public address")


def deliver(
    bot: FakeBot,
    event: JsonDict,
    *,
    now: float,
    monotonic: Callable[[], float],
    is_test: bool = False,
    allow_insecure: bool = False,
) -> DeliveryOutcome | None:
    """Deliver ``event`` to the bot's webhook.  Returns ``None`` if the event was dropped."""
    state = bot.webhook_state
    probe = state.paused_until is not None and not state.paused(now)
    if state.paused(now) and not is_test:
        return None  # dropped during the pause: not retried, not recorded
    if bot.webhook_busy:
        return DeliveryOutcome(False, 0, reason="busy") if is_test else None
    url = bot.webhook_url
    if url is None:  # pragma: no cover - callers check
        return None
    try:
        validate_webhook_url(url, allow_insecure=allow_insecure)
    except ValueError as exc:
        outcome = DeliveryOutcome(False, 0, reason="url_rejected", detail=str(exc))
        _record(bot, event, outcome, now)
        return outcome

    body = dumps_bytes(event)
    secret = bot.webhook_secret or ""
    handler = bot.webhook_handler
    max_attempts = 1 if probe else spec.WEBHOOK_ATTEMPTS
    started = monotonic()
    outcome = DeliveryOutcome(False, 0, reason="network")
    for attempt in range(1, max_attempts + 1):
        headers = sign_webhook(
            body, secret, int(now), event_id=str(event.get("eventId")), attempt=attempt
        )
        outcome = _attempt(handler, body, headers, attempt)
        if (
            outcome.ok
            or outcome.reason == "timeout"
            or (outcome.reason == "http_error" and (outcome.status or 0) < 500)
        ):
            break
    outcome.duration_ms = int(max(0.0, monotonic() - started) * 1000)
    _record(bot, event, outcome, now)
    return outcome


def _attempt(
    handler: Callable[[bytes, dict[str, str]], Any] | None,
    body: bytes,
    headers: dict[str, str],
    attempt: int,
) -> DeliveryOutcome:
    try:
        status = 200 if handler is None else handler(body, headers)
    except TimeoutError:
        return DeliveryOutcome(False, attempt, reason="timeout")
    except OSError as exc:
        return DeliveryOutcome(False, attempt, reason="network", detail=type(exc).__name__)
    code = 200 if status is None else int(status)
    if 200 <= code < 300:
        return DeliveryOutcome(True, attempt, status=code)
    return DeliveryOutcome(False, attempt, status=code, reason="http_error")


def _record(bot: FakeBot, event: JsonDict, outcome: DeliveryOutcome, now: float) -> None:
    state = bot.webhook_state
    if outcome.ok:
        state.last_success_time = now
        state.failure_streak = 0
        state.paused_until = None
        return
    state.last_failure_time = now
    state.last_failure_reason = outcome.reason
    state.failure_streak += 1
    state.failures.append(
        {
            "eventId": event.get("eventId"),
            "type": event.get("type"),
            "threadId": event.get("threadId"),
            "time": now,
            "reason": outcome.reason,
            "status": outcome.status,
            "attempts": outcome.attempts,
        }
    )
    del state.failures[:-500]
    if state.failure_streak >= spec.WEBHOOK_PAUSE_AFTER:
        state.paused_until = now + spec.WEBHOOK_PAUSE_S
