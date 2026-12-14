"""Immutable constants for the Anarchy Bot API v1.

Every number here comes from the upstream reference (https://api.anarchyapps.org/developers/bots,
retrieved 2026-12-01, changelog up to 2026-11-29). Nothing in this module is mutable state; the
:class:`Limits` namespace refuses assignment so that no caller can silently change a protocol limit.

Rate-limit *rules* (burst / refill / window caps) live in :mod:`AnarchyBots.rate_limits.rules`;
this module only holds protocol-level limits and wire names.
"""

from __future__ import annotations

import re
from types import MappingProxyType
from typing import TYPE_CHECKING, Any, Final

if TYPE_CHECKING:
    from collections.abc import Mapping

__all__ = [
    "ALLOWED_IMAGE_MIME_TYPES",
    "ALLOWED_PREFIX_SYMBOLS",
    "API_PREFIX",
    "API_VERSION",
    "BOT_KINDS",
    "BUTTON_ID_RE",
    "COLOR_RRGGBBAA_RE",
    "COLOR_RRGGBB_RE",
    "COVER_ANIMATION_FLAGS",
    "DEFAULT_BASE_URL",
    "DELIVERY_REASONS",
    "DELIVERY_VIA",
    "ENVELOPE_DURATION",
    "ENVELOPE_ERROR",
    "ENVELOPE_FIELD",
    "ENVELOPE_MESSAGE",
    "ENVELOPE_STATUSCODE",
    "ENVELOPE_TIMESTAMP",
    "ERROR_TABLE",
    "EVENTS_MODES",
    "EVENT_TYPES",
    "HEADER_AUTHORIZATION",
    "HEADER_IDEMPOTENCY_KEY",
    "HEADER_IDEMPOTENT_REPLAYED",
    "HEADER_RATE_LIMIT_RULE",
    "HEADER_RETRY_AFTER",
    "HEADER_WEBHOOK_ATTEMPT",
    "HEADER_WEBHOOK_EVENT_ID",
    "HEADER_WEBHOOK_SIGNATURE",
    "HEADER_WEBHOOK_TIMESTAMP",
    "IDEMPOTENCY_KEY_RE",
    "MEDIA_TYPE_PHOTO",
    "ROLE_AGENT",
    "ROLE_CURATOR",
    "ROLE_LEADER",
    "ROOM_EVENT_TYPES",
    "STAFF_ROLES",
    "WEBHOOK_SIGNATURE_PREFIX",
    "Limits",
    "limits_as_dict",
]

# --------------------------------------------------------------------------- endpoints
DEFAULT_BASE_URL: Final = "https://api.anarchyapps.org"
"""Origin of the official API. The SDK appends :data:`API_PREFIX`."""

API_PREFIX: Final = "/bot-api/v1"
API_VERSION: Final = "v1"

# --------------------------------------------------------------------------- headers
HEADER_AUTHORIZATION: Final = "Authorization"
HEADER_IDEMPOTENCY_KEY: Final = "Idempotency-Key"
HEADER_IDEMPOTENT_REPLAYED: Final = "Idempotent-Replayed"
HEADER_RETRY_AFTER: Final = "Retry-After"
HEADER_RATE_LIMIT_RULE: Final = "X-RateLimit-Rule"
HEADER_WEBHOOK_TIMESTAMP: Final = "X-Anarchy-Bot-Timestamp"
HEADER_WEBHOOK_SIGNATURE: Final = "X-Anarchy-Bot-Signature"
HEADER_WEBHOOK_EVENT_ID: Final = "X-Anarchy-Bot-Event-Id"
HEADER_WEBHOOK_ATTEMPT: Final = "X-Anarchy-Bot-Attempt"

WEBHOOK_SIGNATURE_PREFIX: Final = "v1="
"""Signature header value is ``v1=<hex hmac-sha256 of "<timestamp>.<raw body>">``."""

# --------------------------------------------------------------------------- envelope keys
ENVELOPE_STATUSCODE: Final = "anarchy:statuscode"
ENVELOPE_TIMESTAMP: Final = "anarchy:timestamp"
ENVELOPE_DURATION: Final = "anarchy:duration"
ENVELOPE_MESSAGE: Final = "anarchy:message"
ENVELOPE_ERROR: Final = "anarchy:error"
ENVELOPE_FIELD: Final = "anarchy:field"

# --------------------------------------------------------------------------- events
EVENT_TYPES: Final[tuple[str, ...]] = (
    "message",
    "message.edited",
    "message.deleted",
    "interaction",
    "room.join",
    "room.leave",
    "room.speaker",
    "room.ready",
    "room.kicked",
    "room.end",
    "thread.added",
    "thread.removed",
    "ping",
)
"""The 13 event types documented upstream. New types may appear: treat them as unknown, never fail.
"""

ROOM_EVENT_TYPES: Final[tuple[str, ...]] = tuple(t for t in EVENT_TYPES if t.startswith("room."))

# --------------------------------------------------------------------------- roles
ROLE_AGENT: Final = 100
ROLE_LEADER: Final = 101
ROLE_CURATOR: Final = 102
STAFF_ROLES: Final[frozenset[int]] = frozenset({ROLE_AGENT, ROLE_LEADER, ROLE_CURATOR})
"""Community roles in ``author.role`` (null if not a member). Never trust a role from chat
text/button ids.
"""

# --------------------------------------------------------------------------- misc protocol enums
BOT_KINDS: Final[tuple[str, ...]] = ("developer", "community")
EVENTS_MODES: Final[tuple[str, ...]] = ("webhook", "polling")
DELIVERY_VIA: Final[tuple[str, ...]] = ("webhook", "queue")
DELIVERY_REASONS: Final[tuple[str, ...]] = (
    "http_error",
    "timeout",
    "network",
    "busy",
    "url_rejected",
)
COVER_ANIMATION_FLAGS: Final[tuple[str, ...]] = ("none", "slow", "blur")
MEDIA_TYPE_PHOTO: Final = 100
"""``mediaType`` of a photo message sent by a bot (arrives like a person's photo)."""

ALLOWED_PREFIX_SYMBOLS: Final = "!$%&*+-=~>;"
"""Symbols permitted in the command prefix (1 to 3 of them). Letters, digits, spaces and ``/`` are
not.
"""

ALLOWED_IMAGE_MIME_TYPES: Final[tuple[str, ...]] = (
    "image/png",
    "image/jpeg",
    "image/webp",
    "image/gif",
)

# --------------------------------------------------------------------------- regexes
BUTTON_ID_RE: Final = re.compile(r"[A-Za-z0-9_-]{1,32}")
"""Button id: letters, digits, ``_`` or ``-``, up to 32. Use ``fullmatch``."""

IDEMPOTENCY_KEY_RE: Final = re.compile(r"[A-Za-z0-9_-]{1,64}")
"""``Idempotency-Key``: 1 to 64 of ``A-Z a-z 0-9 _ -``. Use ``fullmatch``."""

COLOR_RRGGBB_RE: Final = re.compile(r"#[0-9A-Fa-f]{6}")
COLOR_RRGGBBAA_RE: Final = re.compile(r"#[0-9A-Fa-f]{8}")


# --------------------------------------------------------------------------- limits
class _FrozenMeta(type):
    """Metaclass that forbids rebinding or deleting class attributes."""

    def __setattr__(cls, name: str, value: Any) -> None:
        raise AttributeError(f"{cls.__name__}.{name} is read-only")

    def __delattr__(cls, name: str) -> None:
        raise AttributeError(f"{cls.__name__}.{name} is read-only")


class Limits(metaclass=_FrozenMeta):
    """Every number of the upstream "Limits" table (read-only)."""

    # Text & chat
    MESSAGE_MAX_CHARS: Final = 2000
    BUTTONS_MAX: Final = 5
    BUTTON_LABEL_MAX: Final = 40
    BUTTON_ID_MAX: Final = 32
    BOT_NAME_MAX: Final = 32
    PREFIX_MAX: Final = 3
    STATUS_MAX: Final = 40

    # Images (KB upstream; bytes here)
    IMAGE_MAX_BYTES: Final = 512 * 1024
    ICON_MAX_BYTES: Final = 512 * 1024
    COVER_MAX_BYTES: Final = 512 * 1024
    GALLERY_IMAGE_MAX_BYTES: Final = 512 * 1024
    CHAT_IMAGE_MAX_BYTES: Final = 512 * 1024

    # Profile
    BIO_MAX: Final = 10000
    GALLERY_MAX: Final = 50
    CAPTION_MAX: Final = 200

    # Embeds
    EMBED_TITLE_MAX: Final = 256
    EMBED_DESCRIPTION_MAX: Final = 2000
    EMBED_FIELDS_MAX: Final = 10
    EMBED_FIELD_NAME_MAX: Final = 100
    EMBED_FIELD_VALUE_MAX: Final = 500
    EMBED_AUTHOR_MAX: Final = 100
    EMBED_FOOTER_MAX: Final = 200
    EMBED_URL_MAX: Final = 512

    # Accounts & chats
    BOTS_PER_ACCOUNT: Final = 3
    BOTS_PER_CHAT: Final = 5

    # Requests
    REQUEST_MAX_BYTES: Final = 1_048_576
    THREAD_LIST_MAX: Final = 200
    EDIT_WINDOW_S: Final = 15 * 60

    # Webhooks
    WEBHOOK_TIMEOUT_S: Final = 5
    WEBHOOK_MAX_ATTEMPTS: Final = 3
    WEBHOOK_IN_FLIGHT: Final = 4
    SIGNATURE_TOLERANCE_S: Final = 5 * 60
    WEBHOOK_PAUSE_AFTER_FAILURES: Final = 10
    WEBHOOK_PAUSE_S: Final = 60
    FAILURES_PAGE_MAX: Final = 50
    FAILURES_PAGE_DEFAULT: Final = 20

    # Polling queue
    QUEUE_RETENTION_H: Final = 24
    QUEUE_MAX_EVENTS: Final = 1000
    QUEUE_IDLE_STOP_H: Final = 24
    LONG_POLL_MAX_S: Final = 25
    EVENTS_PAGE_MAX: Final = 100
    EVENTS_PAGE_DEFAULT: Final = 50

    # Idempotency
    IDEMPOTENCY_KEY_TTL_S: Final = 10 * 60
    IDEMPOTENCY_KEY_MAX: Final = 64

    # Live rooms (community bots)
    ROOMS_MAX: Final = 3
    KICK_COOLDOWN_S: Final = 30 * 60
    LIVE_GRANT_TTL_S: Final = 60
    ROOM_EVENT_BURST: Final = 20
    ROOM_EVENT_RATE_PER_S: Final = 1

    # Versioning
    V1_SUNSET_DAYS: Final = 90


def limits_as_dict() -> Mapping[str, int]:
    """Return a read-only ``{NAME: value}`` view of :class:`Limits` (useful for manifests/tests)."""
    return MappingProxyType(
        {k: v for k, v in vars(Limits).items() if k.isupper() and isinstance(v, int)}
    )


# --------------------------------------------------------------------------- errors
ERROR_TABLE: Final[Mapping[str, tuple[int, int]]] = MappingProxyType(
    {
        # cause: (HTTP status, anarchy:statuscode) -- upstream "Errors" table, retrieved 2026-12-01
        "invalid_token": (401, 401),
        "rate_limited": (429, 2105),
        "invalid_request": (400, 400),
        "not_found": (404, 404),
        "internal": (500, 500),
        "unavailable": (503, 503),
        "payload_too_large": (413, 413),
        "invalid_name": (400, 3202),
        "chat_not_found": (404, 3206),
        "not_in_chat": (403, 3210),
        "invalid_buttons": (400, 3211),
        "invalid_content": (400, 3212),
        "message_too_long": (400, 4402),
        "not_community_bot": (403, 3215),
        "room_not_found": (404, 3216),
        "room_kicked": (403, 3216),
        "too_many_rooms": (403, 3216),
        "live_unavailable": (503, 3217),
        "invalid_status": (400, 3219),
        "invalid_prefix": (400, 3220),
        "invalid_icon": (400, 3221),
        "image_busy": (503, 3222),
        "edit_window_closed": (403, 2610),
        "not_editable": (403, 2611),
        "invalid_cursor": (400, 3250),
        "message_not_found": (404, 3251),
        "webhook_mode": (409, 3252),
        "invalid_idempotency_key": (400, 3253),
        "invalid_bio": (400, 3254),
        "invalid_style": (400, 3255),
        "invalid_gallery": (400, 3256),
        "invalid_image": (400, 3257),
        "invalid_embed": (400, 3259),
    }
)
"""``anarchy:error`` cause -> ``(HTTP status, anarchy:statuscode)``. The status code repeats across
causes (3216 is room_not_found, room_kicked and too_many_rooms): always branch on the cause."""
