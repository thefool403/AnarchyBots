"""Framework-independent webhook verification.

Upstream contract (<https://api.anarchyapps.org/developers/bots#eventos>, section *Webhook*):

* every event is a ``POST`` with the event JSON and the headers ``X-Anarchy-Bot-Timestamp``
  (seconds), ``X-Anarchy-Bot-Signature: v1=<hex>``, ``X-Anarchy-Bot-Event-Id`` and
  ``X-Anarchy-Bot-Attempt``;
* the signature is ``HMAC-SHA256(secret, "<timestamp>.<raw body>")`` over the **raw bytes** of the
  body, hex-encoded;
* compare the **length before** the constant-time comparison and reject anything **older than
  5 minutes**;
* ``X-Anarchy-Bot-Event-Id`` and ``X-Anarchy-Bot-Attempt`` are *outside* the signature: they are
  for logs, **not for decisions**. De-duplicate on the ``eventId`` of the *verified body*.

This module reproduces that algorithm exactly and is deliberately stricter in a few places the
upstream text leaves open (documented in ``docs/webhooks.md``):

* the timestamp must be 1-12 ASCII digits (no sign, spaces, floats, Unicode digits);
* the signature must be exactly ``v1=`` + 64 **lower-case** hex characters (one value, no list);
* a timestamp too far in the **future** is rejected like a stale one (the upstream reference
  verifier uses ``abs()``);
* duplicated security headers are rejected;
* the body is parsed **only after** the signature verified, with size and depth limits, and the
  verified ``botId`` must be the bot this endpoint serves.

Stable failure tags (:attr:`WebhookVerificationError.reason`): ``missing_header``,
``duplicate_header``, ``bad_timestamp``, ``stale_timestamp``, ``future_timestamp``,
``bad_signature_format``, ``bad_signature``, ``body_too_large``, ``bad_body``, ``bot_mismatch``,
``no_secret``. Messages never contain header values, signatures, secrets or body content.
"""

from __future__ import annotations

import hmac
import re
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Final, cast

from pydantic import SecretStr

from AnarchyBots.constants import (
    HEADER_WEBHOOK_ATTEMPT,
    HEADER_WEBHOOK_EVENT_ID,
    HEADER_WEBHOOK_SIGNATURE,
    HEADER_WEBHOOK_TIMESTAMP,
    Limits,
)
from AnarchyBots.events.types import Event, parse_event
from AnarchyBots.exceptions import ConfigurationError, ProtocolError, WebhookVerificationError
from AnarchyBots.utils.clock import Clock, SystemClock
from AnarchyBots.utils.json import loads_limited
from AnarchyBots.webhook._headers import HeaderInput, collect_headers, single_header

if TYPE_CHECKING:
    from collections.abc import Sequence

    from AnarchyBots.config import WebhookConfig

__all__ = [
    "DEFAULT_MAX_BODY_BYTES",
    "FAILURE_REASONS",
    "MAX_SECRETS",
    "VerifiedDelivery",
    "WebhookSecret",
    "WebhookVerifier",
]

WebhookSecret = str | bytes | SecretStr
"""A webhook secret as given by the application (never logged, never in ``repr``)."""

DEFAULT_MAX_BODY_BYTES: Final = 262_144
MAX_SECRETS: Final = 16
"""Upper bound of simultaneously accepted secrets: every delivery is checked against all of them,
so an unbounded list (e.g. from a buggy resolver) would be a CPU amplifier."""
MAX_JSON_DEPTH: Final = 32
FAILURE_REASONS: Final = frozenset(
    {
        "missing_header",
        "duplicate_header",
        "bad_timestamp",
        "stale_timestamp",
        "future_timestamp",
        "bad_signature_format",
        "bad_signature",
        "body_too_large",
        "bad_body",
        "bot_mismatch",
        "no_secret",
        "insecure_transport",
        "unsupported_media_type",
        "unknown_route",
    }
)

_H_TIMESTAMP: Final = HEADER_WEBHOOK_TIMESTAMP.lower()
_H_SIGNATURE: Final = HEADER_WEBHOOK_SIGNATURE.lower()
_H_EVENT_ID: Final = HEADER_WEBHOOK_EVENT_ID.lower()
_H_ATTEMPT: Final = HEADER_WEBHOOK_ATTEMPT.lower()
_WANTED: Final = frozenset({_H_TIMESTAMP, _H_SIGNATURE, _H_EVENT_ID, _H_ATTEMPT})

_TIMESTAMP_RE: Final = re.compile(r"[0-9]{1,12}")
_SIGNATURE_RE: Final = re.compile(r"v1=([0-9a-f]{64})")
_EVENT_ID_RE: Final = re.compile(r"[A-Za-z0-9_.:-]{1,128}")
_ATTEMPT_RE: Final = re.compile(r"[0-9]{1,3}")
_HEX_PREFIX: Final = "v1="


def _fail(reason: str, *, bot_id: str | None = None) -> WebhookVerificationError:
    return WebhookVerificationError(reason=reason, bot_id=bot_id)


@dataclass(frozen=True, slots=True, repr=False)
class VerifiedDelivery:
    """A delivery whose signature, freshness, size and bot identity were verified.

    Attributes:
        event: The typed event parsed from the verified body (an ``UnknownEvent`` for a type this
            SDK does not know - never an error).
        event_id: ``eventId`` **of the verified body**; use this (never the header) to de-duplicate.
        bot_id: ``botId`` of the verified body.
        timestamp: The signed ``X-Anarchy-Bot-Timestamp`` (Unix seconds).
        raw_body: The exact verified bytes (what a durable queue should store).
        secret_index: Index (in the verifier's secret list) of the secret that matched; useful to
            see whether the old secret is still in use during a rotation. Not secret itself.
        attempt_hint: ``X-Anarchy-Bot-Attempt`` as an ``int`` or ``None``. **Unsigned: logs only.**
        header_event_id_unverified: ``X-Anarchy-Bot-Event-Id``. **Unsigned: logs only.**
    """

    event: Event
    event_id: str
    bot_id: str
    timestamp: int
    raw_body: bytes
    secret_index: int
    attempt_hint: int | None = None
    header_event_id_unverified: str | None = None

    def __repr__(self) -> str:
        return (
            f"VerifiedDelivery(type={self.event.type!r}, event_id={self.event_id!r}, "
            f"bot_id={self.bot_id!r}, timestamp={self.timestamp})"
        )


def _secret_bytes(secret: WebhookSecret) -> bytes:
    if isinstance(secret, SecretStr):
        raw: bytes | str = secret.get_secret_value()
    elif isinstance(secret, (str, bytes)):  # pyright: ignore[reportUnnecessaryIsInstance]
        raw = secret
    else:
        raise ConfigurationError("A webhook secret must be a str, bytes or SecretStr.")
    data = raw.encode("utf-8") if isinstance(raw, str) else raw
    if not data:
        raise ConfigurationError("A webhook secret must not be empty.")
    return data


class WebhookVerifier:
    """Verifies webhook deliveries for **one bot**.

    Args:
        secrets: One or more active webhook secrets, newest first. Several are accepted during a
            **secret rotation**: every delivery is checked against *all* of them (no early exit,
            so the time taken does not reveal which one matched). Retire the old one with
            :meth:`replace_secrets` / :meth:`rotate` once Anarchy signs with the new one.
        tolerance_seconds: Maximum age (and future skew) of the timestamp; capped at the
            upstream 5 minutes.
        max_body_bytes: Largest body accepted (checked before any hashing).
        clock: Wall-clock source (:meth:`Clock.time`); inject a ``FakeClock`` in tests.

    Instances hold no global state and are cheap; create one per bot.
    """

    __slots__ = ("_clock", "_keys", "max_body_bytes", "tolerance_seconds")

    def __init__(
        self,
        secrets: Sequence[WebhookSecret],
        *,
        tolerance_seconds: int = Limits.SIGNATURE_TOLERANCE_S,
        max_body_bytes: int = DEFAULT_MAX_BODY_BYTES,
        clock: Clock | None = None,
    ) -> None:
        if not 1 <= tolerance_seconds <= Limits.SIGNATURE_TOLERANCE_S:
            raise ConfigurationError(
                f"tolerance_seconds must be between 1 and {Limits.SIGNATURE_TOLERANCE_S}."
            )
        if not 1 <= max_body_bytes <= Limits.REQUEST_MAX_BYTES:
            raise ConfigurationError(
                f"max_body_bytes must be between 1 and {Limits.REQUEST_MAX_BYTES}."
            )
        self.tolerance_seconds = tolerance_seconds
        self.max_body_bytes = max_body_bytes
        self._clock: Clock = clock if clock is not None else SystemClock()
        self._keys: tuple[bytes, ...] = ()
        self.replace_secrets(secrets)

    @classmethod
    def from_config(cls, config: WebhookConfig, *, clock: Clock | None = None) -> WebhookVerifier:
        """Build a verifier from :class:`~AnarchyBots.config.WebhookConfig`."""
        return cls(
            config.secrets,
            tolerance_seconds=config.tolerance_seconds,
            max_body_bytes=config.max_body_bytes,
            clock=clock,
        )

    # ------------------------------------------------------------------ secrets
    def replace_secrets(self, secrets: Sequence[WebhookSecret]) -> None:
        """Atomically replace the active secrets (at least one is required)."""
        keys = tuple(_secret_bytes(s) for s in secrets)
        if not keys:
            raise ConfigurationError("At least one webhook secret is required.")
        if len(keys) > MAX_SECRETS:
            raise ConfigurationError(
                f"At most {MAX_SECRETS} webhook secrets can be active at once."
            )
        if len(set(keys)) != len(keys):
            raise ConfigurationError("Webhook secrets must be unique.")
        self._keys = keys  # a single reference assignment: safe against concurrent verify()

    def rotate(self, new_secret: WebhookSecret, *, keep_previous: int = 1) -> None:
        """Make ``new_secret`` primary and keep the ``keep_previous`` newest old ones valid.

        Use ``keep_previous=0`` to drop every old secret immediately.
        """
        if keep_previous < 0:
            raise ConfigurationError("keep_previous must be >= 0.")
        new_key = _secret_bytes(new_secret)
        old = tuple(k for k in self._keys if k != new_key)[:keep_previous]
        self._keys = (new_key, *old)

    @property
    def secret_count(self) -> int:
        """How many secrets are currently accepted."""
        return len(self._keys)

    def __repr__(self) -> str:
        return (
            f"WebhookVerifier(secrets={len(self._keys)}, "
            f"tolerance_seconds={self.tolerance_seconds})"
        )

    # ------------------------------------------------------------------ verification
    def verify_signature(
        self, raw_body: bytes | bytearray | memoryview, headers: HeaderInput
    ) -> tuple[int, int]:
        """Check size, headers, freshness and signature **without parsing the body**.

        Returns:
            ``(timestamp, secret_index)``.

        Raises:
            WebhookVerificationError: with a stable ``reason`` (see the module docstring).
        """
        body = bytes(raw_body) if not isinstance(raw_body, bytes) else raw_body
        if len(body) > self.max_body_bytes:
            raise _fail("body_too_large")
        found = collect_headers(headers, _WANTED)
        ts_text, ts_dup = single_header(found, _H_TIMESTAMP)
        sig_text, sig_dup = single_header(found, _H_SIGNATURE)
        if ts_dup or sig_dup:
            raise _fail("duplicate_header")
        if not ts_text or not sig_text:
            raise _fail("missing_header")
        if _TIMESTAMP_RE.fullmatch(ts_text) is None:
            raise _fail("bad_timestamp")
        timestamp = int(ts_text)
        skew = self._clock.time() - timestamp
        if skew > self.tolerance_seconds:
            raise _fail("stale_timestamp")
        if -skew > self.tolerance_seconds:
            raise _fail("future_timestamp")
        match = _SIGNATURE_RE.fullmatch(sig_text)
        if match is None:
            raise _fail(
                "bad_signature_format"
            )  # also covers a wrong length: checked before compare
        presented = bytes.fromhex(match.group(1))
        keys = self._keys
        if not keys:  # pragma: no cover - the constructor forbids an empty list
            raise _fail("no_secret")
        message = ts_text.encode("ascii") + b"." + body
        matched_index = -1
        # Evaluate EVERY secret: no short-circuit, so timing does not reveal which one matched.
        for index, key in enumerate(keys):
            expected = hmac.digest(key, message, "sha256")
            ok = hmac.compare_digest(expected, presented)
            matched_index = index if (ok and matched_index < 0) else matched_index
        if matched_index < 0:
            raise _fail("bad_signature")
        return timestamp, matched_index

    def verify(
        self,
        raw_body: bytes | bytearray | memoryview,
        headers: HeaderInput,
        *,
        expected_bot_id: str | None = None,
    ) -> VerifiedDelivery:
        """Verify one delivery and return the typed event.

        Args:
            raw_body: The **raw** request body (before any JSON parsing).
            headers: The request headers (a mapping or an iterable of ``(name, value)`` pairs).
            expected_bot_id: The bot this endpoint serves. The *verified body's* ``botId`` must
                equal it (case-insensitive UUID compare), otherwise ``bot_mismatch``. Always pass
                it in multi-bot deployments: a route or header is never proof of identity.

        Raises:
            WebhookVerificationError: the delivery must be rejected (respond 401/400/413).
        """
        body = bytes(raw_body) if not isinstance(raw_body, bytes) else raw_body
        timestamp, secret_index = self.verify_signature(body, headers)

        # From here on the body is authentic: parse it with bounded size and depth.
        try:
            parsed: object = loads_limited(
                body, max_bytes=self.max_body_bytes, max_depth=MAX_JSON_DEPTH
            )
        except ProtocolError as exc:
            raise _fail("bad_body") from exc
        if not isinstance(parsed, dict):
            raise _fail("bad_body")
        payload = cast("dict[str, Any]", parsed)
        event_id = payload.get("eventId")
        if not isinstance(event_id, str) or _EVENT_ID_RE.fullmatch(event_id) is None:
            raise _fail("bad_body")
        body_bot_id = payload.get("botId")
        if not isinstance(body_bot_id, str) or not body_bot_id:
            raise _fail("bad_body")
        if expected_bot_id is not None and body_bot_id.lower() != expected_bot_id.lower():
            raise _fail("bot_mismatch", bot_id=expected_bot_id)
        try:
            event = parse_event(payload)
        except ProtocolError as exc:  # missing/invalid ``type``
            raise _fail("bad_body") from exc

        found = collect_headers(headers, _WANTED)
        attempt_text, _ = single_header(found, _H_ATTEMPT)
        header_event_id, _ = single_header(found, _H_EVENT_ID)
        return VerifiedDelivery(
            event=event,
            event_id=event_id,
            bot_id=body_bot_id,
            timestamp=timestamp,
            raw_body=body,
            secret_index=secret_index,
            attempt_hint=(
                int(attempt_text)
                if attempt_text is not None and _ATTEMPT_RE.fullmatch(attempt_text)
                else None
            ),
            header_event_id_unverified=header_event_id[:64] if header_event_id else None,
        )
