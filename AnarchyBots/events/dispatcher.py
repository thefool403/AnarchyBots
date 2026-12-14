"""Event dispatcher: bounded, ordered-per-thread, failure-isolated handler execution.

Delivery guarantees (read this before building on it)
-----------------------------------------------------
Anarchy delivers events **at least once** (a webhook delivery is retried; a restarted poller may
re-read a page). Nothing in this SDK claims exactly-once delivery or processing. The dispatcher
gives
you the two building blocks to live with that:

1. **De-duplication** on the ``eventId`` of the parsed/verified event body (never a header).
2. **Explicit acknowledgement** via :class:`~AnarchyBots.events.ack.AckHandle`: an event's handle is
   resolved only when the event is *finished* (all handlers returned, or the failure was reported
   and the failure policy says to move on), or when it was durably accepted elsewhere. The
   poller persists the cursor only up to the highest contiguous resolved page, so a crash re-
   delivers
   whatever was in flight (handlers must be idempotent) instead of silently losing it.

Failure policy (``failure_policy``):

``"ack_and_report"`` (default)
    A handler/middleware that raises (or times out) is **reported** (error hooks, log, metrics,
    stats)
    and the event is then acknowledged so one poison event cannot stall the bot. The report is the
    contract: wire an error hook that dead-letters or alerts.
``"hold"``
    The event is *not* acknowledged and is un-marked in the de-duplicator: the cursor will not pass
    it
    in a persisted form, so after a restart it is re-delivered. Use when handlers are idempotent and
    losing an event is worse than re-running it.

Backpressure and bounds
-----------------------
At most ``config.queue_size`` events are queued *plus running* at any time (``overflow`` decides
what
``submit`` does when full: ``"block"`` (default, backpressure), ``"raise"`` or ``"drop_oldest"`` -
the
last one is explicitly lossy and reported). At most ``config.concurrency`` handlers run at once.
With
``config.ordered_per_thread`` events of one chat run strictly one after another (different chats in
parallel); events without a chat share one lane. ``room.*`` events (live-room state) travel on their
**own** per-chat lane, still strictly ordered among themselves: a command handler of that chat that
awaits a room join must not sit in front of the ``room.ready`` it is waiting for.

Everything here is per instance (one dispatcher per bot): there is no module-level state.
"""

# pyright: reportPrivateUsage=false
# (EventDispatcher and EventStream are friend classes of this module.)
from __future__ import annotations

import asyncio
import contextlib
import inspect
import logging
from collections import deque
from collections.abc import Awaitable, Callable, Hashable
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, ClassVar, Final, Literal, TypeVar

from AnarchyBots.config import EventConfig
from AnarchyBots.events.dedup import Deduplicator, EventDeduplicator
from AnarchyBots.events.types import Event, MessageDeletedEvent, UnknownEvent
from AnarchyBots.exceptions import AnarchyError, ClosedClientError
from AnarchyBots.utils.aio import wait_within
from AnarchyBots.utils.clock import Clock, SystemClock

if TYPE_CHECKING:
    from types import TracebackType

    from AnarchyBots.events.ack import Acknowledgement
    from AnarchyBots.events.filters import Filter
    from AnarchyBots.observability.metrics import MetricsRecorder

__all__ = [
    "DispatcherStats",
    "ErrorHook",
    "EventDispatcher",
    "EventError",
    "EventMiddleware",
    "EventQueueFullError",
    "EventStream",
    "FailurePolicy",
    "HandlerRegistration",
    "HandlerTimeoutError",
    "OverflowPolicy",
    "SubmitResult",
]

OverflowPolicy = Literal["block", "raise", "drop_oldest"]
FailurePolicy = Literal["ack_and_report", "hold"]
SubmitResult = Literal["accepted", "duplicate", "foreign"]
ErrorKind = Literal["handler", "middleware", "timeout", "purger", "filter", "malformed", "dropped"]

NextCall = Callable[[Event], Awaitable[None]]
EventMiddleware = Callable[[Event, NextCall], Awaitable[None]]
"""``async def mw(event, call_next)``: ``await call_next(event)`` continues the chain."""
EventHandlerFn = Callable[[Any], Awaitable[None] | None]
ErrorHook = Callable[["EventError"], Awaitable[None] | None]
F = TypeVar("F", bound=Callable[..., Any])

_LOG: Final = logging.getLogger("AnarchyBots.events")


class EventQueueFullError(AnarchyError):
    """``submit`` found the bounded queue full and ``overflow="raise"`` is configured."""


class HandlerTimeoutError(AnarchyError):
    """A handler ran longer than ``EventConfig.handler_timeout`` and was cancelled."""


@dataclass(frozen=True, slots=True)
class EventError:
    """What an error hook receives. Never contains chat content: only ids and the exception."""

    kind: ErrorKind
    event: Event
    exception: BaseException | None = None
    handler: str | None = None


@dataclass(frozen=True, slots=True)
class DispatcherStats:
    """A snapshot of the dispatcher's counters."""

    received: int = 0
    accepted: int = 0
    duplicates: int = 0
    dropped: int = 0
    foreign: int = 0
    handled: int = 0
    failed: int = 0
    timed_out: int = 0
    cancelled: int = 0
    handler_calls: int = 0
    queued: int = 0
    in_flight: int = 0


@dataclass(eq=False)
class HandlerRegistration:
    """A registered handler. Pass it to :meth:`EventDispatcher.remove_handler` to unregister."""

    handler: EventHandlerFn
    types: frozenset[str] | None
    filter: Filter | None
    name: str


@dataclass(slots=True)
class _Item:
    seq: int
    event: Event
    ack: Acknowledgement | None
    lane: Hashable


@dataclass(slots=True)
class _Lane:
    items: deque[_Item]
    task: asyncio.Task[None] | None = None


_END: Final = object()


async def _maybe_await(value: object) -> None:
    if inspect.isawaitable(value):
        await value


class EventStream:
    """``async for event in dispatcher.stream(...)``: consume events as an async iterator.

    An event is acknowledged when the consumer asks for the *next* one (or closes the stream), so
    breaking out of the loop mid-event leaves that event un-acknowledged (at-least-once). Use it as
    an
    async context manager (``async with dispatcher.stream() as events``) so the subscription is
    always
    removed.
    """

    def __init__(self, dispatcher: EventDispatcher, maxsize: int) -> None:
        self._dispatcher = dispatcher
        self._queue: asyncio.Queue[Any] = asyncio.Queue(maxsize=maxsize)
        self._pending: asyncio.Future[None] | None = None
        self._closed = False
        self._registration: HandlerRegistration | None = None

    async def _handle(self, event: Event) -> None:
        if self._closed:
            return
        done: asyncio.Future[None] = asyncio.get_running_loop().create_future()
        await self._queue.put((event, done))
        await done

    def _release_previous(self) -> None:
        if self._pending is not None and not self._pending.done():
            self._pending.set_result(None)
        self._pending = None

    def __aiter__(self) -> EventStream:
        return self

    async def __anext__(self) -> Event:
        self._release_previous()
        if self._closed and self._queue.empty():
            raise StopAsyncIteration
        item = await self._queue.get()
        if item is _END:
            self._queue.put_nowait(_END)
            raise StopAsyncIteration
        event, done = item
        self._pending = done
        return event  # type: ignore[no-any-return]

    def _shutdown(self) -> None:
        """Called by the dispatcher on stop: resolve everything and end the iteration."""
        self._closed = True
        self._release_previous()
        while True:
            try:
                item = self._queue.get_nowait()
            except asyncio.QueueEmpty:
                break
            if item is not _END and not item[1].done():
                item[1].set_result(None)
        self._queue.put_nowait(_END)

    async def aclose(self) -> None:
        """Stop receiving events and release the one currently held."""
        if self._registration is not None:
            self._dispatcher.remove_handler(self._registration)
            self._registration = None
        self._shutdown()

    async def __aenter__(self) -> EventStream:
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        await self.aclose()


class EventDispatcher:
    """Runs registered handlers for submitted events, with bounded memory and isolated failures.

    Args:
        config: Event settings (``queue_size``, ``concurrency``, ``ordered_per_thread``,
            ``handler_timeout``, ``dedup_*``). Defaults to ``EventConfig()``.
        bot_id: The **verified** id of the bot this dispatcher serves. Events whose ``bot_id``
            differs
            are refused (``"foreign"``) so one dispatcher can never process another bot's events.
        clock: Injected clock (tests use ``FakeClock``).
        logger: Logger for diagnostics (no chat content is ever logged).
        metrics: Optional :class:`~AnarchyBots.observability.metrics.MetricsRecorder`.
        deduplicator: Replace the default bounded in-memory one (e.g. a ``StoreDeduplicator``).
        overflow: What ``submit`` does when ``queue_size`` events are pending.
        failure_policy: ``"ack_and_report"`` (default) or ``"hold"``; see the module docstring.
    """

    durable: ClassVar[bool] = False
    """An in-memory queue: an accepted event is lost if the process dies (see ``EventSink``)."""

    def __init__(
        self,
        config: EventConfig | None = None,
        *,
        bot_id: str | None = None,
        clock: Clock | None = None,
        logger: logging.Logger | None = None,
        metrics: MetricsRecorder | None = None,
        deduplicator: Deduplicator | None = None,
        overflow: OverflowPolicy = "block",
        failure_policy: FailurePolicy = "ack_and_report",
    ) -> None:
        self._config = config if config is not None else EventConfig()
        self.bot_id = bot_id
        self._clock: Clock = clock if clock is not None else SystemClock()
        self._log = logger if logger is not None else _LOG
        self._metrics = metrics
        self._dedup: Deduplicator = (
            deduplicator
            if deduplicator is not None
            else EventDeduplicator(
                self._config.dedup_capacity, self._config.dedup_ttl, clock=self._clock
            )
        )
        if overflow not in ("block", "raise", "drop_oldest"):
            raise ValueError(f"unknown overflow policy {overflow!r}")
        if failure_policy not in ("ack_and_report", "hold"):
            raise ValueError(f"unknown failure policy {failure_policy!r}")
        self._overflow: OverflowPolicy = overflow
        self._failure_policy: FailurePolicy = failure_policy

        self._handlers: list[HandlerRegistration] = []
        self._middleware: list[EventMiddleware] = []
        self._error_hooks: list[ErrorHook] = []
        self._purgers: list[Any] = []
        self._streams: set[EventStream] = set()

        self._capacity = asyncio.Semaphore(self._config.queue_size)
        self._concurrency = asyncio.Semaphore(self._config.concurrency)
        self._lanes: dict[Hashable, _Lane] = {}
        self._tasks: set[asyncio.Task[None]] = set()
        self._idle = asyncio.Event()
        self._idle.set()
        self._pending = 0
        self._running_count = 0
        self._seq = 0
        self._state: Literal["new", "running", "stopping", "stopped"] = "new"

        self._counters: dict[str, int] = {
            "received": 0,
            "accepted": 0,
            "duplicates": 0,
            "dropped": 0,
            "foreign": 0,
            "handled": 0,
            "failed": 0,
            "timed_out": 0,
            "cancelled": 0,
            "handler_calls": 0,
        }

    # ------------------------------------------------------------------ registration
    def add_handler(
        self,
        handler: EventHandlerFn,
        *types: str,
        filter: Filter | None = None,  # noqa: A002 - mirrors the public decorator keyword
    ) -> HandlerRegistration:
        """Register ``handler`` (sync or async) for the given event ``types`` (none or ``"*"`` =
        all).

        A handler registered for explicit types never receives a *malformed* known event (see
        :class:`~AnarchyBots.events.types.UnknownEvent`); only catch-all handlers do.
        """
        if any(not t for t in types):
            raise ValueError("event types must be non-empty strings")
        wanted: frozenset[str] | None = None if not types or "*" in types else frozenset(types)
        reg = HandlerRegistration(
            handler=handler,
            types=wanted,
            filter=filter,
            name=getattr(handler, "__qualname__", None) or repr(handler),
        )
        self._handlers.append(reg)
        return reg

    def on(
        self,
        *types: str,
        filter: Filter | None = None,  # noqa: A002
    ) -> Callable[[F], F]:
        """Decorator: ``@dispatcher.on("message", filter=by_command("ping"))``."""

        def decorator(fn: F) -> F:
            self.add_handler(fn, *types, filter=filter)
            return fn

        return decorator

    def remove_handler(self, registration: HandlerRegistration) -> bool:
        """Unregister a handler; returns whether it was registered."""
        try:
            self._handlers.remove(registration)
        except ValueError:
            return False
        return True

    def add_middleware(self, middleware: EventMiddleware) -> None:
        """Append a middleware ``(event, call_next)``; the first added is the outermost."""
        self._middleware.append(middleware)

    def add_error_hook(self, hook: ErrorHook) -> None:
        """Register a callback for every reported failure (handler error, timeout, drop...)."""
        self._error_hooks.append(hook)

    def add_purger(self, purger: Any) -> None:
        """Register a ``MessageContentPurger`` (or ``async (bot_id, thread_id, message_id)``
        callable).

        Called on every ``message.deleted`` *before* handlers, so an application that stored message
        content can delete its copy. Purger errors are reported, never fatal.
        """
        self._purgers.append(purger)

    # ------------------------------------------------------------------ lifecycle
    @property
    def state(self) -> str:
        """``"new"``, ``"running"``, ``"stopping"`` or ``"stopped"``."""
        return self._state

    async def start(self) -> None:
        """Begin accepting events (idempotent; ``submit`` also auto-starts a new dispatcher)."""
        if self._state == "stopped":
            raise ClosedClientError("The event dispatcher was stopped and cannot be restarted")
        if self._state == "new":
            self._state = "running"

    async def stop(self, timeout: float | None = 30.0, *, drain: bool = True) -> None:  # noqa: ASYNC109
        """Stop accepting events, let in-flight work finish (up to ``timeout``), then cancel the
        rest.

        Events that were queued but never started, or cancelled mid-handler, are **not**
        acknowledged
        (they will be re-delivered after a restart: at-least-once). Safe to call repeatedly and safe
        against cancellation: all tasks are cancelled and awaited before it returns or re-raises.
        """
        if self._state in ("stopping", "stopped"):
            return
        self._state = "stopping"
        try:
            if drain and self._pending:
                with contextlib.suppress(TimeoutError):
                    await wait_within(self._idle.wait(), timeout)
        finally:
            await self._cancel_all()
            for stream in list(self._streams):
                stream._shutdown()
            self._streams.clear()
            self._state = "stopped"

    async def aclose(self) -> None:
        """Alias of :meth:`stop` with the default timeout."""
        await self.stop()

    async def __aenter__(self) -> EventDispatcher:
        await self.start()
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        await self.stop()

    async def wait_idle(self, timeout: float | None = None) -> bool:  # noqa: ASYNC109
        """Wait until nothing is queued or running. Returns ``False`` on timeout."""
        try:
            await wait_within(self._idle.wait(), timeout)
        except TimeoutError:
            return False
        return True

    # ------------------------------------------------------------------ introspection
    @property
    def pending(self) -> int:
        """Events queued or running right now (never exceeds ``config.queue_size``)."""
        return self._pending

    def stats(self) -> DispatcherStats:
        """Counters snapshot."""
        queued = sum(len(lane.items) for lane in self._lanes.values())
        return DispatcherStats(
            **self._counters,
            queued=queued,
            in_flight=self._running_count,
        )

    # ------------------------------------------------------------------ submitting
    async def submit(self, event: Event, *, ack: Acknowledgement | None = None) -> SubmitResult:
        """Queue one event for handling.

        Returns ``"accepted"`` (queued), ``"duplicate"`` (same ``eventId`` seen before; ``ack`` is
        resolved) or ``"foreign"`` (the event belongs to another bot; refused and ``ack`` resolved).

        Raises:
            ClosedClientError: the dispatcher is stopping/stopped.
            EventQueueFullError: queue full and ``overflow="raise"``.
        """
        if self._state in ("stopping", "stopped"):
            raise ClosedClientError("The event dispatcher is stopped")
        if self._state == "new":
            self._state = "running"
        self._counters["received"] += 1

        if self.bot_id is not None and event.bot_id and event.bot_id != self.bot_id:
            self._counters["foreign"] += 1
            self._log.warning(
                "refusing an event addressed to a different bot (type=%s)", event.type
            )
            self._emit_outcome(event, "error")
            if ack is not None:
                ack.done()
            return "foreign"

        if await self._dedup.is_duplicate(event.event_id):
            self._counters["duplicates"] += 1
            self._emit_outcome(event, "duplicate")
            if ack is not None:
                ack.done()
            return "duplicate"

        try:
            await self._reserve_slot()
        except BaseException:
            await self._forget_quietly(event.event_id)
            raise
        if self._state != "running":  # stopped while we waited for space
            self._capacity.release()
            await self._forget_quietly(event.event_id)
            raise ClosedClientError("The event dispatcher is stopped")

        self._enqueue(event, ack)
        self._counters["accepted"] += 1
        return "accepted"

    async def process(self, event: Event) -> bool:
        """Run middleware + handlers for ``event`` **inline** (no queue, no ordering). De-
        duplicates.

        Returns ``True`` if it ran cleanly, ``False`` if it was a duplicate/foreign or something was
        reported as failed. Useful for webhook workers that already own their concurrency.
        """
        if self.bot_id is not None and event.bot_id and event.bot_id != self.bot_id:
            self._counters["foreign"] += 1
            return False
        if await self._dedup.is_duplicate(event.event_id):
            self._counters["duplicates"] += 1
            return False
        ok = await self._execute(event)
        if not ok and self._failure_policy == "hold":
            await self._forget_quietly(event.event_id)
        return ok

    def stream(
        self,
        *types: str,
        filter: Filter | None = None,  # noqa: A002
        maxsize: int = 1,
    ) -> EventStream:
        """Create an :class:`EventStream` receiving events matching ``types`` / ``filter``."""
        if self._state in ("stopping", "stopped"):
            raise ClosedClientError("The event dispatcher is stopped")
        stream = EventStream(self, max(1, maxsize))
        stream._registration = self.add_handler(stream._handle, *types, filter=filter)
        self._streams.add(stream)
        return stream

    # ------------------------------------------------------------------ queue internals
    async def _reserve_slot(self) -> None:
        if self._overflow == "block":
            await self._capacity.acquire()
            return
        if not self._capacity.locked():
            await self._capacity.acquire()
            return
        if self._overflow == "raise":
            raise EventQueueFullError(
                f"The event queue is full ({self._config.queue_size} pending events)"
            )
        # drop_oldest: sacrifice the oldest queued (never a running) event, reported loudly.
        if self._drop_oldest_queued():
            await self._capacity.acquire()
            return
        await self._capacity.acquire()  # everything pending is already running: wait for a slot

    def _drop_oldest_queued(self) -> bool:
        oldest: tuple[Hashable, _Item] | None = None
        for key, lane in self._lanes.items():
            if lane.items and (oldest is None or lane.items[0].seq < oldest[1].seq):
                oldest = (key, lane.items[0])
        if oldest is None:
            return False
        key, victim = oldest
        lane = self._lanes[key]
        lane.items.popleft()
        self._counters["dropped"] += 1
        self._emit_outcome(victim.event, "dropped")
        self._log.warning(
            "event queue overflow: dropped the oldest queued event (type=%s)", victim.event.type
        )
        self._schedule_report(EventError("dropped", victim.event))
        if victim.ack is not None:
            victim.ack.done()  # deliberately lossy policy: acknowledged so the cursor can advance
        self._finish_slot()
        if not lane.items and lane.task is None:
            del self._lanes[key]
        return True

    def _lane_key(self, event: Event) -> Hashable:
        """The ordering lane of ``event``: its chat, with ``room.*`` events on a separate lane per chat."""
        if not self._config.ordered_per_thread:
            return self._seq  # no ordering requested: every event is its own lane
        thread = event.thread_id or ""
        return (thread, "room") if event.type.startswith("room.") else thread

    def _enqueue(self, event: Event, ack: Acknowledgement | None) -> None:
        self._seq += 1
        lane_key = self._lane_key(event)
        item = _Item(self._seq, event, ack, lane_key)
        lane = self._lanes.get(lane_key)
        if lane is None:
            lane = self._lanes[lane_key] = _Lane(deque())
        lane.items.append(item)
        self._pending += 1
        self._idle.clear()
        self._gauge_depth()
        if lane.task is None:
            task = asyncio.get_running_loop().create_task(
                self._run_lane(lane_key, lane), name=f"anarchy-events-lane-{lane_key}"
            )
            lane.task = task
            self._tasks.add(task)
            task.add_done_callback(self._tasks.discard)

    def _finish_slot(self) -> None:
        self._pending -= 1
        self._capacity.release()
        self._gauge_depth()
        if self._pending == 0:
            self._idle.set()

    async def _run_lane(self, key: Hashable, lane: _Lane) -> None:
        try:
            while lane.items:
                item = lane.items.popleft()
                try:
                    async with self._concurrency:
                        self._running_count += 1
                        try:
                            await self._process_item(item)
                        finally:
                            self._running_count -= 1
                finally:
                    self._finish_slot()
        finally:
            lane.task = None
            if not lane.items and self._lanes.get(key) is lane:
                del self._lanes[key]

    async def _process_item(self, item: _Item) -> None:
        event = item.event
        started = self._clock.monotonic()
        try:
            ok = await self._execute(event)
        except asyncio.CancelledError:
            self._counters["cancelled"] += 1
            self._emit_outcome(event, "cancelled")
            raise  # never acknowledged: it will be re-delivered
        if ok:
            if item.ack is not None:
                item.ack.done()
        elif self._failure_policy == "hold":
            # Forget the de-duplication mark *before* settling: whoever waits on the acknowledgement may
            # feed the same event again the moment it is settled, and that must not look like a duplicate.
            await self._forget_quietly(event.event_id)
            if item.ack is not None:
                item.ack.hold()
        elif item.ack is not None:
            item.ack.done()
        self._observe_duration(event, self._clock.monotonic() - started)

    # ------------------------------------------------------------------ execution
    async def _execute(self, event: Event) -> bool:
        """Purgers → middleware chain → handlers. Returns ``False`` if anything failed."""
        state = {"failed": False, "timeout": False}

        if isinstance(event, UnknownEvent) and event.malformed:
            state["failed"] = True
            await self._report(EventError("malformed", event))

        if isinstance(event, MessageDeletedEvent):
            await self._run_purgers(event, state)

        async def terminal(ev: Event) -> None:
            await self._run_handlers(ev, state)

        chain: NextCall = terminal
        for middleware in reversed(self._middleware):
            chain = self._wrap(middleware, chain, state)
        try:
            await chain(event)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            state["failed"] = True
            await self._report(EventError("middleware", event, exc))

        if state["failed"]:
            self._counters["failed"] += 1
            self._emit_outcome(event, "timeout" if state["timeout"] else "error")
            return False
        self._counters["handled"] += 1
        self._emit_outcome(event, "ok")
        return True

    def _wrap(self, middleware: EventMiddleware, nxt: NextCall, state: dict[str, bool]) -> NextCall:
        async def call(ev: Event) -> None:
            try:
                await middleware(ev, nxt)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                state["failed"] = True
                await self._report(
                    EventError("middleware", ev, exc, getattr(middleware, "__qualname__", None))
                )

        return call

    def _matches(self, reg: HandlerRegistration, event: Event, state: dict[str, bool]) -> bool:
        if reg.types is not None:
            if isinstance(event, UnknownEvent) and event.malformed:
                return False  # fail closed: typed handlers never see malformed known events
            if event.type not in reg.types:
                return False
        if reg.filter is not None:
            try:
                return bool(reg.filter(event))
            except Exception as exc:
                state["failed"] = True
                self._schedule_report(EventError("filter", event, exc, reg.name))
                return False
        return True

    async def _run_handlers(self, event: Event, state: dict[str, bool]) -> None:
        for reg in tuple(self._handlers):
            if not self._matches(reg, event, state):
                continue
            self._counters["handler_calls"] += 1
            try:
                await self._call_handler(reg, event)
            except asyncio.CancelledError:
                raise
            except HandlerTimeoutError as exc:
                state["failed"] = True
                state["timeout"] = True
                self._counters["timed_out"] += 1
                await self._report(EventError("timeout", event, exc, reg.name))
            except Exception as exc:
                state["failed"] = True
                self._inc_handler_failure(event)
                await self._report(EventError("handler", event, exc, reg.name))

    async def _call_handler(self, reg: HandlerRegistration, event: Event) -> None:
        timeout = self._config.handler_timeout
        if timeout is None:
            await _maybe_await(reg.handler(event))
            return
        scope = asyncio.timeout(timeout)
        try:
            async with scope:
                await _maybe_await(reg.handler(event))
        except TimeoutError as exc:
            if scope.expired():
                raise HandlerTimeoutError(
                    f"Handler {reg.name} exceeded the {timeout:g}s handler timeout"
                ) from exc
            raise  # the handler raised its own TimeoutError: an ordinary handler failure

    async def _run_purgers(self, event: MessageDeletedEvent, state: dict[str, bool]) -> None:
        bot_id = event.bot_id or self.bot_id or ""
        for purger in tuple(self._purgers):
            try:
                purge = getattr(purger, "purge", purger)
                await _maybe_await(purge(bot_id, event.thread_id, event.message_id))
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                state["failed"] = True
                await self._report(EventError("purger", event, exc, type(purger).__qualname__))

    # ------------------------------------------------------------------ cancellation
    async def _cancel_all(self) -> None:
        tasks: list[asyncio.Task[None]] = []
        for lane in list(self._lanes.values()):
            while lane.items:
                lane.items.popleft()  # never started: not acknowledged
                self._finish_slot()
            if lane.task is not None:
                lane.task.cancel()
                tasks.append(lane.task)
        tasks.extend(t for t in self._tasks if t not in tasks)
        for t in tasks:
            t.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        self._lanes.clear()

    # ------------------------------------------------------------------ reporting
    def _schedule_report(self, error: EventError) -> None:
        """Report from a synchronous context (hooks run in a short-lived task)."""
        task = asyncio.get_running_loop().create_task(self._report(error))
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def _report(self, error: EventError) -> None:
        exc = error.exception
        self._log.warning(
            "event %s failed: kind=%s handler=%s error=%s",
            error.event.event_id or "<no-id>",
            error.kind,
            error.handler,
            type(exc).__name__ if exc is not None else "-",
        )
        for hook in tuple(self._error_hooks):
            try:
                await _maybe_await(hook(error))
            except asyncio.CancelledError:
                raise
            except Exception:
                self._log.exception("an event error hook raised; ignored")

    async def _forget_quietly(self, event_id: str) -> None:
        try:
            await asyncio.shield(self._dedup.forget(event_id))
        except Exception:
            self._log.debug("could not forget event id after a failure", exc_info=True)

    # ------------------------------------------------------------------ metrics
    def _emit_outcome(self, event: Event, outcome: str) -> None:
        recorder = self._metrics
        if recorder is None or not recorder.enabled:
            return
        from AnarchyBots.observability.labels import event_type_label, outcome_label
        from AnarchyBots.observability.metrics import EVENTS_PROCESSED

        recorder.inc(EVENTS_PROCESSED, (event_type_label(event.type), outcome_label(outcome)))

    def _observe_duration(self, event: Event, seconds: float) -> None:
        recorder = self._metrics
        if recorder is None or not recorder.enabled:
            return
        from AnarchyBots.observability.labels import event_type_label
        from AnarchyBots.observability.metrics import EVENT_DURATION

        recorder.observe(EVENT_DURATION, seconds, (event_type_label(event.type),))

    def _inc_handler_failure(self, event: Event) -> None:
        recorder = self._metrics
        if recorder is None or not recorder.enabled:
            return
        from AnarchyBots.observability.labels import event_type_label
        from AnarchyBots.observability.metrics import HANDLER_FAILURES

        recorder.inc(HANDLER_FAILURES, (event_type_label(event.type),))

    def _gauge_depth(self) -> None:
        recorder = self._metrics
        if recorder is None or not recorder.enabled:
            return
        from AnarchyBots.observability.metrics import EVENT_QUEUE_DEPTH

        recorder.set(EVENT_QUEUE_DEPTH, float(self._pending))
