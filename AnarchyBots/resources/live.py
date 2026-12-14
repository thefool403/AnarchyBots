"""``bot.live``: REST access to the community's live voice/video rooms (**community bots only**).

Upstream: https://api.anarchyapps.org/developers/bots#comunidad. These three calls only *discover* rooms and obtain
or release a LiveKit grant; connecting and publishing audio is done by :mod:`AnarchyBots.live` (optional extra
``AnarchyBots[live]``). A developer bot gets ``NotCommunityBotError`` (the SDK refuses *before* sending when
the cached identity already proves the bot is a developer bot).

The grant returned by :meth:`join` is a credential valid for **60 seconds** from receipt: connect immediately,
never log it, never reuse an expired one (request a new one). If the host removes the bot (``room.kicked``) it
cannot return to that room for 30 minutes (``RoomKickedError``); at most 3 rooms at a time.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from AnarchyBots.resources import _ops
from AnarchyBots.resources.base import AsyncResource, SyncResource

if TYPE_CHECKING:
    from AnarchyBots.models import LiveGrant, LiveRoom

__all__ = ["AsyncLiveResource", "LiveResource"]


class AsyncLiveResource(AsyncResource):
    """Asynchronous ``bot.live``."""

    async def list_rooms(self) -> list[LiveRoom]:
        """``GET /live-rooms``: the live voice and video rooms of the bot's community."""
        return await self._run(_ops.one(_ops.live_rooms_op(self._ctx)))

    async def join(self, thread_id: str | int) -> LiveGrant:
        """``POST /live-rooms/:threadId/join``: a LiveKit grant (url, token, identity) valid for 60 s.

        The bot enters unable to publish; Anarchy enables it within seconds and a ``room.ready`` event arrives -
        publish audio only after that.

        Raises:
            CapabilityError: a developer bot cannot join rooms (``NotCommunityBotError`` when the
                server says so).
            RoomNotFoundError: the room is not live or not of your community.
            RoomKickedError: the host removed the bot; wait for the 30-minute cooldown.
            TooManyRoomsError: the bot is already in 3 rooms.
            LiveUnavailableError: live audio is temporarily unavailable.
        """
        return await self._run(_ops.live_join_flow(self._ctx, thread_id))

    async def leave(self, thread_id: str | int) -> None:
        """``POST /live-rooms/:threadId/leave``."""
        await self._run(_ops.live_leave_flow(self._ctx, thread_id))


class LiveResource(SyncResource):
    """Synchronous ``bot.live``."""

    def list_rooms(self) -> list[LiveRoom]:
        """``GET /live-rooms``: the live voice and video rooms of the bot's community."""
        return self._run(_ops.one(_ops.live_rooms_op(self._ctx)))

    def join(self, thread_id: str | int) -> LiveGrant:
        """``POST /live-rooms/:threadId/join``: a LiveKit grant valid for 60 s (a credential: never log it)."""
        return self._run(_ops.live_join_flow(self._ctx, thread_id))

    def leave(self, thread_id: str | int) -> None:
        """``POST /live-rooms/:threadId/leave``."""
        self._run(_ops.live_leave_flow(self._ctx, thread_id))
