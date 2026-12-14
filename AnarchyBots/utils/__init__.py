"""Small, dependency-free helpers shared across the SDK.

Names are re-exported *lazily* (PEP 562) so that importing a leaf helper such as
:mod:`AnarchyBots.utils.redact` from :mod:`AnarchyBots.exceptions` never causes an import cycle.
"""

from __future__ import annotations

import importlib
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from AnarchyBots.utils.clock import Clock, SystemClock
    from AnarchyBots.utils.ids import (
        new_idempotency_key,
        normalize_numeric_id,
        normalize_uuid,
        path_segment,
        validate_idempotency_key,
    )
    from AnarchyBots.utils.json import dumps_compact, loads_limited
    from AnarchyBots.utils.optional import require
    from AnarchyBots.utils.redact import (
        REDACTED,
        SENSITIVE_KEYS,
        preview,
        redact_headers,
        redact_mapping,
        redact_text,
    )
    from AnarchyBots.utils.sentinel import UNSET, Omittable, is_set
    from AnarchyBots.utils.time import parse_utc, to_wire, utcnow

_EXPORTS: dict[str, str] = {
    "Clock": "clock",
    "SystemClock": "clock",
    "new_idempotency_key": "ids",
    "normalize_numeric_id": "ids",
    "normalize_uuid": "ids",
    "path_segment": "ids",
    "validate_idempotency_key": "ids",
    "dumps_compact": "json",
    "loads_limited": "json",
    "require": "optional",
    "REDACTED": "redact",
    "SENSITIVE_KEYS": "redact",
    "preview": "redact",
    "redact_headers": "redact",
    "redact_mapping": "redact",
    "redact_text": "redact",
    "UNSET": "sentinel",
    "Omittable": "sentinel",
    "is_set": "sentinel",
    "parse_utc": "time",
    "to_wire": "time",
    "utcnow": "time",
}

__all__ = [
    "REDACTED",
    "SENSITIVE_KEYS",
    "UNSET",
    "Clock",
    "Omittable",
    "SystemClock",
    "dumps_compact",
    "is_set",
    "loads_limited",
    "new_idempotency_key",
    "normalize_numeric_id",
    "normalize_uuid",
    "parse_utc",
    "path_segment",
    "preview",
    "redact_headers",
    "redact_mapping",
    "redact_text",
    "require",
    "to_wire",
    "utcnow",
    "validate_idempotency_key",
]


def __getattr__(name: str) -> Any:
    module = _EXPORTS.get(name)
    if module is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    value = getattr(importlib.import_module(f"{__name__}.{module}"), name)
    globals()[name] = value
    return value


def __dir__() -> list[str]:
    return sorted([*globals(), *_EXPORTS])
