"""Cooldowns: per-user, per-chat or per-bot rate limits for commands, with bounded memory.

A :class:`Cooldown` is an immutable rule (``rate`` uses per ``per`` seconds in a ``scope``). The
:class:`CooldownTracker` owns the state of one app: a sliding window of use timestamps per
``(command, scope, key)`` held in an LRU-bounded table (``max_keys``), so a flood of distinct users can
never make memory grow without limit - the oldest entries (almost always already expired) are evicted
first. Time comes from an injected :class:`~AnarchyBots.utils.clock.Clock` (monotonic), so tests are
deterministic.

These cooldowns are an application courtesy against spam. They do **not** replace the platform's
rate limits, which the SDK's rate limiter already enforces for the bot as a whole.
"""

from __future__ import annotations

from collections import OrderedDict, deque
from collections.abc import Iterable
from dataclasses import dataclass
from typing import Any, Final, Literal, cast

from AnarchyBots.commands.errors import CommandRegistrationError, CooldownError
from AnarchyBots.utils.clock import Clock, SystemClock

__all__ = ["Cooldown", "CooldownScope", "CooldownTracker", "as_cooldowns"]

CooldownScope = Literal["user", "chat", "bot"]
_SCOPES: Final = ("user", "chat", "bot")
_MAX_RATE: Final = 1000
_MAX_PER: Final = 7 * 24 * 3600.0


@dataclass(frozen=True, slots=True)
class Cooldown:
    """``rate`` uses allowed per ``per`` seconds, counted separately for every ``scope`` key.

    ``scope="user"`` keys on the author's account id, ``"chat"`` on the chat id and ``"bot"`` shares
    one bucket for the whole command.
    """

    rate: int = 1
    per: float = 5.0
    scope: CooldownScope = "user"

    def __post_init__(self) -> None:
        rate = cast("object", self.rate)
        per = cast("object", self.per)
        if isinstance(rate, bool) or not isinstance(rate, int) or not (1 <= rate <= _MAX_RATE):
            raise CommandRegistrationError(f"cooldown rate must be an integer 1..{_MAX_RATE}")
        if isinstance(per, bool) or not isinstance(per, (int, float)) or not (0 < per <= _MAX_PER):
            raise CommandRegistrationError("cooldown 'per' must be a number of seconds > 0")
        if self.scope not in _SCOPES:
            raise CommandRegistrationError(f"cooldown scope must be one of {_SCOPES}")


def as_cooldowns(spec: object) -> tuple[Cooldown, ...]:
    """Normalize ``None`` / :class:`Cooldown` / ``(rate, per)`` / an iterable of those."""
    if spec is None:
        return ()
    if isinstance(spec, Cooldown):
        return (spec,)
    if isinstance(spec, tuple):
        parts = cast("tuple[Any, ...]", spec)  # type: ignore[redundant-cast]  # (pyright needs it)
        if len(parts) in (2, 3) and isinstance(parts[0], int):
            return (Cooldown(*parts),)
    if isinstance(spec, Iterable) and not isinstance(spec, (str, bytes)):
        out: list[Cooldown] = []
        for item in cast("Iterable[object]", spec):
            out.extend(as_cooldowns(item))
        return tuple(out)
    raise CommandRegistrationError(f"cannot interpret {spec!r} as a cooldown")


class CooldownTracker:
    """Sliding-window use counters, bounded by ``max_keys`` (LRU eviction).

    Not thread-safe by design: the command framework runs on one event loop. Use one tracker per app.
    """

    def __init__(self, *, max_keys: int = 10_000, clock: Clock | None = None) -> None:
        if max_keys < 1:
            raise ValueError("max_keys must be >= 1")
        self._max_keys = max_keys
        self._clock: Clock = clock if clock is not None else SystemClock()
        self._windows: OrderedDict[tuple[str, str, str], deque[float]] = OrderedDict()

    def __len__(self) -> int:
        return len(self._windows)

    def _prune(self, window: deque[float], now: float, per: float) -> None:
        while window and now - window[0] >= per:
            window.popleft()

    def remaining(self, cooldown: Cooldown, command: str, key: str) -> float:
        """Seconds until one more use is allowed (``0.0`` = allowed now). Does not consume."""
        window = self._windows.get((command, cooldown.scope, key))
        if window is None:
            return 0.0
        now = self._clock.monotonic()
        self._prune(window, now, cooldown.per)
        if len(window) < cooldown.rate:
            return 0.0
        return max(0.0, window[0] + cooldown.per - now)

    def check(self, cooldowns: Iterable[tuple[Cooldown, str]], command: str) -> None:
        """Raise :class:`CooldownError` if any ``(cooldown, key)`` is exhausted. Consumes nothing."""
        worst: tuple[float, Cooldown] | None = None
        for cooldown, key in cooldowns:
            wait = self.remaining(cooldown, command, key)
            if wait > 0 and (worst is None or wait > worst[0]):
                worst = (wait, cooldown)
        if worst is not None:
            raise CooldownError(retry_after=worst[0], scope=worst[1].scope)

    def consume(self, cooldowns: Iterable[tuple[Cooldown, str]], command: str) -> None:
        """Record one use against every ``(cooldown, key)`` (call :meth:`check` first)."""
        now = self._clock.monotonic()
        for cooldown, key in cooldowns:
            slot = (command, cooldown.scope, key)
            window: deque[float] | None = self._windows.get(slot)
            if window is None:
                window = deque[float](maxlen=cooldown.rate)
                self._windows[slot] = window
                self._evict()
            else:
                self._windows.move_to_end(slot)
                self._prune(window, now, cooldown.per)
            window.append(now)

    def acquire(self, cooldowns: Iterable[tuple[Cooldown, str]], command: str) -> None:
        """Check **and** consume atomically (all or nothing)."""
        items = tuple(cooldowns)
        self.check(items, command)
        self.consume(items, command)

    def reset(self, command: str | None = None) -> None:
        """Forget all state (or only ``command``'s)."""
        if command is None:
            self._windows.clear()
            return
        for slot in [s for s in self._windows if s[0] == command]:
            del self._windows[slot]

    def _evict(self) -> None:
        while len(self._windows) > self._max_keys:
            self._windows.popitem(last=False)
