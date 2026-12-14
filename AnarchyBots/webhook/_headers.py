"""Header normalisation shared by the verifier and the framework integrations.

Frameworks hand over headers in different shapes (a ``dict``, Starlette ``Headers``, werkzeug
``EnvironHeaders``, a list of raw ``(bytes, bytes)`` ASGI pairs). The verifier needs exactly three
guarantees from them: lookups are **case-insensitive**, values are **text**, and a header that was
sent **more than once** is detected (never silently resolved to "first" or "last" - an attacker
who can add a header should not be able to choose which signature is verified).
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from typing import Any

__all__ = ["HeaderInput", "collect_headers", "single_header"]

HeaderInput = Mapping[str, str] | Iterable[tuple[str | bytes, str | bytes]]
"""Anything that yields ``(name, value)`` pairs (every pair, duplicates included)."""

_MAX_HEADER_VALUE = 1024
"""Webhook headers are short (a timestamp, ``v1=`` + 64 hex, a UUID). Longer values are noise."""


def _text(value: object) -> str | None:
    if isinstance(value, str):
        return value
    if isinstance(value, (bytes, bytearray)):
        return bytes(value).decode("latin-1")  # HTTP header octets are ISO-8859-1 by definition
    return None


def _pairs(headers: HeaderInput) -> Iterable[tuple[object, object]]:
    items: Any = getattr(headers, "items", None)
    if callable(items):
        # ``Mapping.items()`` / Starlette ``Headers.items()`` / werkzeug ``Headers.items()``
        # all yield *every* pair, so duplicates stay visible.
        return items()  # type: ignore[no-any-return]
    return headers  # type: ignore[return-value]


def collect_headers(headers: HeaderInput, wanted: frozenset[str]) -> dict[str, list[str]]:
    """Collect the values of the ``wanted`` (lower-case) header names.

    Returns:
        ``{lower_name: [value, ...]}``; every occurrence is kept (in order). Names that do not
        appear are absent. Non-text values and values longer than 1 KiB are recorded as the
        empty string so the caller rejects them as malformed instead of ignoring them.
    """
    found: dict[str, list[str]] = {}
    for raw_name, raw_value in _pairs(headers):
        name = _text(raw_name)
        if name is None:
            continue
        lowered = name.strip().lower()
        if lowered not in wanted:
            continue
        value = _text(raw_value)
        if value is None or len(value) > _MAX_HEADER_VALUE:
            value = ""
        found.setdefault(lowered, []).append(value)
    return found


def single_header(found: Mapping[str, list[str]], name: str) -> tuple[str | None, bool]:
    """Return ``(value, duplicated)`` for one header name from :func:`collect_headers` output."""
    values = found.get(name)
    if not values:
        return None, False
    return values[0], len(values) > 1
