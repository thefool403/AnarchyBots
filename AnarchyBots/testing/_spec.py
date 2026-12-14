"""Upstream numbers used by the fake server.

These tables are an **independent hand copy** of the Anarchy Bot API v1 reference
(<https://api.anarchyapps.org/developers/bots>, retrieved 2026-12-01, changelog 2026-11-29).  They
are
deliberately *not* imported from :mod:`AnarchyBots.constants` / :mod:`AnarchyBots.exceptions`: the
fake
server exists to cross-check the SDK, so it must not share the SDK's source of truth (a typo copied
into
both would never be noticed).
"""

from __future__ import annotations

import re
from typing import Final, NamedTuple

API_PREFIX: Final = "/bot-api/v1"
DEFAULT_ORIGIN: Final = "https://api.anarchyapps.org"


class ErrorSpec(NamedTuple):
    """One row of the upstream "Errors" table."""

    http_status: int
    code: int
    message: str


#: ``anarchy:error`` -> (HTTP status, ``anarchy:statuscode``, ``anarchy:message``)
ERROR_TABLE: Final[dict[str, ErrorSpec]] = {
    "invalid_token": ErrorSpec(401, 401, "Invalid bot token"),
    "rate_limited": ErrorSpec(429, 2105, "Too many requests"),
    "invalid_request": ErrorSpec(400, 400, "Invalid request"),
    "not_found": ErrorSpec(404, 404, "Not found"),
    "internal": ErrorSpec(500, 500, "Internal error"),
    "unavailable": ErrorSpec(503, 503, "The service is restarting, try again in a few seconds"),
    "payload_too_large": ErrorSpec(413, 413, "The image must be up to 512 KB"),
    "invalid_name": ErrorSpec(400, 3202, "Invalid bot name"),
    "chat_not_found": ErrorSpec(404, 3206, "Chat not found"),
    "not_in_chat": ErrorSpec(403, 3210, "The bot is not in this chat"),
    "invalid_buttons": ErrorSpec(400, 3211, "Invalid buttons"),
    "invalid_content": ErrorSpec(400, 3212, "Messages must have 1-2000 characters"),
    "message_too_long": ErrorSpec(400, 4402, "Message too long"),
    "not_community_bot": ErrorSpec(403, 3215, "Only community bots can join live rooms"),
    "room_not_found": ErrorSpec(404, 3216, "Room not found"),
    "room_kicked": ErrorSpec(403, 3216, "The host removed the bot from this room"),
    "too_many_rooms": ErrorSpec(403, 3216, "Up to 3 rooms at a time"),
    "live_unavailable": ErrorSpec(503, 3217, "Live audio is not available"),
    "invalid_status": ErrorSpec(400, 3219, "Invalid status"),
    "invalid_prefix": ErrorSpec(
        400, 3220, "The command prefix must be 1-3 symbols (no letters, digits, spaces or /)"
    ),
    "invalid_icon": ErrorSpec(
        400, 3221, "The icon must be a PNG, JPEG, WebP or GIF image up to 512 KB"
    ),
    "image_busy": ErrorSpec(503, 3222, "Image processing is busy"),
    "edit_window_closed": ErrorSpec(403, 2610, "Messages can only be edited within 15 minutes"),
    "not_editable": ErrorSpec(403, 2611, "Only text messages can be edited"),
    "invalid_cursor": ErrorSpec(
        400, 3250, "`after` is ahead of the newest event; call again without `after`"
    ),
    "message_not_found": ErrorSpec(404, 3251, "Message not found"),
    "webhook_mode": ErrorSpec(
        409, 3252, "This bot receives events by webhook; remove the webhook to poll"
    ),
    "invalid_idempotency_key": ErrorSpec(
        400, 3253, "Idempotency-Key must be 1-64 characters of A-Z a-z 0-9 _ -"
    ),
    "invalid_bio": ErrorSpec(400, 3254, "The bio is not valid text"),
    "invalid_style": ErrorSpec(400, 3255, "Invalid color or cover animation"),
    "invalid_gallery": ErrorSpec(
        400, 3256, "Invalid gallery (up to 50 images, only ones already in it)"
    ),
    "invalid_image": ErrorSpec(
        400, 3257, "The image must be a PNG, JPEG, WebP or GIF up to 512 KB"
    ),
    "invalid_embed": ErrorSpec(400, 3259, "Invalid embed"),
}

# ----------------------------------------------------------------------------- limits (upstream
# "Limits")
MESSAGE_MAX: Final = 2000
BUTTONS_MAX: Final = 5
BUTTON_LABEL_MAX: Final = 40
BUTTON_ID_MAX: Final = 32
BOT_NAME_MAX: Final = 32
PREFIX_MAX: Final = 3
STATUS_MAX: Final = 40
IMAGE_MAX_BYTES: Final = 512 * 1024
BIO_MAX: Final = 10_000
GALLERY_MAX: Final = 50
CAPTION_MAX: Final = 200
EMBED_TITLE_MAX: Final = 256
EMBED_DESCRIPTION_MAX: Final = 2000
EMBED_FIELDS_MAX: Final = 10
EMBED_FIELD_NAME_MAX: Final = 100
EMBED_FIELD_VALUE_MAX: Final = 500
EMBED_AUTHOR_MAX: Final = 100
EMBED_FOOTER_MAX: Final = 200
EMBED_URL_MAX: Final = 512
REQUEST_MAX_BYTES: Final = 1024 * 1024
WEBHOOK_TIMEOUT_S: Final = 5.0
WEBHOOK_ATTEMPTS: Final = 3
WEBHOOK_IN_FLIGHT: Final = 4
WEBHOOK_PAUSE_AFTER: Final = 10
WEBHOOK_PAUSE_S: Final = 60.0
QUEUE_RETENTION_S: Final = 24 * 3600.0
QUEUE_MAX_EVENTS: Final = 1000
LONG_POLL_MAX_S: Final = 25
EVENTS_PAGE_MAX: Final = 100
EVENTS_PAGE_DEFAULT: Final = 50
IDEMPOTENCY_TTL_S: Final = 600.0
IDEMPOTENCY_KEY_MAX: Final = 64
THREAD_LIST_MAX: Final = 200
EDIT_WINDOW_S: Final = 900.0
FAILURES_MAX: Final = 50
FAILURES_DEFAULT: Final = 20
ROOMS_MAX: Final = 3
KICK_COOLDOWN_S: Final = 1800
LIVEKIT_GRANT_TTL_S: Final = 60
ROOM_EVENT_BURST: Final = 20
ROOM_EVENT_PER_S: Final = 1.0
BOTS_PER_CHAT: Final = 5
BOTS_PER_ACCOUNT: Final = 3

ALLOWED_PREFIX_SYMBOLS: Final = "!$%&*+-=~>;"
ROLE_AGENT: Final = 100
ROLE_LEADER: Final = 101
ROLE_CURATOR: Final = 102

BUTTON_ID_RE: Final = re.compile(r"^[A-Za-z0-9_-]{1,32}\Z")
IDEMPOTENCY_KEY_RE: Final = re.compile(r"^[A-Za-z0-9_-]{1,64}\Z")
COLOR_RGB_RE: Final = re.compile(r"^#[0-9A-Fa-f]{6}\Z")
COLOR_RGBA_RE: Final = re.compile(r"^#[0-9A-Fa-f]{6}([0-9A-Fa-f]{2})?\Z")
NUMERIC_ID_RE: Final = re.compile(r"^[0-9]{1,32}\Z")

EVENT_TYPES: Final = (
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


class RuleSpec(NamedTuple):
    """One rate rule: token bucket (``burst`` + one token per ``refill_interval`` s) and a window
    cap."""

    name: str
    burst: int
    refill_interval: float
    cap: int
    window: float


RATE_RULES: Final[dict[str, RuleSpec]] = {
    r.name: r
    for r in (
        RuleSpec("bot-api-ip", 60, 0.1, 20_000, 3600.0),
        RuleSpec("bot-read", 10, 1.0, 1200, 3600.0),
        RuleSpec("bot-events", 10, 0.5, 7200, 3600.0),
        RuleSpec("bot-send", 5, 1.0, 300, 3600.0),
        RuleSpec("bot-thread", 3, 2.0, 60, 600.0),
        RuleSpec("bot-edit", 5, 2.0, 300, 3600.0),
        RuleSpec("bot-test", 2, 30.0, 20, 3600.0),
        RuleSpec("bot-profile", 5, 6.0, 300, 3600.0),
        RuleSpec("bot-icon", 3, 60.0, 10, 3600.0),
        RuleSpec("bot-media", 5, 6.0, 100, 3600.0),
        RuleSpec("bot-live", 10, 3.0, 300, 3600.0),
    )
}

#: endpoint template -> per-bot rules (``bot-api-ip`` is charged first for *every* request).
ROUTE_RULES: Final[dict[str, tuple[str, ...]]] = {
    "GET /me": ("bot-read",),
    "GET /threads/:threadId": ("bot-read",),
    "GET /threads/:threadId/messages/:messageId": ("bot-read",),
    "GET /events": ("bot-events",),
    "GET /webhook/failures": ("bot-events",),
    "POST /threads/:threadId/messages": ("bot-send", "bot-thread"),
    "PATCH /threads/:threadId/messages/:messageId": ("bot-edit", "bot-thread"),
    "DELETE /threads/:threadId/messages/:messageId": ("bot-edit", "bot-thread"),
    "POST /events/test": ("bot-test",),
    "PATCH /me": ("bot-profile",),
    "PUT /me/icon": ("bot-icon",),
    "PUT /me/cover": ("bot-icon",),
    "POST /me/gallery": ("bot-icon",),
    "POST /media": ("bot-media",),
    "GET /live-rooms": ("bot-live",),
    "POST /live-rooms/:threadId/join": ("bot-live",),
    "POST /live-rooms/:threadId/leave": ("bot-live",),
}

#: rules whose bucket is scoped to (bot, chat) rather than to the bot alone.
THREAD_SCOPED_RULES: Final = frozenset({"bot-thread"})
