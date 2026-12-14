"""Community live rooms (community bots only): ``GET /live-rooms`` and ``POST .../join``."""

from __future__ import annotations

# ruff: noqa: TC001
# (pydantic resolves field annotations at runtime, so these imports must stay at module level.)
from datetime import UTC, datetime, timedelta
from enum import StrEnum

from pydantic import Field, SecretStr

from AnarchyBots.constants import Limits
from AnarchyBots.models._base import ResponseModel
from AnarchyBots.models._types import IdStr, UtcDatetime

__all__ = ["ChannelType", "LiveGrant", "LiveRoom"]


class ChannelType(StrEnum):
    """Known ``channelType`` values (the field stays a plain ``str``)."""

    VOICE = "voice"
    VIDEO = "video"


class LiveRoom(ResponseModel):
    """An item of ``roomList``: a live voice/video room of the bot's community."""

    thread_id: IdStr
    title: str | None = None
    channel_type: str | None = None
    participant_count: int = 0
    joined: bool = False


def _now() -> datetime:
    return datetime.now(UTC)


class LiveGrant(ResponseModel):
    """The LiveKit grant returned by ``POST /live-rooms/:threadId/join``.

    It is a **credential**: ``token`` is a :class:`pydantic.SecretStr` (hidden from ``repr``,
    ``str``, ``model_dump`` and ``to_wire``; use :meth:`reveal_token` only at the single place where
    you hand it to the LiveKit SDK). It is valid for 60 seconds from the moment it was *received*:
    check :meth:`is_expired` before connecting and never reuse an expired grant; request a new one.
    """

    url: str
    token: SecretStr
    identity: str
    received_at: UtcDatetime = Field(default_factory=_now, exclude=True)

    @property
    def expires_at(self) -> datetime:
        """When the grant stops being valid (``received_at`` + 60 s, derived at parse time)."""
        return self.received_at + timedelta(seconds=Limits.LIVE_GRANT_TTL_S)

    def seconds_remaining(self, *, now: datetime | None = None) -> float:
        """Seconds until expiry (negative once expired)."""
        return (self.expires_at - (now or _now())).total_seconds()

    def is_expired(self, *, margin: float = 0.0, now: datetime | None = None) -> bool:
        """``True`` if fewer than ``margin`` seconds remain."""
        return self.seconds_remaining(now=now) <= margin

    def reveal_token(self) -> str:
        """The raw LiveKit JWT. Do not log it."""
        return self.token.get_secret_value()
