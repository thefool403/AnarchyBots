"""Chats (threads) the bot is in."""

from __future__ import annotations

# ruff: noqa: TC001
# (pydantic resolves field annotations at runtime, so these imports must stay at module level.)
from AnarchyBots.models._base import ResponseModel
from AnarchyBots.models._types import IdStr, UtcDatetime

__all__ = ["Thread"]


class Thread(ResponseModel):
    """A chat: an item of ``GET /me`` ``threadList`` or the ``thread`` of
    ``GET /threads/:threadId``.

    ``thread_id`` is a *string of digits* (never converted to ``int``). ``added_time`` is ``None``
    when a community bot is in the chat only through the live room. ``ndc_id`` is the community
    number.
    """

    thread_id: IdStr
    ndc_id: int | None = None
    title: str | None = None
    icon: str | None = None
    added_time: UtcDatetime | None = None
