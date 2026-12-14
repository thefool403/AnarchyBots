"""UTC timestamp helpers. Upstream times are ISO 8601 in UTC (``2026-11-11T12:00:00.123Z``)."""

from __future__ import annotations

from datetime import UTC, datetime

from AnarchyBots.exceptions import ValidationError
from AnarchyBots.utils._untyped import opaque
from AnarchyBots.utils.redact import preview

__all__ = ["parse_utc", "to_wire", "utcnow"]


def utcnow() -> datetime:
    """The current time as a timezone-aware UTC ``datetime``."""
    return datetime.now(UTC)


def parse_utc(value: str) -> datetime:
    """Parse an ISO 8601 timestamp into an aware UTC ``datetime``.

    Accepts a trailing ``Z`` or any UTC offset (converted to UTC). A timestamp without an offset is
    interpreted as UTC (upstream only emits UTC). Raises :class:`ValidationError` on anything else.
    """
    raw = opaque(value)  # callers may pass anything at runtime; validate defensively
    if not isinstance(raw, str) or not raw:
        raise ValidationError(
            f"expected an ISO 8601 string, got {preview(raw, 40)}", field="timestamp"
        )
    try:
        parsed = datetime.fromisoformat(raw)
    except ValueError as exc:
        raise ValidationError(
            f"invalid ISO 8601 timestamp {preview(raw, 40)}", field="timestamp"
        ) from exc
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC)


def to_wire(value: datetime) -> str:
    """Format a ``datetime`` the way upstream does: UTC, millisecond precision, ``Z`` suffix."""
    candidate = opaque(value)
    if not isinstance(candidate, datetime):
        raise ValidationError(
            f"expected datetime, got {type(candidate).__name__}", field="timestamp"
        )
    aware = candidate.replace(tzinfo=UTC) if candidate.tzinfo is None else candidate.astimezone(UTC)
    return aware.strftime("%Y-%m-%dT%H:%M:%S.") + f"{aware.microsecond // 1000:03d}Z"
