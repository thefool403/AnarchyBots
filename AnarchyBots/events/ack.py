"""Acknowledgement tracking: when is it safe to advance (persist) the polling cursor?

``GET /events`` pages are acknowledged *implicitly* by asking for the next page with
``after=<cursor>``.
Persisting that cursor is the application-level acknowledgement: after a restart the poll continues
from it and nothing before it is repeated. Advancing it too early loses events on a crash; advancing
it
too late repeats events (which :mod:`~AnarchyBots.events.dedup` absorbs). The :class:`AckTracker`
makes the rule explicit and testable:

* Each fetched page opens a *batch* (``cursor`` + one :class:`AckHandle` per event).
* A handle is resolved with :meth:`AckHandle.done` (handled / durably accepted / deliberately
  dropped) or parked with :meth:`AckHandle.hold` (handling failed and the application chose not to
  acknowledge it).
* The **safe cursor** is the cursor of the newest batch such that *it and every older batch* are
  fully resolved: concurrency and out-of-order completion can never advance the cursor past an
  unfinished event.

Nothing here claims exactly-once processing; it implements the bookkeeping of at-least-once
delivery.
"""

# pyright: reportPrivateUsage=false
# (AckHandle and AckTracker are friend classes of this module.)
from __future__ import annotations

import asyncio
import threading
from collections import deque
from typing import TYPE_CHECKING, Final, Literal, Protocol

if TYPE_CHECKING:
    from collections.abc import Callable

__all__ = ["AckHandle", "AckTracker", "Acknowledgement", "EventCompletion"]

_PENDING: Final = "pending"
_DONE: Final = "done"
_HELD: Final = "held"


class Acknowledgement(Protocol):
    """What the dispatcher needs to settle one event: :meth:`done` (handled / dropped on purpose) or
    :meth:`hold` (handling failed under ``failure_policy="hold"``). :class:`AckHandle` and
    :class:`EventCompletion` both satisfy it."""

    def done(self) -> None: ...

    def hold(self) -> None: ...


class _Batch:
    __slots__ = ("cursor", "held", "remaining")

    def __init__(self, cursor: str, count: int) -> None:
        self.cursor = cursor
        self.remaining = count
        self.held = 0

    @property
    def complete(self) -> bool:
        return self.remaining == 0 and self.held == 0


class AckHandle:
    """The acknowledgement token of one event. All methods are idempotent and thread-safe."""

    __slots__ = ("_batch", "_state", "_tracker")

    def __init__(self, tracker: AckTracker, batch: _Batch) -> None:
        self._tracker = tracker
        self._batch = batch
        self._state = _PENDING

    @property
    def state(self) -> str:
        """``"pending"``, ``"done"`` or ``"held"``."""
        return self._state

    def done(self) -> None:
        """Resolve the event (it was handled, durably accepted or deliberately dropped)."""
        self._tracker._resolve(self, _DONE)

    def hold(self) -> None:
        """Park the event as *not* acknowledged: the safe cursor stays before it."""
        self._tracker._resolve(self, _HELD)


class AckTracker:
    """Computes the highest contiguous safe cursor over out-of-order completions.

    Args:
        on_advance: Optional callback invoked (outside the internal lock) with the new safe cursor
            each time it moves. It must be quick and must not raise.
    """

    def __init__(self, on_advance: Callable[[str], None] | None = None) -> None:
        self._batches: deque[_Batch] = deque()
        self._lock = threading.Lock()
        self._safe: str | None = None
        self._taken: str | None = None
        self._on_advance = on_advance
        self._advanced = False

    # ------------------------------------------------------------------ opening
    def open(self, cursor: str, count: int) -> list[AckHandle]:
        """Register one page and return one handle per event (none for an empty page).

        Batches must be opened in the order the pages were fetched. An empty page is complete at
        once
        (its cursor becomes safe as soon as every older batch is resolved).
        """
        if count < 0:
            raise ValueError("count must be >= 0")
        batch = _Batch(cursor, count)
        with self._lock:
            self._batches.append(batch)
            new = self._advance_locked()
        self._notify(new)
        return [AckHandle(self, batch) for _ in range(count)]

    # ------------------------------------------------------------------ resolution
    def _resolve(self, handle: AckHandle, target: str) -> None:
        with self._lock:
            current = handle._state
            if current in (target, _DONE):
                return
            batch = handle._batch
            if current == _PENDING:
                batch.remaining -= 1
            elif current == _HELD:
                batch.held -= 1
            if target == _HELD:
                batch.held += 1
            handle._state = target
            new = self._advance_locked()
        self._notify(new)

    def _advance_locked(self) -> str | None:
        moved: str | None = None
        while self._batches and self._batches[0].complete:
            moved = self._batches.popleft().cursor
        if moved is None or moved == self._safe:
            return None
        self._safe = moved
        self._advanced = True
        return moved

    def _notify(self, cursor: str | None) -> None:
        if cursor is not None and self._on_advance is not None:
            self._on_advance(cursor)

    # ------------------------------------------------------------------ queries
    @property
    def safe_cursor(self) -> str | None:
        """Cursor of the newest fully-resolved prefix of batches (``None`` before the first)."""
        with self._lock:
            return self._safe

    def take_advanced(self) -> str | None:
        """Return the safe cursor if it moved since the previous call, else ``None``."""
        with self._lock:
            if not self._advanced:
                return None
            self._advanced = False
            self._taken = self._safe
            return self._taken

    @property
    def pending_batches(self) -> int:
        """Batches not fully resolved yet (bounded by how many pages are in flight)."""
        with self._lock:
            return len(self._batches)

    @property
    def pending_events(self) -> int:
        """Events not resolved yet (held events count as unresolved)."""
        with self._lock:
            return sum(b.remaining + b.held for b in self._batches)


class EventCompletion:
    """The acknowledgement of **one** event that can be awaited: for events that come from your own durable
    source (a Redis stream, a database outbox ...) and must be acknowledged *there* only after handling.

    Pass it to ``bot.feed_event(event, ack=completion)``, then ``await completion.wait()`` (or poll
    :attr:`state`) before acknowledging the source message:

    * ``"done"``: handled, or a duplicate / foreign event that was refused on purpose, or dropped by the
      deliberately lossy ``overflow="drop_oldest"`` policy. Safe to acknowledge.
    * ``"held"``: a handler or middleware failed and the runtime uses ``failure_policy="hold"``. Do **not**
      acknowledge: retry later (the de-duplication mark is forgotten, so feeding the same event again works) or
      move it to a dead-letter list. With the default ``"ack_and_report"`` failures are reported to the error
      hooks and the event settles as ``"done"``.

    A cancelled handler (shutdown) never settles: the completion stays ``"pending"`` and the source message
    stays unacknowledged, i.e. it is re-delivered after a restart (at-least-once). The first settlement wins;
    later calls are ignored. Use one completion per event, on the event loop that runs the dispatcher.
    """

    __slots__ = ("_settled", "_state")

    def __init__(self) -> None:
        self._state: Literal["pending", "done", "held"] = "pending"
        self._settled = asyncio.Event()

    @property
    def state(self) -> Literal["pending", "done", "held"]:
        """``"pending"`` until the dispatcher settles the event."""
        return self._state

    def done(self) -> None:
        """Settle as handled (called by the dispatcher; idempotent, first settlement wins)."""
        self._settle("done")

    def hold(self) -> None:
        """Settle as failed-and-held (called by the dispatcher; idempotent, first settlement wins)."""
        self._settle("held")

    def _settle(self, state: Literal["done", "held"]) -> None:
        if self._state == "pending":
            self._state = state
            self._settled.set()

    async def wait(self) -> Literal["done", "held"]:
        """Wait until the event is settled and return how."""
        await self._settled.wait()
        return self._state  # type: ignore[return-value]  # never "pending" once the event is set
