"""Secret redaction helpers.

This module is a **leaf**: it imports nothing from the rest of ``AnarchyBots`` so that
:mod:`AnarchyBots.exceptions` can use it without import cycles.

Redacted material: bot tokens (``anb_…``), ``Authorization`` values, bearer/JWT tokens (LiveKit
grants), webhook signatures (``v1=<hex>``), URL credentials (proxy URLs), ``token=``/``secret=``
style query/form parameters and any explicitly supplied secret string."""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping
from typing import Any, Final, cast

from AnarchyBots.utils._untyped import opaque

__all__ = [
    "REDACTED",
    "SENSITIVE_HEADERS",
    "SENSITIVE_KEYS",
    "clip_redacted",
    "preview",
    "redact_headers",
    "redact_mapping",
    "redact_text",
]

REDACTED: Final = "***"

SENSITIVE_KEYS: Final[tuple[str, ...]] = (
    "token",
    "secret",
    "signature",
    "authorization",
    "password",
    "passwd",
    "apikey",
    "grant",
    "jwt",
    "proxy",
    "credential",
    "cookie",
    "bearer",
)
"""Substrings (matched on the lower-cased key with ``-``/``_``/``:`` removed) that mark a mapping
key as secret.
"""

SENSITIVE_HEADERS: Final[frozenset[str]] = frozenset(
    {
        "authorization",
        "proxy-authorization",
        "cookie",
        "set-cookie",
        "x-anarchy-bot-signature",
        "x-api-key",
        "x-auth-token",
    }
)

_MAX_DEPTH: Final = 24
_MAX_TEXT_SCAN: Final = 1_000_000
_MAX_REPR_SCAN: Final = 65_536
_CUT_MARGIN: Final = 256

_PATTERNS: Final[tuple[tuple[re.Pattern[str], str], ...]] = (
    # Bot tokens: anb_<anything token-like>
    (re.compile(r"\banb_[A-Za-z0-9_\-.~+/=]{3,}"), REDACTED),
    # Authorization header/value in free text: "Authorization: Bot xyz" / "authorization=..."
    (
        re.compile(
            r"(?i)\b(authorization|proxy-authorization)"
            r"(\s*[:=]\s*)(?:(?:bot|bearer|basic)\s+)?[^\s,;\"']+"
        ),
        rf"\1\2{REDACTED}",
    ),
    # Bearer tokens (JWT-length) and "Bot <token containing a digit, >=16 chars>"
    (re.compile(r"(?i)\b(bearer)\s+[A-Za-z0-9._~+/=\-]{16,}"), rf"\1 {REDACTED}"),
    (
        re.compile(r"\b(Bot)\s+(?=[A-Za-z0-9._~+/=\-]*\d)[A-Za-z0-9._~+/=\-]{16,}"),
        rf"\1 {REDACTED}",
    ),
    # JWT-looking blobs (LiveKit grants): eyJ... (also truncated ones)
    (re.compile(r"\beyJ[A-Za-z0-9_\-]{8,}(?:\.[A-Za-z0-9_\-]*)*"), REDACTED),
    # Webhook signatures
    (re.compile(r"\bv1=[0-9A-Fa-f]{16,}"), f"v1={REDACTED}"),
    # URL userinfo (proxy credentials): scheme://user:pass@host
    # The scheme length is bounded ({0,31}): an unbounded ``[a-z0-9+.\-]*`` restarts its scan at every
    # word boundary of a long ``a.a.a.`` run and made redaction quadratic (hostile server text -> DoS).
    (re.compile(r"(?i)\b([a-z][a-z0-9+.\-]{0,31}://)[^/\s:@]*:[^/\s@]*@"), rf"\1{REDACTED}@"),
    (re.compile(r"(?i)\b([a-z][a-z0-9+.\-]{0,31}://)[^/\s:@]+@"), rf"\1{REDACTED}@"),
    # key=value / "key": "value" for sensitive names
    (
        re.compile(
            r"(?i)\b(access_token|refresh_token|token|secret|webhook_secret|signature|password"
            r"|passwd|api_key|apikey|grant)(\s*=\s*)[^&\s,;\"']+"
        ),
        rf"\1\2{REDACTED}",
    ),
    (
        re.compile(
            r"(?i)([\"'](?:access_token|refresh_token|token|secret|webhook_?secret|signature"
            r"|password|api_?key|grant)[\"']\s*:\s*)[\"'][^\"']*[\"']"
        ),
        rf"\1\"{REDACTED}\"",
    ),
)


def redact_text(text: str, secrets: Iterable[str | None] = ()) -> str:
    """Replace every known secret shape (and each string in ``secrets``) with ``***``.

    ``secrets`` entries shorter than 4 characters are ignored (they would mangle ordinary text).
    The function never raises for ``str`` input and is idempotent.
    """
    raw = opaque(text)
    if not isinstance(raw, str):
        text = str(raw)
    if len(text) > _MAX_TEXT_SCAN:
        text = text[:_MAX_TEXT_SCAN] + "…[truncated]"
    for secret in secrets:
        if secret and len(secret) >= 4 and secret in text:
            text = text.replace(secret, REDACTED)
    for pattern, repl in _PATTERNS:
        text = pattern.sub(repl, text)
    return text


def _normalise_key(key: str) -> str:
    return key.lower().replace("-", "").replace("_", "").replace(":", "")


def _is_sensitive_key(key: str, keys: Iterable[str]) -> bool:
    norm = _normalise_key(key)
    return any(k in norm for k in keys)


def redact_headers(headers: Mapping[str, Any] | Iterable[tuple[str, Any]]) -> dict[str, str]:
    """Copy of ``headers`` with secret header values replaced (names keep their original case).

    Non-sensitive header values are still passed through :func:`redact_text` (e.g. a proxied URL).
    """
    items: Iterable[tuple[Any, Any]] = (
        cast("Mapping[Any, Any]", headers).items() if isinstance(headers, Mapping) else headers
    )
    out: dict[str, str] = {}
    for name, value in items:
        lname = str(name).lower()
        if lname in SENSITIVE_HEADERS or _is_sensitive_key(
            lname, ("token", "secret", "signature", "password")
        ):
            out[str(name)] = REDACTED
        else:
            out[str(name)] = redact_text(str(value))
    return out


def redact_mapping(
    obj: Any,
    keys: Iterable[str] = SENSITIVE_KEYS,
    *,
    max_str: int | None = None,
    secrets: Iterable[str | None] = (),
    _depth: int = 0,
) -> Any:
    """Deep, copying redaction of JSON-like data.

    Mapping values whose *key* contains a sensitive substring become ``***``; every other string is
    passed through :func:`redact_text`. Containers deeper than a safe limit are replaced by ``"…"``.
    Unknown object types are replaced by their redacted ``repr``.

    ``max_str`` bounds the work and the memory kept for diagnostics: longer strings are cut (before
    redaction, with a margin so a secret straddling the cut is still seen) and end with ``…``.
    ``secrets`` are literal values (a bot token, a webhook secret) removed from every string in
    addition to the shape-based patterns."""
    keys = tuple(keys)
    secrets = tuple(secrets)
    result: Any
    if _depth > _MAX_DEPTH:
        result = "…"
    elif obj is None or isinstance(obj, (bool, int, float)):
        result = obj
    elif isinstance(obj, str):
        if max_str is not None and len(obj) > max_str:
            result = redact_text(obj[: max_str + _CUT_MARGIN], secrets)[:max_str] + "…"
        else:
            result = redact_text(obj, secrets)
    elif isinstance(obj, (bytes, bytearray, memoryview)):
        result = f"<{len(cast('bytes', obj))} bytes>"
    elif isinstance(obj, Mapping):
        result = {
            k: (
                REDACTED
                if isinstance(k, str) and _is_sensitive_key(k, keys)
                else redact_mapping(v, keys, max_str=max_str, secrets=secrets, _depth=_depth + 1)
            )
            for k, v in cast("Mapping[Any, Any]", obj).items()  # type: ignore[redundant-cast]
        }
    elif isinstance(obj, (list, tuple, set, frozenset)):
        result = [
            redact_mapping(v, keys, max_str=max_str, secrets=secrets, _depth=_depth + 1)
            for v in cast("Iterable[Any]", obj)
        ]
    else:
        result = redact_text(repr(obj)[:_MAX_REPR_SCAN])
    return result


def clip_redacted(text: str, limit: int) -> str:
    """Redact ``text`` and cut it to ``limit`` characters (``…`` marks a cut).

    Server-supplied strings go through here: the input is truncated *before* the (linear but not
    free) redaction so a multi-megabyte hostile value cannot cost more than its visible prefix, with a
    margin so a secret straddling the cut is still recognised and the final cut drops its tail."""
    if limit <= 0:
        return ""
    cleaned = redact_text(text[: limit + _CUT_MARGIN])
    return cleaned if len(cleaned) <= limit else cleaned[: limit - 1] + "…"


def preview(value: Any, n: int = 64) -> str:
    """A short, redacted, single-line ``repr`` of ``value`` for error messages (never in full).

    Only the head of the ``repr`` is inspected, so previewing a huge or hostile value stays cheap."""
    text = redact_text(repr(value)[: max(n, 0) * 4 + _CUT_MARGIN])
    text = text.replace("\n", "\\n").replace("\r", "\\r")
    if len(text) > n:
        return text[: max(n - 1, 0)] + "…"
    return text
