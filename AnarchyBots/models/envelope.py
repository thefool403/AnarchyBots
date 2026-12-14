"""The envelope carried by every API answer."""

from __future__ import annotations

# ruff: noqa: TC001
# (pydantic resolves field annotations at runtime, so these imports must stay at module level.)
from typing import Any

from pydantic import ConfigDict, Field, field_validator

from AnarchyBots.models._base import ResponseModel
from AnarchyBots.models._types import UtcDatetime

__all__ = ["ApiEnvelope"]


class ApiEnvelope(ResponseModel):
    """``anarchy:statuscode`` (0 on success), ``anarchy:timestamp``, ``anarchy:duration`` and, on
    errors, ``anarchy:message`` / ``anarchy:error`` (the stable cause) / ``anarchy:field``.

    Only the envelope keys are kept (the rest of the body is ignored here); the HTTP status and
    ``statuscode`` are different numbers, and ``error`` — not ``statuscode`` — is what programs must
    branch on.
    """

    # Match ONLY the ``anarchy:*`` aliases. By-name population would let the field ``message``
    # swallow the body's own
    # ``message`` key (the sent/fetched message object) and ``error``/``field`` collide similarly.
    model_config = ConfigDict(extra="ignore", populate_by_name=False)

    statuscode: int | None = Field(default=None, alias="anarchy:statuscode")
    timestamp: UtcDatetime | None = Field(default=None, alias="anarchy:timestamp")
    duration: str | None = Field(default=None, alias="anarchy:duration")
    message: str | None = Field(default=None, alias="anarchy:message")
    error: str | None = Field(default=None, alias="anarchy:error")
    field: str | None = Field(default=None, alias="anarchy:field")

    @field_validator("duration", mode="before")
    @classmethod
    def _duration_to_str(cls, value: Any) -> Any:
        # Upstream sends a string ("4"); tolerate a number rather than failing on a harmless change.
        return (
            str(value) if isinstance(value, (int, float)) and not isinstance(value, bool) else value
        )

    @property
    def is_error(self) -> bool:
        """``True`` when the body reports an API-level error (also inside an HTTP 2xx answer)."""
        return self.error is not None or (self.statuscode not in (None, 0))
