"""What a bot may do, derived from its verified identity (``GET /me``).

Upstream distinguishes two bot kinds (https://api.anarchyapps.org/developers/bots#intro):

* **developer** bot - registered by an adult in *Settings > Developers*; receives *every text
  message* written in the chats it is in; cannot use live rooms.
* **community** bot - one per community, created by the Agent; by default only receives what is
  directed at it (commands, mentions, replies) unless the Agent granted the read-all permission;
  may join up to 3 live voice/video rooms at a time and play audio.

:class:`BotCapabilities` turns that into booleans you can branch on **before** spending a request.
It is advisory: the server stays authoritative and a wrong local guess never replaces the server's
answer (``not_community_bot`` is still mapped when the bot kind was unknown).
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING

from AnarchyBots.constants import Limits
from AnarchyBots.exceptions import CapabilityError
from AnarchyBots.models.bot import BotKind

if TYPE_CHECKING:
    from AnarchyBots.models.bot import BotIdentity

__all__ = ["BotCapabilities", "require_live_rooms"]


@dataclass(frozen=True, slots=True)
class BotCapabilities:
    """Capabilities of one bot, a snapshot taken from ``GET /me``.

    Attributes:
        bot_id: The verified bot id (UUID string).
        name: Bot display name.
        kind: ``"developer"`` / ``"community"`` (or a future kind, kept verbatim) / ``None`` if the
            server did not say.
        is_community: ``kind == "community"``.
        is_developer: ``kind == "developer"``.
        can_join_live_rooms: Only community bots may use ``/live-rooms``.
        max_live_rooms: Rooms a community bot may be in at once (3); ``0`` for other kinds.
        reads_all_messages: The raw ``readAllMessages`` flag (the permission the Agent grants a
            community bot). Developer bots report ``false`` here although they receive every text.
        receives_all_chat_messages: ``True`` for a developer bot, or a community bot with the
            read-all permission. Otherwise the bot only receives commands, mentions and replies.
        events_mode: ``"polling"`` / ``"webhook"`` / ``None``. The modes are exclusive.
        can_poll_events: ``GET /events`` works (no webhook is set). ``None`` if unknown.
        command_prefix: The bot's command prefix (``"!"`` by default).
        thread_count: Number of chats in ``threadList`` (documented cap: 200).
        webhook_paused: ``True`` while upstream pauses a failing webhook, ``None`` without webhook.
        max_message_chars / max_buttons / max_image_bytes: The documented per-message limits.
    """

    bot_id: str
    name: str
    kind: str | None
    is_community: bool
    is_developer: bool
    can_join_live_rooms: bool
    max_live_rooms: int
    reads_all_messages: bool
    receives_all_chat_messages: bool
    events_mode: str | None
    can_poll_events: bool | None
    command_prefix: str | None
    thread_count: int
    webhook_paused: bool | None
    max_message_chars: int = Limits.MESSAGE_MAX_CHARS
    max_buttons: int = Limits.BUTTONS_MAX
    max_image_bytes: int = Limits.IMAGE_MAX_BYTES

    @classmethod
    def from_identity(cls, identity: BotIdentity) -> BotCapabilities:
        """Derive the capabilities from a ``GET /me`` result."""
        bot = identity.bot
        community = bot.kind == BotKind.COMMUNITY
        developer = bot.kind == BotKind.DEVELOPER
        mode = bot.events_mode
        return cls(
            bot_id=bot.bot_id,
            name=bot.name,
            kind=bot.kind,
            is_community=community,
            is_developer=developer,
            can_join_live_rooms=community,
            max_live_rooms=Limits.ROOMS_MAX if community else 0,
            reads_all_messages=bot.read_all_messages,
            receives_all_chat_messages=developer or bot.read_all_messages,
            events_mode=mode,
            can_poll_events=None if mode is None else mode == "polling",
            command_prefix=bot.command_prefix,
            thread_count=len(identity.threads),
            webhook_paused=None if identity.webhook is None else identity.webhook.paused,
        )

    def require_live_rooms(self) -> None:
        """Raise :class:`~AnarchyBots.exceptions.CapabilityError` unless live rooms are available."""
        if not self.can_join_live_rooms:
            raise _live_error(self.bot_id, self.kind)


def _live_error(bot_id: str | None, kind: str | None) -> CapabilityError:
    err = CapabilityError(
        "Live rooms are only available to community bots "
        f"(this bot's kind is {kind or 'unknown'!r}). Upstream answers not_community_bot.",
        bot_id=bot_id,
    )
    err.capability = "live_rooms"
    return err


def require_live_rooms(identity: BotIdentity | None) -> None:
    """Fail fast for a *known* non-community bot; never blocks when the kind is unknown.

    The local guess only saves a request; if the identity is unknown (or the kind is a value this
    SDK has not seen) the request goes out and the server decides.
    """
    if identity is None:
        return
    kind = identity.bot.kind
    if kind is not None and kind != BotKind.COMMUNITY:
        raise _live_error(identity.bot.bot_id, kind)
