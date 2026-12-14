"""Read-only snapshots of the manager and its workers (counters and short redacted error text only)."""

from __future__ import annotations

import enum
from dataclasses import dataclass, field
from typing import Literal

__all__ = ["ManagerStats", "WorkerMode", "WorkerState", "WorkerStatus"]

WorkerMode = Literal["polling", "webhook"]


class WorkerState(enum.StrEnum):
    """Lifecycle of one bot's event worker."""

    CREATED = "created"
    """Registered; no worker started yet."""
    STARTING = "starting"
    """Verifying the bot (``GET /me``) and starting its delivery path."""
    RUNNING = "running"
    """Receiving events (polling worker, or the queue worker fed by webhooks)."""
    STANDBY = "standby"
    """Another process holds this bot's polling lease; waiting to take over (not a failure)."""
    RESTARTING = "restarting"
    """The worker crashed and is backing off before the next attempt."""
    STOPPING = "stopping"
    """A graceful stop is in progress."""
    STOPPED = "stopped"
    """Stopped on request."""
    FAILED = "failed"
    """Terminal: a non-recoverable error (e.g. ``invalid_token``) or the restart budget was exhausted. Only
    this bot is affected."""


@dataclass(frozen=True, slots=True)
class WorkerStatus:
    """A snapshot of one managed bot. Contains no chat content and no credentials."""

    name: str
    state: WorkerState
    bot_id: str | None = None
    """The *verified* bot id (``None`` until the bot was verified with ``GET /me``)."""
    mode: WorkerMode | None = None
    restarts: int = 0
    consecutive_failures: int = 0
    last_error: str | None = None
    """``"<ExceptionType>: <redacted message>"`` of the most recent failure, truncated."""
    last_error_cause: str | None = None
    """The stable ``anarchy:error`` cause when the failure was an API error."""
    handled: int = 0
    """Events fully handled by this bot's dispatcher so far."""
    polls: int = 0
    owned: bool = False
    """Whether the manager created (and will close) the client."""


@dataclass(frozen=True, slots=True)
class ManagerStats:
    """Aggregate view of a manager."""

    bots: int
    max_bots: int
    by_state: dict[str, int] = field(default_factory=dict[str, int])
    workers: tuple[WorkerStatus, ...] = ()
    ip_coordinator: str = ""
    closed: bool = False

    @property
    def running(self) -> int:
        return self.by_state.get(WorkerState.RUNNING.value, 0)

    @property
    def failed(self) -> int:
        return self.by_state.get(WorkerState.FAILED.value, 0)
