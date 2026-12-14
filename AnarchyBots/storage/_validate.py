"""Input validation shared by every storage backend.

``bot_id`` values become part of keys, so they are restricted to a charset that cannot contain
a key separator, a Redis hash-tag brace or a glob character. That makes cross-bot key collisions
(``"a:b"`` + ``"c"`` vs ``"a"`` + ``"b:c"``) impossible by construction.
"""

from __future__ import annotations

import math
import re
from typing import TYPE_CHECKING, Final

from AnarchyBots.exceptions import ValidationError

if TYPE_CHECKING:
    from collections.abc import Sequence

__all__ = [
    "MAX_LEASE_TTL",
    "MAX_STATE_VALUE_CHARS",
    "validate_bot_id",
    "validate_cursor",
    "validate_event_id",
    "validate_limit",
    "validate_name",
    "validate_namespace",
    "validate_owner",
    "validate_payload",
    "validate_receipts",
    "validate_state_value",
    "validate_ttl",
]

MAX_STATE_VALUE_CHARS: Final = 4096
MAX_LEASE_TTL: Final = 7 * 24 * 3600.0
_BOT_ID_RE: Final = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}")
_NAME_RE: Final = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,127}")
_NAMESPACE_RE: Final = re.compile(r"[A-Za-z0-9_.\-]{1,64}")  # same charset as StorageConfig
_CURSOR_RE: Final = re.compile(r"[\x21-\x7e]{1,128}")
_RECEIPT_RE: Final = re.compile(r"[A-Za-z0-9._-]{1,64}")


def _is_int(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _as_bytes(value: object) -> bytes | None:
    if isinstance(value, str):
        return value.encode("utf-8")
    if isinstance(value, (bytes, bytearray)):
        return bytes(value)
    if isinstance(value, memoryview):
        return value.tobytes()
    return None


def _is_sequence(value: object) -> bool:
    return isinstance(value, (list, tuple))


def _is_number(value: object) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _fail(message: str, field: str) -> ValidationError:
    return ValidationError(message, field=field)


def _check_str(value: object, field: str) -> str:
    if not isinstance(value, str):
        raise _fail(f"{field} must be a string, got {type(value).__name__}", field)
    return value


def validate_bot_id(bot_id: str) -> str:
    """Return ``bot_id`` if it is a safe key component (UUIDs always are)."""
    value = _check_str(bot_id, "bot_id")
    if not _BOT_ID_RE.fullmatch(value):
        raise _fail("bot_id must be 1-128 chars of A-Z a-z 0-9 . _ - (no separators)", "bot_id")
    return value


def validate_namespace(namespace: str) -> str:
    """Validate the configurable key prefix (``StorageConfig.namespace_prefix``)."""
    value = _check_str(namespace, "namespace")
    if not _NAMESPACE_RE.fullmatch(value):
        raise _fail("namespace must be 1-64 chars of A-Z a-z 0-9 . _ -", "namespace")
    return value


def validate_event_id(event_id: str) -> str:
    """Validate an ``eventId`` used as a dedup key (UUIDs, but tolerant of future formats)."""
    value = _check_str(event_id, "event_id")
    if not _NAME_RE.fullmatch(value):
        raise _fail("event_id must be 1-128 chars of A-Z a-z 0-9 . _ : -", "event_id")
    return value


def validate_name(name: str, field: str = "key") -> str:
    """Validate a state key or lease name."""
    value = _check_str(name, field)
    if not _NAME_RE.fullmatch(value):
        raise _fail(f"{field} must be 1-128 chars of A-Z a-z 0-9 . _ : -", field)
    return value


def validate_owner(owner: str) -> str:
    """Validate a lease owner token (see :func:`AnarchyBots.storage.new_owner_token`)."""
    return validate_name(owner, "owner")


def validate_cursor(cursor: str) -> str:
    """Validate an events cursor: 1-128 printable, non-space ASCII characters."""
    value = _check_str(cursor, "cursor")
    if not _CURSOR_RE.fullmatch(value):
        raise _fail("cursor must be 1-128 printable non-space ASCII characters", "cursor")
    return value


def validate_state_value(value: str) -> str:
    """Validate a runtime-state value (small text, never chat content)."""
    text = _check_str(value, "value")
    if len(text) > MAX_STATE_VALUE_CHARS or "\x00" in text:
        raise _fail(
            f"value must be at most {MAX_STATE_VALUE_CHARS} chars and contain no NUL", "value"
        )
    return text


def validate_ttl(ttl: float | None, *, field: str = "ttl", allow_none: bool = True) -> float | None:
    """Validate a TTL in seconds: finite, > 0 and at most :data:`MAX_LEASE_TTL`."""
    if ttl is None:
        if allow_none:
            return None
        raise _fail(f"{field} is required", field)
    if not _is_number(ttl):  # callers may pass anything; do not trust the annotation
        raise _fail(f"{field} must be a number of seconds", field)
    if not math.isfinite(ttl) or ttl <= 0 or ttl > MAX_LEASE_TTL:
        raise _fail(f"{field} must be > 0 and <= {MAX_LEASE_TTL:g} seconds", field)
    return float(ttl)


def validate_required_ttl(ttl: float, *, field: str = "ttl") -> float:
    """Like :func:`validate_ttl` but ``None`` is not accepted."""
    result = validate_ttl(ttl, field=field, allow_none=False)
    assert result is not None  # noqa: S101 - narrowed by allow_none=False
    return result


def validate_limit(limit: int, *, maximum: int = 1000) -> int:
    """Validate a batch size for :meth:`EventQueue.get`."""
    if not _is_int(limit) or not 1 <= limit <= maximum:
        raise _fail(f"limit must be an integer between 1 and {maximum}", "limit")
    return limit


def validate_payload(payload: bytes | str, *, max_bytes: int) -> bytes:
    """Normalise a queue payload to bytes and enforce the size bound."""
    data = _as_bytes(payload)
    if data is None:
        raise _fail("payload must be bytes or str", "payload")
    if not data:
        raise _fail("payload must not be empty", "payload")
    if len(data) > max_bytes:
        raise _fail(f"payload exceeds {max_bytes} bytes", "payload")
    return data


def validate_receipts(receipts: Sequence[str]) -> list[str]:
    """Validate a sequence of queue receipts (opaque short tokens)."""
    if not _is_sequence(receipts):
        raise _fail("receipts must be a sequence of strings", "receipts")
    out: list[str] = []
    for item in receipts:
        text = _check_str(item, "receipt")
        if not _RECEIPT_RE.fullmatch(text):
            raise _fail("receipt is malformed", "receipt")
        out.append(text)
    return out
