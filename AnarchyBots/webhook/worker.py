"""Consume the durable webhook queue and run handlers *outside* the HTTP response path.

The receiver (:mod:`AnarchyBots.webhook.receiver`) only verifies and stores events. A
:class:`WebhookWorker` leases batches from the :class:`~AnarchyBots.storage.protocols.EventQueue`,
parses the verified JSON and submits each event to an
:class:`~AnarchyBots.events.sinks.EventSink` (normally an
:class:`~AnarchyBots.events.dispatcher.EventDispatcher`, which provides bounded memory, per-thread
ordering, de-duplication and isolated handler failures).

Delivery is **at-least-once** and never claimed otherwise:

* a queue item is ``ack``-ed only after the sink resolved its :class:`~AnarchyBots.events.ack.AckHandle`
  (handled, or deliberately dropped by the dispatcher's failure policy);
* an item whose handling is *held* (dispatcher ``failure_policy="hold"``), or whose worker died, is
  not acked: it becomes visible again after ``visibility_timeout`` and is retried;
* an item that cannot be parsed ("poison") is acked and reported, never retried forever;
* the dispatcher de-duplicates on ``eventId``, so redeliveries are harmless.

The loop never spins: an empty queue backs off (``idle_min`` .. ``idle_max``), errors back off
exponentially, and fetching stops while ``max_in_flight`` items are being handled.
"""

from __future__ import annotations

import asyncio
import collections
import contextlib
import logging
from dataclasses import dataclass
from typing import TYPE_CHECKING, Final, cast

from AnarchyBots.events.ack import AckTracker
from AnarchyBots.events.types import parse_event
from AnarchyBots.exceptions import ConfigurationError, ProtocolError
from AnarchyBots.observability.logging import get_logger
from AnarchyBots.utils.clock import Clock, SystemClock
from AnarchyBots.utils.json import loads_limited
from AnarchyBots.webhook._log import emit as log_kv
from AnarchyBots.webhook.verify import MAX_JSON_DEPTH

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable
    from types import TracebackType

    from AnarchyBots.events.sinks import EventSink
    from AnarchyBots.storage.protocols import EventQueue, QueuedEvent

__all__ = ["WebhookWorker", "WorkerStats"]

_MAX_ITEM_BYTES: Final = 1_048_576


@dataclass(frozen=True, slots=True)
class WorkerStats:
    """Counters of one worker (monotonic since creation)."""

    fetched: int
    submitted: int
    acked: int
    poison: int
    errors: int
    in_flight: int


class WebhookWorker:
    """Drains one bot's :class:`EventQueue` into an :class:`EventSink`.

    Args:
        queue: The durable queue the receiver writes to.
        bot_id: The verified bot id (queue namespace). One worker per bot.
        sink: Where events go. Its ``submit(event, ack=...)`` must resolve the ack handle when the
            event is finished; :class:`EventDispatcher` does.
        batch_size: Items leased per ``get``.
        visibility_timeout: Seconds an item stays hidden while being handled before it is
            redelivered. Choose it larger than your slowest handler.
        max_in_flight: Cap of items being handled at once (default ``2 x batch_size``).
        idle_min / idle_max: Backoff bounds (seconds) when the queue is empty.
        error_backoff_initial / error_backoff_max: Backoff bounds after a queue/sink error.
        clock: Injected clock.
        logger: Logger. Event content is never logged.
        on_poison: Called with the ``QueuedEvent`` that could not be parsed (e.g. to copy it to a
            dead-letter store). Exceptions are logged and swallowed.
    """

    def __init__(
        self,
        queue: EventQueue,
        bot_id: str,
        sink: EventSink,
        *,
        batch_size: int = 10,
        visibility_timeout: float = 30.0,
        max_in_flight: int | None = None,
        idle_min: float = 0.1,
        idle_max: float = 2.0,
        error_backoff_initial: float = 1.0,
        error_backoff_max: float = 30.0,
        clock: Clock | None = None,
        logger: logging.Logger | None = None,
        on_poison: Callable[[QueuedEvent], None] | None = None,
    ) -> None:
        if not bot_id:
            raise ConfigurationError("bot_id is required: a worker serves exactly one bot.")
        if batch_size < 1 or visibility_timeout <= 0:
            raise ConfigurationError("batch_size must be >= 1 and visibility_timeout > 0.")
        if not 0 < idle_min <= idle_max or not 0 < error_backoff_initial <= error_backoff_max:
            raise ConfigurationError("backoff bounds must satisfy 0 < min <= max.")
        self._queue = queue
        self.bot_id = bot_id
        self._sink = sink
        self._batch = batch_size
        self._visibility = visibility_timeout
        self._max_in_flight = max_in_flight if max_in_flight is not None else 2 * batch_size
        if self._max_in_flight < 1:
            raise ConfigurationError("max_in_flight must be >= 1.")
        self._idle_min, self._idle_max = idle_min, idle_max
        self._err_initial, self._err_max = error_backoff_initial, error_backoff_max
        self._clock: Clock = clock if clock is not None else SystemClock()
        self._log = logger if logger is not None else get_logger("webhook")
        self._on_poison = on_poison

        self._inflight: set[str] = set()
        self._to_ack: collections.deque[str] = collections.deque()
        self._stop_requested = False
        self._task: asyncio.Task[None] | None = None
        self._counters = {"fetched": 0, "submitted": 0, "acked": 0, "poison": 0, "errors": 0}

    def __repr__(self) -> str:
        return f"WebhookWorker(bot_id={self.bot_id!r}, in_flight={len(self._inflight)})"

    # ------------------------------------------------------------------ stats
    @property
    def stats(self) -> WorkerStats:
        """A snapshot of the worker counters."""
        return WorkerStats(in_flight=len(self._inflight), **self._counters)

    @property
    def running(self) -> bool:
        """Whether the background loop task is alive."""
        return self._task is not None and not self._task.done()

    # ------------------------------------------------------------------ single steps
    async def run_once(self) -> int:
        """Flush completed acks, lease one batch and submit it. Returns the items leased.

        Handy for tests and for cron-style consumers; :meth:`start` loops over it.
        """
        await self._flush_acks()
        capacity = self._max_in_flight - len(self._inflight)
        if capacity <= 0:
            return 0
        items = await self._queue.get(
            self.bot_id, limit=min(self._batch, capacity), visibility_timeout=self._visibility
        )
        self._counters["fetched"] += len(items)
        for item in items:
            await self._handle_item(item)
        return len(items)

    async def _handle_item(self, item: QueuedEvent) -> None:
        if item.receipt in self._inflight:
            return  # visibility expired while still being handled: do not submit twice
        if item.bot_id != self.bot_id:  # a queue must never hand out another bot's item
            log_kv(self._log, logging.ERROR, "webhook.worker.foreign_item", bot_id=self.bot_id)
            await self._queue.nack(self.bot_id, [item.receipt])
            return
        try:
            payload = loads_limited(
                item.payload, max_bytes=_MAX_ITEM_BYTES, max_depth=MAX_JSON_DEPTH
            )
            event = parse_event(payload)
        except ProtocolError:
            await self._poison(item)
            return
        tracker = AckTracker(on_advance=self._ack_callback(item.receipt))
        (handle,) = tracker.open(item.receipt, 1)
        self._inflight.add(item.receipt)
        try:
            await self._sink.submit(event, ack=handle)
        except BaseException:
            self._inflight.discard(item.receipt)
            with contextlib.suppress(Exception):
                await self._queue.nack(self.bot_id, [item.receipt])
            raise
        self._counters["submitted"] += 1

    def _ack_callback(self, receipt: str) -> Callable[[str], None]:
        """A callback that queues ``receipt`` for acknowledgement once its handle resolves."""

        def on_advance(_cursor: str) -> None:
            self._to_ack.append(receipt)

        return on_advance

    async def _poison(self, item: QueuedEvent) -> None:
        self._counters["poison"] += 1
        log_kv(self._log, logging.ERROR, "webhook.worker.poison_item", bot_id=self.bot_id)
        if self._on_poison is not None:
            try:
                self._on_poison(item)
            except Exception:
                self._log.exception("webhook worker on_poison hook failed")
        await self._queue.ack(self.bot_id, [item.receipt])

    async def _flush_acks(self) -> None:
        if not self._to_ack:
            return
        receipts: list[str] = []
        while self._to_ack:
            receipts.append(self._to_ack.popleft())
        try:
            await self._queue.ack(self.bot_id, receipts)
        except BaseException:
            self._to_ack.extendleft(reversed(receipts))  # keep them for the next attempt
            raise
        self._counters["acked"] += len(receipts)
        self._inflight.difference_update(receipts)

    # ------------------------------------------------------------------ loop
    async def _loop(self) -> None:
        idle = self._idle_min
        backoff = self._err_initial
        while not self._stop_requested:
            try:
                fetched = await self.run_once()
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                self._counters["errors"] += 1
                log_kv(
                    self._log,
                    logging.ERROR,
                    "webhook.worker.error",
                    bot_id=self.bot_id,
                    error=type(exc).__name__,
                    retry_in=backoff,
                )
                await self._clock.sleep(backoff)
                backoff = min(backoff * 2, self._err_max)
                continue
            backoff = self._err_initial
            if fetched == 0:
                await self._clock.sleep(idle)
                idle = min(idle * 2, self._idle_max)
            else:
                idle = self._idle_min

    async def start(self) -> None:
        """Start the background loop (and the sink if it has a ``start()`` that was not run)."""
        if self.running:
            return
        self._stop_requested = False
        starter = getattr(self._sink, "start", None)
        if starter is not None and getattr(self._sink, "state", "running") == "new":
            await cast("Callable[[], Awaitable[None]]", starter)()
        self._task = asyncio.get_running_loop().create_task(
            self._loop(), name=f"webhook-worker-{self.bot_id}"
        )

    async def drain(self, timeout: float | None = 30.0) -> bool:  # noqa: ASYNC109
        """Wait until every submitted item is handled and acked (or ``timeout``).

        Returns ``True`` if nothing is in flight afterwards.
        """
        waiter = getattr(self._sink, "wait_idle", None)
        if waiter is not None:
            await cast("Callable[[float | None], Awaitable[bool]]", waiter)(timeout)
        with contextlib.suppress(Exception):
            await self._flush_acks()
        return not self._inflight

    async def stop(self, timeout: float | None = 30.0) -> None:  # noqa: ASYNC109
        """Stop fetching, let in-flight events finish (up to ``timeout``), flush acks, stop.

        Items still unfinished stay un-acked and are redelivered later (at-least-once).
        """
        self._stop_requested = True
        await self.drain(timeout)
        task, self._task = self._task, None
        if task is not None:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await task
        with contextlib.suppress(Exception):
            await self._flush_acks()

    async def __aenter__(self) -> WebhookWorker:
        await self.start()
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        await self.stop()
