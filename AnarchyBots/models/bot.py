"""The bot itself: ``GET /me`` and the bot object inside profile answers."""

from __future__ import annotations

# ruff: noqa: TC001
# (pydantic resolves field annotations at runtime, so these imports must stay at module level.)
from enum import StrEnum

from pydantic import Field

from AnarchyBots.models._base import ResponseModel
from AnarchyBots.models._types import IdStr, UtcDatetime, UuidStr
from AnarchyBots.models.thread import Thread

__all__ = ["BotIdentity", "BotInfo", "BotKind", "EventsMode", "WebhookHealth"]


class BotKind(StrEnum):
    """Known values of ``bot.kind``. Fields stay plain ``str`` so unknown future kinds are
    preserved.
    """

    DEVELOPER = "developer"
    COMMUNITY = "community"


class EventsMode(StrEnum):
    """Known values of ``bot.eventsMode`` (``polling`` = no webhook; the modes are exclusive)."""

    POLLING = "polling"
    WEBHOOK = "webhook"


class WebhookHealth(ResponseModel):
    """``webhook`` of ``GET /me`` (``None`` for a bot without a webhook).

    The prose reference only mentions ``webhook.paused``, ``failureStreak`` and "the last failure";
    the exact key names come from the official client's type (``lastSuccessTime``,
    ``lastFailureTime``, ``lastFailureReason``).
    """

    last_success_time: UtcDatetime | None = None
    last_failure_time: UtcDatetime | None = None
    last_failure_reason: str | None = None
    failure_streak: int = 0
    paused: bool = False


class BotInfo(ResponseModel):
    """The ``bot`` object. ``kind`` and ``events_mode`` are only present on ``GET /me`` (not on
    profile writes).
    """

    bot_id: UuidStr
    uid: UuidStr
    name: str
    webhook_url: str | None = None
    status: int | None = None
    ndc_id: int | None = None
    read_all_messages: bool = False
    command_prefix: str | None = None
    status_text: str | None = None
    created_time: UtcDatetime | None = None
    icon: str | None = None
    kind: str | None = None
    events_mode: str | None = None

    @property
    def is_community(self) -> bool:
        return self.kind == BotKind.COMMUNITY

    @property
    def is_developer(self) -> bool:
        return self.kind == BotKind.DEVELOPER

    @property
    def uses_polling(self) -> bool:
        return self.events_mode == EventsMode.POLLING

    @property
    def uses_webhook(self) -> bool:
        return self.events_mode == EventsMode.WEBHOOK


class BotIdentity(ResponseModel):
    """Result of ``GET /me``: the bot, every chat it was added to and its webhook health."""

    bot: BotInfo
    thread_ids: tuple[IdStr, ...] = ()
    threads: tuple[Thread, ...] = Field(default=(), alias="threadList")
    webhook: WebhookHealth | None = None

    @property
    def bot_id(self) -> str:
        return self.bot.bot_id

    @property
    def kind(self) -> str | None:
        return self.bot.kind

    @property
    def is_community(self) -> bool:
        return self.bot.is_community

    def thread(self, thread_id: str) -> Thread | None:
        """The ``threadList`` entry for ``thread_id`` (``None`` if the chat no longer lists it)."""
        return next((t for t in self.threads if t.thread_id == thread_id), None)
