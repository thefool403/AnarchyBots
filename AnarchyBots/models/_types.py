"""Reusable annotated types and validator helpers for :mod:`AnarchyBots.models`.

Design notes
------------

* **Identifiers stay strings.** ``threadId`` / ``messageId`` are digit strings upstream; if an
  integer ever arrives it is converted to ``str`` (never the other way round). UUIDs are kept
  exactly as received (no case normalisation) so they can be used as stable dictionary / storage
  keys.
* **Lenient on data from the server, strict on data from the application.** The length / charset
  checks below only run when a model is validated *without* ``context={"lenient": True}``. Response
  models (see :class:`AnarchyBots.models._base.ResponseModel`) always validate leniently so that an
  upstream limit change can never break a bot that merely *reads* messages.
"""

from __future__ import annotations

# ruff: noqa: TC003
# (pydantic resolves field annotations at runtime, so these imports must stay at module level.)
import re
import uuid
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Annotated, Any, cast
from urllib.parse import urlsplit

from pydantic import AfterValidator, BeforeValidator, PlainValidator, ValidationInfo
from pydantic_core import PydanticCustomError

from AnarchyBots.utils.sentinel import UNSET

__all__ = [
    "HttpsUrl",
    "IdStr",
    "MediaUrl",
    "UtcDatetime",
    "UuidStr",
    "bounded",
    "https_url_validator",
    "is_lenient",
    "media_url_validator",
    "omittable",
    "parse_uuid",
    "require_str",
    "to_snake",
]

_CAMEL_RE = re.compile(r"(?<!^)(?=[A-Z])")
_CONTROL_OR_SPACE_RE = re.compile(r"[\x00-\x20\x7f]")


def to_snake(name: str) -> str:
    """``replyMessageId`` -> ``reply_message_id`` (used to present Python-style error paths)."""
    return _CAMEL_RE.sub("_", name).lower()


def is_lenient(info: ValidationInfo | None) -> bool:
    """True when the validation context asks for lenient (server data) validation."""
    context: Any = None if info is None else info.context
    return isinstance(context, dict) and bool(cast("dict[str, Any]", context).get("lenient"))


# --------------------------------------------------------------------------- identifiers
def _to_str_id(value: Any) -> Any:
    if isinstance(value, bool):  # bool is an int subclass: never a valid identifier
        raise PydanticCustomError("id_type", "Identifier must be a string, not a boolean")
    if isinstance(value, int):
        return str(value)
    if isinstance(value, uuid.UUID):
        return str(value)
    return value


IdStr = Annotated[str, BeforeValidator(_to_str_id)]
"""A chat / message / event / account id, always a ``str`` (ints are converted, never reverse)."""

UuidStr = Annotated[str, BeforeValidator(_to_str_id)]
"""A UUID kept as the exact string upstream sent (``uuid.UUID`` inputs are rendered canonically)."""


def parse_uuid(value: str | None) -> uuid.UUID | None:
    """Return ``value`` as a :class:`uuid.UUID`, or ``None`` when absent or not a UUID (never
    raises).
    """
    if value is None:
        return None
    try:
        return uuid.UUID(value)
    except (ValueError, AttributeError, TypeError):
        return None


# --------------------------------------------------------------------------- datetimes
def _as_utc(value: datetime) -> datetime:
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)


UtcDatetime = Annotated[datetime, AfterValidator(_as_utc)]
"""Timezone-aware UTC datetime (naive values are read as UTC; ``...Z`` strings work)."""


# --------------------------------------------------------------------------- bounded strings
def bounded(max_len: int, *, min_len: int = 1) -> AfterValidator:
    def check(value: str, info: ValidationInfo) -> str:
        if is_lenient(info):
            return value
        if len(value) < min_len:
            raise PydanticCustomError(
                "string_too_short",
                "String should have at least {min_length} character(s)",
                {"min_length": min_len},
            )
        if len(value) > max_len:
            raise PydanticCustomError(
                "string_too_long",
                "String should have at most {max_length} characters",
                {"max_length": max_len},
            )
        return value

    return AfterValidator(check)


# --------------------------------------------------------------------------- urls
def _check_url(value: str, info: ValidationInfo, *, https_only: bool, max_len: int | None) -> str:
    if is_lenient(info):
        return value
    if max_len is not None and len(value) > max_len:
        raise PydanticCustomError(
            "string_too_long",
            "String should have at most {max_length} characters",
            {"max_length": max_len},
        )
    if not value or _CONTROL_OR_SPACE_RE.search(value):
        raise PydanticCustomError(
            "url_invalid", "URL must not be empty or contain whitespace/control characters"
        )
    try:
        parts = urlsplit(value)
    except ValueError as exc:
        raise PydanticCustomError("url_invalid", "Invalid URL") from exc
    allowed = ("https",) if https_only else ("https", "http")
    if parts.scheme.lower() not in allowed:
        wanted = "https" if https_only else "http or https"
        raise PydanticCustomError("url_scheme", "URL scheme must be {wanted}", {"wanted": wanted})
    if not parts.netloc or not parts.hostname:
        raise PydanticCustomError("url_invalid", "URL must include a host")
    return value


def _https_url(value: str, info: ValidationInfo) -> str:
    from AnarchyBots.constants import Limits

    return _check_url(value, info, https_only=True, max_len=Limits.EMBED_URL_MAX)


def _media_url(value: str, info: ValidationInfo) -> str:
    # Syntactic check only. *Provenance* ("was this URL returned by POST /media?") is enforced by
    # the
    # media subsystem / resources layer, which owns the per-bot upload registry.
    return _check_url(value, info, https_only=False, max_len=None)


https_url_validator = AfterValidator(_https_url)
media_url_validator = AfterValidator(_media_url)

HttpsUrl = Annotated[str, https_url_validator]
"""``https`` URL of at most 512 characters (embed ``url``; tapping the title opens it)."""

MediaUrl = Annotated[str, media_url_validator]
"""``http(s)`` URL without whitespace/control characters (provenance is checked elsewhere)."""


# --------------------------------------------------------------------------- omittable
# (UNSET-aware) fields
def omittable(check: Callable[[Any], Any]) -> PlainValidator:
    """Validator for ``T | UNSET`` request fields.

    ``UNSET`` passes through untouched (the key is omitted from the wire); every other value goes
    through ``check``, which returns the normalised value or raises ``PydanticCustomError``. Using a
    plain validator keeps the error path clean (a ``T | None | UNSET`` union would add confusing
    branch names to the field path).
    """

    def validate(value: Any) -> Any:
        return value if value is UNSET else check(value)

    return PlainValidator(validate)


def require_str(value: Any) -> str:
    """Raise a pydantic error unless ``value`` is a ``str`` (no implicit number coercion)."""
    if not isinstance(value, str):
        raise PydanticCustomError("string_type", "Input should be a string")
    return value
