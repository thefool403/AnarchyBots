"""Where a poller (or webhook receiver) hands events to: the :class:`EventSink` protocol.

* :class:`~AnarchyBots.events.dispatcher.EventDispatcher` is an in-memory sink (``durable =
  False``).
* :class:`QueueSink` writes verified events to a durable
  :class:`~AnarchyBots.storage.protocols.EventQueue`
  (``durable = True``): an event is *accepted* only when ``put`` returned, and ``put`` raises on
  failure —
  so the cursor / the HTTP 2xx is never advanced for an event that was not stored.

The ``ack`` handle passed to ``submit`` must be resolved (``ack.done()``) by the sink when the event
is
finished or durably accepted; a sink that never resolves it would stall cursor persistence.
"""

from __future__ import annotations

import json
from typing import TYPE_CHECKING, ClassVar, Literal, Protocol, runtime_checkable

if TYPE_CHECKING:
    from AnarchyBots.events.ack import AckHandle
    from AnarchyBots.events.types import Event
    from AnarchyBots.storage.protocols import EventQueue

__all__ = ["EventSink", "QueueSink"]


@runtime_checkable
class EventSink(Protocol):
    """Accepts parsed events. ``durable`` says whether *accepted* survives a process crash."""

    durable: ClassVar[bool]

    async def submit(self, event: Event, *, ack: AckHandle | None = None) -> str:
        """Accept one event or raise. Resolve ``ack`` when it is finished/durably accepted."""
        ...


class QueueSink:
    """A durable sink: serialises the event body to JSON and ``put``s it in an ``EventQueue``.

    Namespaced by the **verified** ``bot_id`` given at construction; an event addressed to another
    bot is
    refused (never stored under the wrong namespace).
    """

    durable: ClassVar[bool] = True

    def __init__(self, queue: EventQueue, bot_id: str) -> None:
        self._queue = queue
        self._bot_id = bot_id

    async def submit(
        self, event: Event, *, ack: AckHandle | None = None
    ) -> Literal["accepted", "foreign"]:
        """Durably enqueue ``event``. Raises whatever the queue raises (never swallowed)."""
        if event.bot_id and event.bot_id != self._bot_id:
            if ack is not None:
                ack.done()
            return "foreign"
        payload = json.dumps(event.to_wire(), ensure_ascii=False, separators=(",", ":"))
        await self._queue.put(self._bot_id, payload)
        if ack is not None:
            ack.done()
        return "accepted"
