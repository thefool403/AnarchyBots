"""The server-parsed command of a ``message`` event."""

from __future__ import annotations

from AnarchyBots.models._base import ResponseModel

__all__ = ["CommandInfo"]


class CommandInfo(ResponseModel):
    """``command`` of a ``message`` event, already split with the bot's own prefix (``!play lofi``).

    ``name`` is the command without the prefix, ``args`` the whitespace-split arguments, ``text``
    everything after the name.
    """

    name: str
    args: tuple[str, ...] = ()
    text: str = ""
