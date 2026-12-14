"""Pure parsing helpers for headers and the Anarchy response envelope (no I/O, no SDK exceptions)."""

from __future__ import annotations

import math
import re
import time
from datetime import UTC
from email.utils import parsedate_to_datetime
from typing import TYPE_CHECKING, Any, Final

from AnarchyBots.constants import (
    ENVELOPE_DURATION,
    ENVELOPE_STATUSCODE,
    ENVELOPE_TIMESTAMP,
)

if TYPE_CHECKING:
    from collections.abc import Mapping

__all__ = [
    "ENVELOPE_PREFIX",
    "is_json_content_type",
    "parse_retry_after",
    "split_envelope",
]

ENVELOPE_PREFIX: Final = "anarchy:"

_JSON_CT_RE: Final = re.compile(
    r"^\s*application/(?:[a-z0-9.+-]+\+)?json\s*(?:;.*)?$", re.IGNORECASE
)
_DELTA_RE: Final = re.compile(r"^\s*\d+(?:\.\d+)?\s*$")


def parse_retry_after(value: str | None, *, now: float | None = None) -> float | None:
    """Parse a ``Retry-After`` header (delta-seconds or HTTP-date) into non-negative finite seconds.

    Anything malformed, negative-nonsense, NaN or infinite yields ``None`` (the caller falls back to backoff).
    """
    if value is None:
        return None
    text = value.strip()
    if not text:
        return None
    if _DELTA_RE.match(text):
        seconds = float(text)
        return seconds if math.isfinite(seconds) else None
    try:
        moment = parsedate_to_datetime(text)
    except (TypeError, ValueError, IndexError):
        return None
    if moment.tzinfo is None:  # "-0000" style dates carry no zone: HTTP dates are always UTC
        moment = moment.replace(tzinfo=UTC)
    current = time.time() if now is None else now
    return max(0.0, moment.timestamp() - current)


def is_json_content_type(value: str | None) -> bool:
    """True for ``application/json`` and ``application/<x>+json`` (parameters such as charset allowed)."""
    return bool(value) and _JSON_CT_RE.match(value or "") is not None


def _opt_str(value: Any) -> str | None:
    return value if isinstance(value, str) else (None if value is None else str(value))


def split_envelope(
    obj: Mapping[str, Any],
) -> tuple[dict[str, Any], int | None, str | None, str | None]:
    """Split a response object into ``(data, statuscode, timestamp, duration)``.

    ``data`` is a *new* dict without any ``anarchy:``-prefixed key (current and future envelope fields); the
    full original stays available to the caller as ``raw``. ``statuscode`` is ``None`` if absent or not an
    integer (a bool is not accepted as an integer).
    """
    data = {k: v for k, v in obj.items() if not str(k).startswith(ENVELOPE_PREFIX)}
    code = obj.get(ENVELOPE_STATUSCODE)
    statuscode = code if isinstance(code, int) and not isinstance(code, bool) else None
    return (
        data,
        statuscode,
        _opt_str(obj.get(ENVELOPE_TIMESTAMP)),
        _opt_str(obj.get(ENVELOPE_DURATION)),
    )
