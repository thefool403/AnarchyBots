"""Settings of the multi-bot manager (all defaults are documented in ``docs/multi-bot.md``)."""

from __future__ import annotations

import math
from dataclasses import dataclass

from AnarchyBots.exceptions import ConfigurationError

__all__ = ["ManagerConfig"]


@dataclass(frozen=True, slots=True)
class ManagerConfig:
    """Bounds and restart policy of a :class:`~AnarchyBots.multibot.MultiBotManager`.

    Attributes:
        max_bots: Most clients one manager registers (bounded resource usage).
        startup_concurrency: Most simultaneous start-up ``GET /me`` calls (each bot is verified once at
            start; the limit keeps a 500-bot start from hammering the shared address quota).
        restart_initial_delay / restart_max_delay / restart_multiplier: Exponential back-off between restarts
            of a crashed worker (seconds).
        restart_jitter: Fraction (0-1) of random spread applied to every delay so crashed workers do not
            restart in lock-step.
        max_restarts: Consecutive unhealthy restarts before the worker is declared ``FAILED`` (circuit open;
            ``0`` = never restart).
        healthy_after: A worker that stayed up this long (seconds) resets the restart counter and back-off.
        standby_retry: Seconds a *standby* worker (another process holds the bot's polling lease) waits between
            attempts to take over. Standby is not a failure and is never counted against ``max_restarts``.
        shutdown_timeout: Default overall deadline of :meth:`~AnarchyBots.multibot.MultiBotManager.shutdown`.
        lease / lease_ttl: Take a cross-process polling lease in the client's storage so two managers sharing
            one storage never poll the same bot at once (the second waits as a hot standby).
        allow_duplicate_identities: Allow two registered clients that verify to the same bot id (default off:
            they would split one bot's queue between them).
        require_shared_ip: Refuse clients (``add``) whose limiter does not use the manager's shared
            ``IPCoordinator`` (default: log a warning; ``create_client`` always shares it).
    """

    max_bots: int = 1000
    startup_concurrency: int = 16
    restart_initial_delay: float = 1.0
    restart_max_delay: float = 60.0
    restart_multiplier: float = 2.0
    restart_jitter: float = 0.25
    max_restarts: int = 5
    healthy_after: float = 60.0
    standby_retry: float = 5.0
    shutdown_timeout: float = 30.0
    lease: bool = True
    lease_ttl: float = 60.0
    allow_duplicate_identities: bool = False
    require_shared_ip: bool = False

    def __post_init__(self) -> None:
        checks: dict[str, bool] = {
            "max_bots must be >= 1": self.max_bots >= 1,
            "startup_concurrency must be >= 1": self.startup_concurrency >= 1,
            "restart_initial_delay must be > 0": _positive(self.restart_initial_delay),
            "restart_max_delay must be >= restart_initial_delay": _finite(self.restart_max_delay)
            and self.restart_max_delay >= self.restart_initial_delay,
            "restart_multiplier must be >= 1": _finite(self.restart_multiplier)
            and self.restart_multiplier >= 1.0,
            "restart_jitter must be within [0, 1]": _finite(self.restart_jitter)
            and 0.0 <= self.restart_jitter <= 1.0,
            "max_restarts must be >= 0": self.max_restarts >= 0,
            "healthy_after must be > 0": _positive(self.healthy_after),
            "standby_retry must be > 0": _positive(self.standby_retry),
            "shutdown_timeout must be >= 0": _finite(self.shutdown_timeout)
            and self.shutdown_timeout >= 0,
            "lease_ttl must be > 0": _positive(self.lease_ttl),
        }
        for message, ok in checks.items():
            if not ok:
                raise ConfigurationError(f"ManagerConfig: {message}")


def _finite(value: float) -> bool:
    return not (math.isnan(value) or math.isinf(value))


def _positive(value: float) -> bool:
    return _finite(value) and value > 0
