"""Constants must mirror the upstream Limits / Errors tables exactly."""

from __future__ import annotations

import pytest

from AnarchyBots import constants as c
from AnarchyBots.constants import ERROR_TABLE, EVENT_TYPES, Limits, limits_as_dict

# Upstream "Limits" table (retrieved 2026-12-01), value in the unit noted next to it.
UPSTREAM_LIMITS = {
    "MESSAGE_MAX_CHARS": 2000,
    "BUTTONS_MAX": 5,
    "BUTTON_LABEL_MAX": 40,
    "BUTTON_ID_MAX": 32,
    "BOT_NAME_MAX": 32,
    "PREFIX_MAX": 3,
    "STATUS_MAX": 40,
    "IMAGE_MAX_BYTES": 512 * 1024,  # KB of the picture
    "ICON_MAX_BYTES": 512 * 1024,
    "COVER_MAX_BYTES": 512 * 1024,  # KB of the cover / gallery image / chat image
    "GALLERY_IMAGE_MAX_BYTES": 512 * 1024,
    "CHAT_IMAGE_MAX_BYTES": 512 * 1024,
    "BIO_MAX": 10000,
    "GALLERY_MAX": 50,
    "CAPTION_MAX": 200,
    "EMBED_TITLE_MAX": 256,
    "EMBED_DESCRIPTION_MAX": 2000,
    "EMBED_FIELDS_MAX": 10,
    "EMBED_FIELD_NAME_MAX": 100,
    "EMBED_FIELD_VALUE_MAX": 500,
    "EMBED_AUTHOR_MAX": 100,
    "EMBED_FOOTER_MAX": 200,
    "EMBED_URL_MAX": 512,
    "BOTS_PER_ACCOUNT": 3,
    "BOTS_PER_CHAT": 5,
    "REQUEST_MAX_BYTES": 1024 * 1024,  # MB per request
    "WEBHOOK_TIMEOUT_S": 5,
    "WEBHOOK_MAX_ATTEMPTS": 3,
    "WEBHOOK_IN_FLIGHT": 4,
    "SIGNATURE_TOLERANCE_S": 5 * 60,  # minutes
    "WEBHOOK_PAUSE_AFTER_FAILURES": 10,
    "WEBHOOK_PAUSE_S": 60,
    "QUEUE_RETENTION_H": 24,
    "QUEUE_MAX_EVENTS": 1000,
    "QUEUE_IDLE_STOP_H": 24,
    "LONG_POLL_MAX_S": 25,
    "EVENTS_PAGE_MAX": 100,
    "EVENTS_PAGE_DEFAULT": 50,
    "IDEMPOTENCY_KEY_TTL_S": 10 * 60,  # minutes
    "IDEMPOTENCY_KEY_MAX": 64,
    "THREAD_LIST_MAX": 200,
    "EDIT_WINDOW_S": 15 * 60,  # minutes
    "FAILURES_PAGE_MAX": 50,
    "FAILURES_PAGE_DEFAULT": 20,
    "ROOMS_MAX": 3,
    "KICK_COOLDOWN_S": 30 * 60,  # minutes
    "LIVE_GRANT_TTL_S": 60,
    "ROOM_EVENT_BURST": 20,
    "ROOM_EVENT_RATE_PER_S": 1,
    "V1_SUNSET_DAYS": 90,
}


@pytest.mark.parametrize(("name", "value"), sorted(UPSTREAM_LIMITS.items()))
def test_each_limit_matches_upstream(name: str, value: int) -> None:
    assert getattr(Limits, name) == value


def test_limits_has_no_undocumented_numbers() -> None:
    assert dict(limits_as_dict()) == UPSTREAM_LIMITS


def test_limits_view_is_read_only() -> None:
    view = limits_as_dict()
    with pytest.raises(TypeError):
        view["MESSAGE_MAX_CHARS"] = 1  # type: ignore[index]


def test_limits_namespace_is_frozen() -> None:
    with pytest.raises(AttributeError):
        Limits.MESSAGE_MAX_CHARS = 1  # type: ignore[misc]
    with pytest.raises(AttributeError):
        Limits.NEW = 1  # type: ignore[attr-defined]
    with pytest.raises(AttributeError):
        del Limits.MESSAGE_MAX_CHARS
    assert Limits.MESSAGE_MAX_CHARS == 2000


def test_error_table_matches_upstream_errors_table() -> None:
    expected = {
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
    assert dict(ERROR_TABLE) == expected
    with pytest.raises(TypeError):
        ERROR_TABLE["x"] = (1, 1)  # type: ignore[index]


def test_event_types_are_the_thirteen_documented() -> None:
    assert len(EVENT_TYPES) == 13
    assert len(set(EVENT_TYPES)) == 13
    assert set(EVENT_TYPES) == {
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
    }
    assert set(c.ROOM_EVENT_TYPES) == {t for t in EVENT_TYPES if t.startswith("room.")}


def test_roles_and_prefix_symbols() -> None:
    assert (c.ROLE_AGENT, c.ROLE_LEADER, c.ROLE_CURATOR) == (100, 101, 102)
    assert {100, 101, 102} == c.STAFF_ROLES
    assert c.ALLOWED_PREFIX_SYMBOLS == "!$%&*+-=~>;"
    assert len(c.ALLOWED_PREFIX_SYMBOLS) == 11
    assert "/" not in c.ALLOWED_PREFIX_SYMBOLS


def test_endpoint_and_header_constants() -> None:
    assert c.DEFAULT_BASE_URL == "https://api.anarchyapps.org"
    assert c.API_PREFIX == "/bot-api/v1"
    assert c.API_VERSION == "v1"
    assert c.HEADER_WEBHOOK_SIGNATURE == "X-Anarchy-Bot-Signature"
    assert c.HEADER_WEBHOOK_TIMESTAMP == "X-Anarchy-Bot-Timestamp"
    assert c.HEADER_IDEMPOTENCY_KEY == "Idempotency-Key"
    assert c.HEADER_IDEMPOTENT_REPLAYED == "Idempotent-Replayed"
    assert c.HEADER_RATE_LIMIT_RULE == "X-RateLimit-Rule"
    assert c.ENVELOPE_ERROR == "anarchy:error"
    assert c.ENVELOPE_STATUSCODE == "anarchy:statuscode"
    assert c.WEBHOOK_SIGNATURE_PREFIX == "v1="


@pytest.mark.parametrize("value", ["a", "A", "0", "_", "-", "a" * 32, "pause_1-x"])
def test_button_id_regex_accepts(value: str) -> None:
    assert c.BUTTON_ID_RE.fullmatch(value)


@pytest.mark.parametrize("value", ["", "a" * 33, "a b", "a.b", "é", "a\n", "a/b", " a"])
def test_button_id_regex_rejects(value: str) -> None:
    assert not c.BUTTON_ID_RE.fullmatch(value)


@pytest.mark.parametrize("value", ["k", "A" * 64, "a-b_c", "0123"])
def test_idempotency_key_regex_accepts(value: str) -> None:
    assert c.IDEMPOTENCY_KEY_RE.fullmatch(value)


@pytest.mark.parametrize("value", ["", "a" * 65, "a b", "a\n", "k:1", "é"])
def test_idempotency_key_regex_rejects(value: str) -> None:
    assert not c.IDEMPOTENCY_KEY_RE.fullmatch(value)


def test_color_regexes() -> None:
    assert c.COLOR_RRGGBB_RE.fullmatch("#5865f2")
    assert c.COLOR_RRGGBB_RE.fullmatch("#5865F2")
    assert not c.COLOR_RRGGBB_RE.fullmatch("#5865f2ff")
    assert not c.COLOR_RRGGBB_RE.fullmatch("5865f2")
    assert c.COLOR_RRGGBBAA_RE.fullmatch("#5865f2ff")
    assert not c.COLOR_RRGGBBAA_RE.fullmatch("#5865f2")
    assert not c.COLOR_RRGGBB_RE.fullmatch("#5865f2\n")
