"""Bounded-cardinality label normalisation for metrics and spans.

Metric labels are the classic way a monitoring system is accidentally DoS-ed: one label value per
user, per message or per thread and the series count explodes. Every label this SDK emits is
therefore mapped through a normaliser in this module that returns **one of a small, fixed set of
strings**:

* ``endpoint``    - an upstream route *template* (``"POST /threads/:threadId/messages"``), never a
  rendered path;
* ``method``      - an HTTP verb;
* ``status_class``- ``"2xx"`` … ``"5xx"`` (or ``"none"`` when no response was received);
* ``cause``       - an upstream ``anarchy:error`` cause the SDK knows, else ``"other"``;
* ``rule``        - one of the eleven upstream rate-limit rules, else ``"other"``;
* ``event_type``  - one of the thirteen upstream event types, else ``"other"``;
* ``bot_kind``    - ``"developer"`` / ``"community"``;
* ``bot``         - *opt-in only*: a salted hash of the verified bot id, with a hard cap on distinct
  values.

User ids, message ids, thread ids, nicknames and message content are **never** valid label values.
"""

from __future__ import annotations

import hashlib
import threading
from typing import Final

from AnarchyBots import exceptions as _exceptions
from AnarchyBots.constants import EVENT_TYPES
from AnarchyBots.exceptions import KNOWN_ERROR_CAUSES

__all__ = [
    "KNOWN_ENDPOINTS",
    "KNOWN_ERROR_TYPES",
    "KNOWN_EVENT_TYPES",
    "KNOWN_LIVE_STATES",
    "KNOWN_OUTCOMES",
    "KNOWN_RETRY_REASONS",
    "KNOWN_RULES",
    "NONE",
    "NO_BOT",
    "OTHER",
    "BotLabeler",
    "bot_kind_label",
    "cause_label",
    "endpoint_label",
    "error_type_label",
    "event_type_label",
    "live_state_label",
    "method_label",
    "outcome_label",
    "retry_reason_label",
    "rule_label",
    "status_class",
]

OTHER: Final = "other"
"""Bucket for any value the SDK does not recognise (forward compatibility, bounded cardinality)."""

NONE: Final = "none"
"""Label value used when a dimension does not apply (e.g. no HTTP response was received)."""

NO_BOT: Final = "none"
"""Value of the ``bot`` label when a recorder is used without being bound to a bot."""

KNOWN_ENDPOINTS: Final[frozenset[str]] = frozenset(
    {
        "GET /me",
        "PATCH /me",
        "PUT /me/icon",
        "PUT /me/cover",
        "POST /me/gallery",
        "POST /media",
        "GET /threads/:threadId",
        "POST /threads/:threadId/messages",
        "GET /threads/:threadId/messages/:messageId",
        "PATCH /threads/:threadId/messages/:messageId",
        "DELETE /threads/:threadId/messages/:messageId",
        "GET /events",
        "POST /events/test",
        "GET /webhook/failures",
        "GET /live-rooms",
        "POST /live-rooms/:threadId/join",
        "POST /live-rooms/:threadId/leave",
    }
)
"""The 17 documented upstream routes, as templates (``:threadId`` placeholders, no real ids)."""

KNOWN_RULES: Final[frozenset[str]] = frozenset(
    {
        "bot-api-ip",
        "bot-read",
        "bot-events",
        "bot-send",
        "bot-thread",
        "bot-edit",
        "bot-test",
        "bot-profile",
        "bot-icon",
        "bot-media",
        "bot-live",
    }
)
"""The 11 documented upstream rate-limit rules."""

KNOWN_EVENT_TYPES: Final[frozenset[str]] = frozenset(EVENT_TYPES)
"""Event types known to this SDK version (``constants.EVENT_TYPES``)."""

KNOWN_LIVE_STATES: Final[frozenset[str]] = frozenset(
    {
        "DISCONNECTED",
        "JOINING",
        "CONNECTING",
        "WAITING_READY",
        "READY",
        "PLAYING",
        "LEAVING",
        "KICKED",
        "ENDED",
        "FAILED",
    }
)
"""Live-room state-machine states (upper case, see the live package)."""

KNOWN_OUTCOMES: Final[frozenset[str]] = frozenset(
    {"ok", "error", "timeout", "cancelled", "dropped", "duplicate"}
)
"""Outcome buckets for event handling."""

KNOWN_RETRY_REASONS: Final[frozenset[str]] = frozenset(
    {
        "network_error",
        "network_error_unsent",
        "timeout",
        "rate_limited",
        "server_error",
        "service_unavailable",
        "image_busy",
        "non_retryable",
        "tls_error",
        "protocol_error",
        "unsafe_ambiguous",
        "unsafe_not_retried",
        "keyed_not_retried",
        "retries_disabled_for_reads",
        "max_attempts",
        "max_elapsed",
        "retry_after_exceeds_cap",
        "idempotency_key_lifetime",
        "client_closed",
    }
)
"""Retry / terminal reasons emitted by ``retry.RetryReason`` (anything else is reported as
``other``)."""

KNOWN_ERROR_TYPES: Final[frozenset[str]] = frozenset(
    cls.__name__
    for cls in vars(_exceptions).values()
    if isinstance(cls, type) and issubclass(cls, _exceptions.AnarchyError)
)
"""Names of every SDK exception class (derived from ``AnarchyBots.exceptions``, so it is closed and
bounded); any other class name is reported as ``other``."""

_METHODS: Final[frozenset[str]] = frozenset({"GET", "POST", "PUT", "PATCH", "DELETE"})
_BOT_KINDS: Final[frozenset[str]] = frozenset({"developer", "community"})
_STATUS_CLASSES: Final[tuple[str, ...]] = (OTHER, "1xx", "2xx", "3xx", "4xx", "5xx")


def endpoint_label(endpoint: str | None) -> str:
    """Return ``endpoint`` if it is a known upstream route template, else ``"other"``.

    A *rendered* path such as ``"POST /threads/48213/messages"`` is deliberately **not** accepted:
    it would create one series per chat.
    """
    if endpoint is not None and endpoint in KNOWN_ENDPOINTS:
        return endpoint
    return OTHER


def method_label(method: str | None) -> str:
    """Return the upper-cased HTTP method if it is one of the five used upstream, else
    ``"other"``."""
    if method is None:
        return OTHER
    upper = method.upper()
    return upper if upper in _METHODS else OTHER


def status_class(status: int | None) -> str:
    """Map an HTTP status to ``"1xx"``..``"5xx"``; ``None`` (no response) maps to ``"none"``."""
    if status is None:
        return NONE
    idx = status // 100
    return _STATUS_CLASSES[idx] if 1 <= idx <= 5 else OTHER


def cause_label(cause: str | None) -> str:
    """Return a known ``anarchy:error`` cause, ``"none"`` when absent, else ``"other"``."""
    if cause is None:
        return NONE
    return cause if cause in KNOWN_ERROR_CAUSES else OTHER


def rule_label(rule: str | None) -> str:
    """Return a known upstream rate-limit rule name, ``"none"`` when absent, else ``"other"``."""
    if rule is None:
        return NONE
    return rule if rule in KNOWN_RULES else OTHER


def event_type_label(event_type: str | None) -> str:
    """Return a known event type, else ``"other"`` (unknown future types share one series)."""
    if event_type is None:
        return OTHER
    return event_type if event_type in KNOWN_EVENT_TYPES else OTHER


def outcome_label(outcome: str | None) -> str:
    """Return a known handling outcome, else ``"other"``."""
    if outcome is None:
        return OTHER
    return outcome if outcome in KNOWN_OUTCOMES else OTHER


def retry_reason_label(reason: str | None) -> str:
    """Return a known retry-reason bucket, else ``"other"``."""
    if reason is None:
        return OTHER
    return reason if reason in KNOWN_RETRY_REASONS else OTHER


def error_type_label(error_type: str | None) -> str:
    """Return a known SDK exception class name, else ``"other"`` (never an arbitrary
    class/message)."""
    if error_type is None:
        return OTHER
    return error_type if error_type in KNOWN_ERROR_TYPES else OTHER


def live_state_label(state: str | None) -> str:
    """Return a known live-room state (case-insensitive, normalised to upper case), else
    ``"other"``."""
    if state is None:
        return OTHER
    upper = state.upper()
    return upper if upper in KNOWN_LIVE_STATES else OTHER


def bot_kind_label(kind: str | None) -> str:
    """Return ``"developer"``/``"community"``, else ``"other"`` (``"none"`` when unknown/absent)."""
    if kind is None:
        return NONE
    lowered = kind.lower()
    return lowered if lowered in _BOT_KINDS else OTHER


class BotLabeler:
    """Maps verified bot ids to a *bounded* set of opaque label values.

    The ``bot`` metric label is opt-in. When enabled the raw bot id is never emitted: it is replaced
    by the first ``hash_length`` hex characters of ``sha256(salt + bot_id)``. At most ``max_bots``
    distinct values are ever handed out; every further bot shares the single value ``"other"`` so a
    runaway multi-tenant deployment cannot blow up the series count.

    The instance is thread-safe and holds only its own state (no module-level registry).
    """

    __slots__ = ("_hash_length", "_labels", "_lock", "_max_bots", "_salt")

    def __init__(self, *, max_bots: int = 100, hash_length: int = 8, salt: bytes = b"") -> None:
        if max_bots < 1:
            raise ValueError("max_bots must be >= 1")
        if not 4 <= hash_length <= 32:
            raise ValueError("hash_length must be between 4 and 32")
        self._max_bots = max_bots
        self._hash_length = hash_length
        self._salt = salt
        self._labels: dict[str, str] = {}
        self._lock = threading.Lock()

    @property
    def max_bots(self) -> int:
        """Maximum number of distinct bot labels this instance will emit."""
        return self._max_bots

    def label(self, bot_id: str | None) -> str:
        """Return the bounded label for ``bot_id`` (``"none"`` for ``None``, ``"other"`` past the
        cap)."""
        if not bot_id:
            return NO_BOT
        cached = self._labels.get(bot_id)
        if cached is not None:
            return cached
        with self._lock:
            cached = self._labels.get(bot_id)
            if cached is not None:
                return cached
            if len(self._labels) >= self._max_bots:
                return OTHER
            digest = hashlib.sha256(self._salt + bot_id.encode("utf-8")).hexdigest()
            value = digest[: self._hash_length]
            self._labels[bot_id] = value
            return value

    def __len__(self) -> int:
        return len(self._labels)

    def __repr__(self) -> str:
        return f"BotLabeler(max_bots={self._max_bots}, assigned={len(self._labels)})"
