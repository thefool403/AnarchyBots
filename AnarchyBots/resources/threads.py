"""``bot.threads``: the chats (public chat threads) the bot is in.

Upstream: ``GET /threads/:threadId`` and the ``threadList`` of ``GET /me``
(https://api.anarchyapps.org/developers/bots#lectura). A bot cannot list members or read history.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from AnarchyBots.resources import _ops
from AnarchyBots.resources.base import AsyncResource, SyncResource

if TYPE_CHECKING:
    from AnarchyBots.models import Thread

__all__ = ["AsyncThreadsResource", "ThreadsResource"]


class AsyncThreadsResource(AsyncResource):
    """Asynchronous ``bot.threads``."""

    async def get(self, thread_id: str | int) -> Thread:
        """``GET /threads/:threadId``: title, picture, community and ``added_time`` of a chat the bot is in.

        ``added_time`` is ``None`` for a community bot that is there only through the live room.

        Raises:
            ChatNotFoundError: no such chat. NotInChatError: the bot is not in it.
        """
        return await self._run(_ops.one(_ops.get_thread_op(self._ctx, thread_id)))

    async def list(self, *, refresh: bool = False) -> list[Thread]:
        """The chats listed by ``GET /me`` (``threadList``: those that still allow bots, up to 200).

        Uses the identity cached by the last :meth:`~AnarchyBots.AsyncAnarchyClient.me` call; pass
        ``refresh=True`` to call ``GET /me`` again. ``GET /me`` has a per-bot limit (``bot-read``): do not
        refresh in a loop - react to ``thread.added`` / ``thread.removed`` events instead.
        """
        return await self._run(_ops.list_threads_flow(self._ctx, refresh=refresh))


class ThreadsResource(SyncResource):
    """Synchronous ``bot.threads``."""

    def get(self, thread_id: str | int) -> Thread:
        """``GET /threads/:threadId``."""
        return self._run(_ops.one(_ops.get_thread_op(self._ctx, thread_id)))

    def list(self, *, refresh: bool = False) -> list[Thread]:
        """The chats listed by ``GET /me`` (cached unless ``refresh``)."""
        return self._run(_ops.list_threads_flow(self._ctx, refresh=refresh))
