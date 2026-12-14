"""Runtime argument validation for the media package.

Public functions are typed, but SDK users may call them from untyped code, so arguments are
checked at runtime too. The helpers take ``object`` so static checkers do not flag the checks as
redundant.
"""

from __future__ import annotations

from AnarchyBots.exceptions import ValidationError

__all__ = ["non_empty_str", "positive_int", "positive_number_or_none"]


def positive_int(name: str, value: object) -> int:
    """Return ``value`` if it is a positive ``int`` (not ``bool``), else raise."""
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        msg = "must be a positive integer"
        raise ValidationError(msg, field=name)
    return value


def positive_number_or_none(name: str, value: object) -> float | None:
    """Return ``value`` if it is ``None`` or a positive number, else raise ``ValidationError``."""
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int | float) or not value > 0:
        msg = "must be a positive number or None"
        raise ValidationError(msg, field=name)
    return float(value)


def non_empty_str(name: str, value: object) -> str:
    """Return ``value`` if it is a non-empty ``str``, else raise ``ValidationError``."""
    if not isinstance(value, str) or not value:
        msg = "must be a non-empty string"
        raise ValidationError(msg, field=name)
    return value
