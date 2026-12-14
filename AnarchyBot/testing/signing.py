"""Webhook signing helpers for tests.

The scheme is the one in the upstream "Webhook" section: ``HMAC-SHA256(secret,
"<timestamp>.<raw body>")``, hex-encoded and sent as ``X-Anarchy-Bot-Signature: v1=<hex>`` next to
``X-Anarchy-Bot-Timestamp`` (seconds).  ``X-Anarchy-Bot-Event-Id`` and ``X-Anarchy-Bot-Attempt``
are *outside* the signature (logging only).

:func:`sign_webhook` produces the headers a delivery would carry; :func:`reference_verify` is a
literal port of the upstream Python reference verifier, usable as an independent oracle when
testing a real verifier.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import time
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from collections.abc import Mapping

__all__ = ["compute_signature", "reference_verify", "sign_webhook"]

HEADER_TIMESTAMP = "X-Anarchy-Bot-Timestamp"
HEADER_SIGNATURE = "X-Anarchy-Bot-Signature"
HEADER_EVENT_ID = "X-Anarchy-Bot-Event-Id"
HEADER_ATTEMPT = "X-Anarchy-Bot-Attempt"


def _as_bytes(body: bytes | str) -> bytes:
    return body.encode("utf-8") if isinstance(body, str) else bytes(body)


def compute_signature(secret: str, timestamp: int | str, body: bytes | str) -> str:
    """Return the hex HMAC-SHA256 of ``<timestamp>.<body>`` (without the ``v1=`` prefix)."""
    message = str(timestamp).encode("ascii") + b"." + _as_bytes(body)
    return hmac.new(secret.encode("utf-8"), message, hashlib.sha256).hexdigest()


def sign_webhook(
    body: bytes | str,
    secret: str,
    timestamp: int | None = None,
    *,
    event_id: str | None = None,
    attempt: int | None = None,
) -> dict[str, str]:
    """Build the delivery headers for ``body`` signed with ``secret``.

    Args:
        body: The **raw** request body, exactly as it will be sent.
        secret: The webhook secret (synthetic in tests).
        timestamp: Unix seconds; defaults to ``int(time.time())``.  Pass an old/future value to
            craft
            stale or future deliveries.
        event_id: Adds ``X-Anarchy-Bot-Event-Id`` (not part of the signature).
        attempt: Adds ``X-Anarchy-Bot-Attempt`` (not part of the signature).
    """
    ts = int(time.time()) if timestamp is None else int(timestamp)
    headers = {
        HEADER_TIMESTAMP: str(ts),
        HEADER_SIGNATURE: "v1=" + compute_signature(secret, ts, body),
        "Content-Type": "application/json",
    }
    if event_id is not None:
        headers[HEADER_EVENT_ID] = event_id
    if attempt is not None:
        headers[HEADER_ATTEMPT] = str(attempt)
    return headers


def reference_verify(
    raw_body: bytes,
    headers: Mapping[str, str],
    secret: str,
    *,
    now: float | None = None,
    tolerance: int = 300,
) -> Any | None:
    """Literal port of the upstream reference ``verify``; returns the parsed event or ``None``.

    Header lookup is case-insensitive.  Use this as an *oracle* in tests for a production verifier;
    do not
    use it in production code (the SDK ships its own hardened implementation).
    """
    lowered = {k.lower(): v for k, v in headers.items()}
    ts = lowered.get(HEADER_TIMESTAMP.lower(), "")
    sig = lowered.get(HEADER_SIGNATURE.lower(), "")
    current = time.time() if now is None else now
    if not ts.isdigit() or abs(current - int(ts)) > tolerance or not sig.startswith("v1="):
        return None
    expected = hmac.new(secret.encode(), ts.encode() + b"." + raw_body, hashlib.sha256).hexdigest()
    got = sig[3:]
    if len(got) != len(expected) or not hmac.compare_digest(got, expected):
        return None
    return json.loads(raw_body)
