"""Many bots in one process: :class:`BotRegistry` (names + verified identities) and :class:`MultiBotManager`
(supervised per-bot event workers, shared address quota, bounded resources, graceful shutdown).

>>> async with MultiBotManager() as bots:                                   # doctest: +SKIP
...     for name, token in tokens.items():
...         client = bots.create_client(name, token)
...         client.on("message")(lambda event: ...)
...     bots.start_all()
...     await bots.wait_ready()

Each bot is fully isolated (credentials, pool, limiter state, cursor, handlers, commands); an individual failure
never ends another bot. Independent containers per bot need no manager at all: one ``AsyncAnarchyClient`` per
process is the same isolation by construction (see ``docs/distributed-workers.md``).
"""

from __future__ import annotations

from AnarchyBots.multibot.config import ManagerConfig
from AnarchyBots.multibot.errors import (
    DuplicateBotError,
    ManagerFullError,
    MultiBotError,
    UnknownBotError,
)
from AnarchyBots.multibot.manager import MultiBotManager
from AnarchyBots.multibot.registry import BotRegistry, ManagedBot
from AnarchyBots.multibot.status import ManagerStats, WorkerMode, WorkerState, WorkerStatus
from AnarchyBots.multibot.worker import BotWorker, is_terminal_error

__all__ = [
    "BotRegistry",
    "BotWorker",
    "DuplicateBotError",
    "ManagedBot",
    "ManagerConfig",
    "ManagerFullError",
    "ManagerStats",
    "MultiBotError",
    "MultiBotManager",
    "UnknownBotError",
    "WorkerMode",
    "WorkerState",
    "WorkerStatus",
    "is_terminal_error",
]
