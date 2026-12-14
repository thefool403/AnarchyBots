"""Errors of the multi-bot manager (everything else is reported with the SDK's regular exceptions)."""

from __future__ import annotations

from AnarchyBots.exceptions import AnarchyError

__all__ = [
    "DuplicateBotError",
    "ManagerFullError",
    "MultiBotError",
    "UnknownBotError",
]


class MultiBotError(AnarchyError):
    """Base class of the errors raised by :class:`~AnarchyBots.multibot.MultiBotManager`."""


class DuplicateBotError(MultiBotError):
    """A name is already registered, or two registered clients verified to the **same bot id**.

    The second case matters for isolation: two entries would share one bot's event queue, so the manager
    refuses it unless ``ManagerConfig(allow_duplicate_identities=True)`` is set on purpose.
    """


class UnknownBotError(MultiBotError, LookupError):
    """No client is registered under that name (or no *verified* identity matches that bot id)."""


class ManagerFullError(MultiBotError):
    """``ManagerConfig.max_bots`` clients are already registered."""
