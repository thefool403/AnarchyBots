"""Lifecycle of a LiveKit grant.

``POST /live-rooms/:threadId/join`` returns a grant (``url``, ``token``, ``identity``) that is valid for
**60 seconds**. A grant is a credential and is treated as **single-use**:

* its lifetime is measured on the injected *monotonic* clock from the moment it was received;
* it is considered unusable once fewer than ``LiveConfig.grant_safety_margin`` seconds remain;
* :meth:`GrantLease.take` hands the grant out exactly once - a second call, or a call after expiry,
  raises :class:`GrantExpiredError` (fail closed) and the caller must ``join`` again for a new grant;
* it never appears in ``repr``/``str``/logs (the token lives in a ``SecretStr`` on the model).
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from AnarchyBots.constants import Limits
from AnarchyBots.live.errors import GrantExpiredError

if TYPE_CHECKING:
    from AnarchyBots.models.live import LiveGrant
    from AnarchyBots.utils.clock import Clock

__all__ = ["GrantLease"]


@dataclass(slots=True)
class GrantLease:
    """A received :class:`~AnarchyBots.models.live.LiveGrant` plus its usability bookkeeping."""

    grant: LiveGrant = field(repr=False)
    issued_at: float
    """Monotonic time at which the grant was received."""
    margin: float = 10.0
    ttl: float = float(Limits.LIVE_GRANT_TTL_S)
    used: bool = False

    @classmethod
    def issue(
        cls,
        grant: LiveGrant,
        *,
        clock: Clock,
        margin: float = 10.0,
        ttl: float = float(Limits.LIVE_GRANT_TTL_S),
    ) -> GrantLease:
        """Start tracking ``grant`` now."""
        return cls(grant=grant, issued_at=clock.monotonic(), margin=margin, ttl=ttl)

    def remaining(self, clock: Clock) -> float:
        """Seconds until the grant's expiry (negative once expired)."""
        return self.ttl - (clock.monotonic() - self.issued_at)

    def is_usable(self, clock: Clock) -> bool:
        """``True`` if the grant was not used yet and more than ``margin`` seconds remain."""
        return not self.used and self.remaining(clock) > self.margin

    def take(self, clock: Clock) -> LiveGrant:
        """Hand the grant out **once**; raise :class:`GrantExpiredError` if it is unusable."""
        if self.used:
            raise GrantExpiredError("The LiveKit grant was already used; join again for a new one.")
        remaining = self.remaining(clock)
        if remaining <= self.margin:
            raise GrantExpiredError(
                "The LiveKit grant expired before it could be used "
                f"({max(remaining, 0.0):.0f} s left, safety margin {self.margin:.0f} s); "
                "join again for a new one."
            )
        self.used = True
        return self.grant

    def __repr__(self) -> str:
        return f"GrantLease(used={self.used}, ttl={self.ttl:.0f}s, margin={self.margin:.0f}s)"
