"""Per-bot polling queue with the upstream cursor semantics.

Rules implemented (upstream "Receiving events > Polling"):

* without ``after`` you start at the newest event; ``after=0`` is "everything kept";
* an ``after`` ahead of the newest event is ``invalid_cursor``;
* ``missed`` is true when events between your cursor and what is retained were lost (expired after
  24 h or pushed out by the 1000-event cap), and on the first poll after the queue stopped filling;
* the queue only fills while somebody polls: after 24 h without a poll it stops keeping events, and
  the next poll wakes it;
* a deleted message's queued events are *blanked* (skipped, but their cursor positions stay valid).
"""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass
from typing import Any, NamedTuple

from AnarchyBots.testing._spec import QUEUE_MAX_EVENTS, QUEUE_RETENTION_S

__all__ = ["EventPage", "EventQueue", "InvalidCursorError"]


class InvalidCursorError(Exception):
    """``after`` is ahead of the newest event."""


class EventPage(NamedTuple):
    events: list[dict[str, Any]]
    cursor: int
    missed: bool


@dataclass(slots=True)
class _Entry:
    seq: int
    time: float
    event: dict[str, Any] | None  # None = blanked


class EventQueue:
    """One bot's retained events.  Not thread-safe by itself (the world lock guards it)."""

    def __init__(
        self,
        *,
        starts_active: bool = False,
        retention: float = QUEUE_RETENTION_S,
        max_events: int = QUEUE_MAX_EVENTS,
    ) -> None:
        self.active = starts_active
        self.retention = retention
        self.max_events = max_events
        self.last_poll: float | None = None
        self._seq = 0
        self._entries: deque[_Entry] = deque()
        self._lost_through = 0
        self._was_stale = False
        self._missed_pending = False

    # ------------------------------------------------------------------ introspection
    @property
    def newest(self) -> int:
        """Cursor of the newest event ever kept (0 when nothing was kept)."""
        return self._seq

    def retained(self) -> list[dict[str, Any]]:
        """The events currently retained (blanked ones omitted); for assertions in tests."""
        return [e.event for e in self._entries if e.event is not None]

    def __len__(self) -> int:
        return sum(1 for e in self._entries if e.event is not None)

    # ------------------------------------------------------------------ maintenance
    def _refresh(self, now: float) -> None:
        if self.active and self.last_poll is not None and now - self.last_poll > self.retention:
            self.active = False
            self._was_stale = True
        while self._entries and now - self._entries[0].time > self.retention:
            self._lost_through = self._entries.popleft().seq

    def touch(self, now: float) -> None:
        """Called by every poll: wakes a sleeping queue and records the poll time."""
        self._refresh(now)
        if not self.active:
            self.active = True
            if self._was_stale:
                self._missed_pending = True
                self._was_stale = False
        self.last_poll = now

    def push(self, event: dict[str, Any], now: float, *, force: bool = False) -> bool:
        """Keep ``event`` if the queue is filling (or ``force``); returns whether it was kept."""
        self._refresh(now)
        if not (self.active or force):
            return False
        self._seq += 1
        self._entries.append(_Entry(self._seq, now, event))
        while len(self._entries) > self.max_events:
            self._lost_through = self._entries.popleft().seq
        return True

    def blank_message(self, thread_id: str, message_id: str) -> int:
        """Blank queued ``message``/``message.edited`` events of a deleted message; returns how
        many."""
        count = 0
        for entry in self._entries:
            ev = entry.event
            if (
                ev is not None
                and ev.get("type") in ("message", "message.edited")
                and ev.get("threadId") == thread_id
                and ev.get("message", {}).get("messageId") == message_id
            ):
                entry.event = None
                count += 1
        return count

    # ------------------------------------------------------------------ reading
    def read(
        self, after: int | None, limit: int, types: frozenset[str] | None, now: float
    ) -> EventPage:
        """Return one page.  Call :meth:`touch` first."""
        self._refresh(now)
        newest = self._seq
        missed = self._missed_pending
        self._missed_pending = False
        if after is None:
            return EventPage([], newest, missed)
        if after > newest:
            raise InvalidCursorError
        if after < self._lost_through:
            missed = True
        out: list[dict[str, Any]] = []
        last = after
        truncated = False
        for entry in self._entries:
            if entry.seq <= after:
                continue
            ev = entry.event
            if ev is None or (types and ev.get("type") not in types):
                last = entry.seq
                continue
            if len(out) >= limit:
                truncated = True
                break
            out.append(ev)
            last = entry.seq
        return EventPage(out, last if truncated else newest, missed)
