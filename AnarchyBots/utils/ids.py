"""Identifier validation and URL-path safety.

Chat/message ids are *strings of digits* and must stay strings (they can exceed JS-safe integers);
bot, account and event ids are UUIDs. Every value interpolated into a URL path goes through
:func:`path_segment`.
"""

from __future__ import annotations

import re
import secrets
import uuid
from typing import Any, Final
from urllib.parse import quote

from AnarchyBots.constants import IDEMPOTENCY_KEY_RE
from AnarchyBots.exceptions import ValidationError
from AnarchyBots.utils._untyped import opaque
from AnarchyBots.utils.redact import preview

__all__ = [
    "new_idempotency_key",
    "normalize_numeric_id",
    "normalize_uuid",
    "path_segment",
    "validate_idempotency_key",
]

_NUMERIC_ID_RE: Final = re.compile(r"[0-9]{1,32}")
_UUID_RE: Final = re.compile(
    r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}"
)
_MAX_SEGMENT: Final = 256


def normalize_numeric_id(value: str | int, *, name: str) -> str:
    """Return ``value`` as a digit-only string (1-32 digits). Never converts through ``int`` for
    ``str`` input.

    Accepts ``str`` of ASCII digits and non-negative ``int`` (``bool`` is rejected). Rejects floats,
    empty or whitespace-padded strings, signs, ``/``, ``..`` and anything else with
    :class:`ValidationError`."""
    raw = opaque(value)
    if isinstance(raw, bool) or not isinstance(raw, (str, int)):
        raise ValidationError(f"expected a numeric string id, got {type(raw).__name__}", field=name)
    text = str(raw) if isinstance(raw, int) else raw
    if not _NUMERIC_ID_RE.fullmatch(text):
        raise ValidationError(
            f"must be 1-32 ASCII digits, got {preview(raw, 40)}", field=name, limit=32
        )
    return text


def normalize_uuid(value: str | uuid.UUID, *, name: str) -> str:
    """Return a canonical lower-case hyphenated UUID string; reject braces/URN/other spellings."""
    raw = opaque(value)
    if isinstance(raw, uuid.UUID):
        return str(raw)
    if not isinstance(raw, str) or not _UUID_RE.fullmatch(raw):
        raise ValidationError(
            f"must be a UUID (8-4-4-4-12 hex), got {preview(raw, 48)}", field=name
        )
    return raw.lower()


def new_idempotency_key() -> str:
    """A fresh key: 32 hex characters (``[0-9a-f]``), valid for ``Idempotency-Key`` (1-64 of
    ``A-Za-z0-9_-``).
    """
    return secrets.token_hex(16)


def validate_idempotency_key(key: Any) -> str:
    """Return ``key`` if it satisfies the documented format, else raise :class:`ValidationError`."""
    if not isinstance(key, str) or not IDEMPOTENCY_KEY_RE.fullmatch(key):
        raise ValidationError(
            "Idempotency-Key must be 1-64 characters of A-Z a-z 0-9 _ -",
            field="idempotency_key",
            limit=64,
        )
    return key


def path_segment(value: str) -> str:
    """Percent-encode one URL path component.

    Rejects non-``str``, empty, over-long, control-character or dot-segment (``.``/``..``) values so
    a caller-supplied id can never traverse to another route. ``/``, ``?``, ``#``, ``%`` and ``\\``
    are always encoded."""
    raw = opaque(value)
    if not isinstance(raw, str) or not raw:
        raise ValidationError("path component must be a non-empty string", field="path")
    if len(raw) > _MAX_SEGMENT:
        raise ValidationError("path component is too long", field="path", limit=_MAX_SEGMENT)
    if value in {".", ".."}:
        raise ValidationError("dot segments are not allowed in a path component", field="path")
    if any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in value):
        raise ValidationError(
            "control characters are not allowed in a path component", field="path"
        )
    return quote(value, safe="")
