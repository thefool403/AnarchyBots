"""``BotRegistry``: names and **verified** identities of the clients one process serves.

The registry is a plain index with no I/O and no workers (``MultiBotManager`` adds those). Its one rule:
a bot is looked up by the id the *server* reported for its token (``GET /me``), never by an id the caller
claims - ``get_by_bot_id`` knows only bots that were verified through :meth:`bind_identity`.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Final

from AnarchyBots.multibot.errors import DuplicateBotError, ManagerFullError, UnknownBotError

if TYPE_CHECKING:
    from collections.abc import Iterator

    from AnarchyBots.async_client import AsyncAnarchyClient
    from AnarchyBots.models import BotIdentity
    from AnarchyBots.multibot.worker import BotWorker

__all__ = ["BotRegistry", "ManagedBot"]

_NAME_RE: Final = re.compile(r"^[A-Za-z0-9][A-Za-z0-9 _.:@/+-]{0,127}$")


@dataclass(eq=False)
class ManagedBot:
    """One registered client. ``bot_id`` / ``identity`` stay ``None`` until the bot was verified."""

    name: str
    client: AsyncAnarchyClient
    owned: bool = False
    bot_id: str | None = None
    identity: BotIdentity | None = None
    worker: BotWorker | None = None
    routes: list[str] = field(default_factory=list[str])

    def __repr__(self) -> str:  # never include the client (credentials live there)
        return f"ManagedBot(name={self.name!r}, bot_id={self.bot_id!r}, owned={self.owned})"


class BotRegistry:
    """Registers clients under unique names and indexes them by verified bot id.

    Args:
        max_bots: Capacity (``ManagerFullError`` beyond it).
        allow_duplicate_identities: Let two names verify to the same bot id (default: refuse).
    """

    def __init__(self, *, max_bots: int = 1000, allow_duplicate_identities: bool = False) -> None:
        if max_bots < 1:
            raise ValueError("max_bots must be >= 1")
        self._max_bots = max_bots
        self._allow_duplicates = allow_duplicate_identities
        self._entries: dict[str, ManagedBot] = {}
        self._by_bot_id: dict[str, list[str]] = {}

    # ------------------------------------------------------------------ registration
    def add(self, name: str, client: AsyncAnarchyClient, *, owned: bool = False) -> ManagedBot:
        """Register ``client`` under ``name`` (unique, 1-128 safe characters).

        Raises:
            DuplicateBotError: the name is taken.
            ManagerFullError: ``max_bots`` entries exist.
            ValueError: the name is empty or contains unsafe characters.
        """
        self._check_name(name)
        if name in self._entries:
            raise DuplicateBotError(f"a bot named {name!r} is already registered")
        if len(self._entries) >= self._max_bots:
            raise ManagerFullError(f"the registry already holds {self._max_bots} bots")
        entry = ManagedBot(name=name, client=client, owned=owned)
        self._entries[name] = entry
        return entry

    @staticmethod
    def _check_name(name: str) -> None:
        if type(name) is not str or not _NAME_RE.fullmatch(name):
            raise ValueError(
                "a bot name must be 1-128 characters of letters, digits, space and _ . : @ / + -"
            )

    def bind_identity(self, name: str, identity: BotIdentity) -> ManagedBot:
        """Record the identity the server reported for ``name`` (call after ``GET /me``).

        Raises:
            DuplicateBotError: another name already verified to the same bot id (unless allowed).
        """
        entry = self.entry(name)
        bot_id = identity.bot.bot_id
        holders = [n for n in self._by_bot_id.get(bot_id, []) if n != name]
        if holders and not self._allow_duplicates:
            raise DuplicateBotError(
                f"{name!r} verified to the same bot as {holders[0]!r}: one bot must not be served by two "
                "entries (set allow_duplicate_identities=True to override)"
            )
        if entry.bot_id is not None and entry.bot_id != bot_id:
            self._forget_id(name, entry.bot_id)
        entry.bot_id = bot_id
        entry.identity = identity
        names = self._by_bot_id.setdefault(bot_id, [])
        if name not in names:
            names.append(name)
        return entry

    def unregister(self, name: str) -> ManagedBot:
        """Forget ``name`` and return its entry (the caller stops/closes what it owns)."""
        entry = self.entry(name)
        del self._entries[name]
        if entry.bot_id is not None:
            self._forget_id(name, entry.bot_id)
        return entry

    def _forget_id(self, name: str, bot_id: str) -> None:
        names = self._by_bot_id.get(bot_id)
        if names is None:
            return
        if name in names:
            names.remove(name)
        if not names:
            del self._by_bot_id[bot_id]

    # ------------------------------------------------------------------ lookup
    def entry(self, name: str) -> ManagedBot:
        """The registry entry for ``name`` (``UnknownBotError`` if absent)."""
        try:
            return self._entries[name]
        except KeyError:
            raise UnknownBotError(f"no bot is registered under the name {name!r}") from None

    def get(self, name: str) -> AsyncAnarchyClient:
        """The client registered under ``name``."""
        return self.entry(name).client

    def get_by_bot_id(self, bot_id: str) -> AsyncAnarchyClient | None:
        """The client whose **verified** identity is ``bot_id`` (``None`` if none verified so far)."""
        names = self._by_bot_id.get(bot_id)
        return self._entries[names[0]].client if names else None

    def entries_by_bot_id(self, bot_id: str) -> list[ManagedBot]:
        """Every entry verified to ``bot_id`` (more than one only with ``allow_duplicate_identities``)."""
        return [self._entries[n] for n in self._by_bot_id.get(bot_id, [])]

    @property
    def names(self) -> tuple[str, ...]:
        return tuple(self._entries)

    def clients(self) -> tuple[AsyncAnarchyClient, ...]:
        return tuple(e.client for e in self._entries.values())

    def __len__(self) -> int:
        return len(self._entries)

    def __contains__(self, name: object) -> bool:
        return name in self._entries

    def __iter__(self) -> Iterator[ManagedBot]:
        return iter(tuple(self._entries.values()))

    def __repr__(self) -> str:
        return f"{type(self).__name__}(bots={len(self._entries)}, max_bots={self._max_bots})"
