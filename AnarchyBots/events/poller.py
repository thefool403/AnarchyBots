"""Long-polling workers for ``GET /events`` (bots **without** a webhook).

Three ways to consume a polling queue, all driven by the same sans-IO
:class:`~AnarchyBots.events.poll_state.PollState` (so cursor, back-off and idle rules exist once):

* :class:`EventPoller` - an async worker that pushes events into an :class:`EventSink`
  (usually an :class:`~AnarchyBots.events.dispatcher.EventDispatcher`) and persists the cursor
  **only as far
  as the acknowledgement strategy allows** (``EventConfig.ack``).
* :meth:`EventPoller.stream` - ``async for event in poller.stream()``: a page's cursor is persisted
  when you ask
  for the *next* event after its last one, i.e. only after you finished it.
* :func:`iter_events_sync` - the same for plain ``for`` loops (synchronous client).

Acknowledgement strategies (``EventConfig.ack``)
------------------------------------------------
``"after_handle"`` (default)
    The cursor advances to a page only when *every* event of it and of all older pages is finished
    (the sink resolves each event's :class:`~AnarchyBots.events.ack.AckHandle`). A crash re-reads
    whatever
    was in flight: at-least-once; de-duplicate on ``eventId``.
``"on_enqueue"``
    The cursor advances once the page's events were *durably accepted* by a ``durable`` sink (for
    example
    :class:`~AnarchyBots.events.sinks.QueueSink`). Pairing it with the in-memory dispatcher is
    refused: an
    acknowledged event that only lives in RAM would be silently lost on a crash.

Never claim exactly-once. Never poll in a tight loop (empty answers under a second are followed by a
jittered 1-2 s pause). Webhook mode (``409 webhook_mode``) and bad tokens stop the worker with the
error:
retrying cannot fix them.
"""

from __future__ import annotations

import asyncio
import contextlib
import inspect
import logging
import threading
import uuid
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Final, Literal, Protocol, runtime_checkable

from AnarchyBots.config import EventConfig
from AnarchyBots.events.ack import AckTracker
from AnarchyBots.events.poll_state import ErrorDecision, PageDecision, PollState
from AnarchyBots.exceptions import AnarchyError, ClosedClientError, ConfigurationError
from AnarchyBots.utils.aio import wait_within
from AnarchyBots.utils.clock import Clock, SystemClock

if TYPE_CHECKING:
    import random
    from collections.abc import AsyncIterator, Awaitable, Callable, Iterator, Sequence

    from AnarchyBots.events.sinks import EventSink
    from AnarchyBots.events.types import Event, EventPage
    from AnarchyBots.observability.metrics import MetricsRecorder
    from AnarchyBots.storage.protocols import CursorStore, RuntimeStateStore

__all__ = [
    "EventPoller",
    "MissedEvents",
    "PageSource",
    "PollerConflictError",
    "PollerError",
    "PollerLeaseLostError",
    "PollerRegistry",
    "PollerStats",
    "SyncPageSource",
    "iter_events_sync",
]

_LOG: Final = logging.getLogger("AnarchyBots.events.poller")
LEASE_NAME: Final = "events-poller"
_STOP_GRACE: Final = 5.0
"""Extra seconds :meth:`EventPoller.stop` waits beyond ``timeout`` before cancelling the worker."""


# --------------------------------------------------------------------------------------
# protocols and small types
# --------------------------------------------------------------------------------------
@runtime_checkable
class PageSource(Protocol):
    """Anything that can fetch one events page (the client's ``events.poll`` adapts to this)."""

    async def fetch(
        self, after: str | None, wait: int, limit: int, types: Sequence[str]
    ) -> EventPage:
        """Call ``GET /events`` once."""
        ...


@runtime_checkable
class SyncPageSource(Protocol):
    """Blocking twin of :class:`PageSource`."""

    def fetch(self, after: str | None, wait: int, limit: int, types: Sequence[str]) -> EventPage:
        """Call ``GET /events`` once (blocking)."""
        ...


@dataclass(frozen=True, slots=True)
class MissedEvents:
    """Reported when a page came back with ``missed: true``: events were lost upstream."""

    previous_cursor: str | None
    new_cursor: str
    page_events: int


@dataclass(frozen=True, slots=True)
class PollerError:
    """Reported (never raised) for each failed poll / submit / cursor write, with the decision."""

    exception: BaseException
    kind: Literal["terminal", "reset_cursor", "retry", "commit", "submit"]
    delay: float = 0.0
    reason: str = ""


@dataclass(frozen=True, slots=True)
class PollerStats:
    """A snapshot of a poller's counters."""

    polls: int = 0
    empty_polls: int = 0
    events: int = 0
    errors: int = 0
    missed_pages: int = 0
    cursor_resets: int = 0
    submit_failures: int = 0
    commit_failures: int = 0
    after: str | None = None
    safe_cursor: str | None = None
    committed_cursor: str | None = None


class PollerConflictError(AnarchyError):
    """Another poller is already active for this bot (here, or holding the shared lease)."""


class PollerLeaseLostError(AnarchyError):
    """The shared lease could not be renewed: another worker may be polling this bot now."""


class _Stopped(Exception):  # noqa: N818 - internal control flow, never leaves this module
    """Internal: the poller was asked to stop while waiting."""


class PollerRegistry:
    """Process-local guard: at most one active poller per bot id.

    An explicit object (no module-level state): share one instance between the pollers that must not
    overlap (``AsyncAnarchyClient`` owns one per client and exposes it as ``poller_registry``). A
    poller
    whose ``page_source`` has a ``poller_registry`` attribute uses that one automatically.
    """

    def __init__(self) -> None:
        self._active: dict[str, object] = {}
        self._lock = threading.Lock()

    def acquire(self, bot_id: str, owner: object) -> None:
        """Mark ``bot_id`` as being polled by ``owner`` or raise :class:`PollerConflictError`."""
        with self._lock:
            current = self._active.get(bot_id)
            if current is not None and current is not owner:
                raise PollerConflictError(
                    "Another event poller is already active for this bot; "
                    "two pollers on one queue would split and duplicate its events",
                    bot_id=bot_id,
                )
            self._active[bot_id] = owner

    def release(self, bot_id: str, owner: object) -> None:
        """Release the claim (no-op when ``owner`` does not hold it)."""
        with self._lock:
            if self._active.get(bot_id) is owner:
                del self._active[bot_id]

    def is_active(self, bot_id: str) -> bool:
        """Whether some poller currently holds ``bot_id``."""
        with self._lock:
            return bot_id in self._active


async def _maybe_await(value: object) -> None:
    if inspect.isawaitable(value):
        await value


# --------------------------------------------------------------------------------------
# async worker
# --------------------------------------------------------------------------------------
class EventPoller:
    """Polls ``GET /events`` for one bot and feeds an :class:`EventSink`.

    Args:
        page_source: Fetches one page (:class:`PageSource`).
        config: ``EventConfig`` (wait/limit/types/pauses/back-off/ack). Defaults to
            ``EventConfig()``.
        bot_id: The **verified** bot id (namespaces the cursor store and the guards).
        sink: Receives parsed events (:class:`~AnarchyBots.events.dispatcher.EventDispatcher` or a
            durable
            :class:`~AnarchyBots.events.sinks.QueueSink`). Required by :meth:`run`/:meth:`start`.
        cursor_store: Persists the cursor (``storage.CursorStore``). ``None`` = in-memory only.
        initial_after: Override the starting cursor (``"0"`` = everything kept, ``None`` =
            stored/newest).
        registry: :class:`PollerRegistry` guarding against two pollers on one bot.
        lease_store: Optional ``RuntimeStateStore`` for a *cross-process* single-poller lease.
        lease_ttl: Lease lifetime in seconds (renewed every ``ttl / 3``).
        on_missed / on_invalid_cursor / on_error: Callbacks (sync or async; their own errors are
            isolated).
    """

    def __init__(
        self,
        page_source: PageSource,
        config: EventConfig | None = None,
        *,
        bot_id: str,
        sink: EventSink | None = None,
        cursor_store: CursorStore | None = None,
        initial_after: str | None = None,
        clock: Clock | None = None,
        rng: random.Random | None = None,
        registry: PollerRegistry | None = None,
        lease_store: RuntimeStateStore | None = None,
        lease_ttl: float = 60.0,
        logger: logging.Logger | None = None,
        metrics: MetricsRecorder | None = None,
        on_missed: Callable[[MissedEvents], Awaitable[None] | None] | None = None,
        on_invalid_cursor: Callable[[str | None], Awaitable[None] | None] | None = None,
        on_error: Callable[[PollerError], Awaitable[None] | None] | None = None,
    ) -> None:
        self._config = config if config is not None else EventConfig()
        if (
            sink is not None
            and self._config.ack == "on_enqueue"
            and not getattr(sink, "durable", False)
        ):
            raise ConfigurationError(
                'EventConfig.ack="on_enqueue" needs a durable sink (for example QueueSink): '
                "acknowledging "
                "an event that only lives in memory would lose it on a crash"
            )
        if lease_ttl <= 0:
            raise ValueError("lease_ttl must be > 0")
        self._source = page_source
        self._bot_id = bot_id
        self._sink = sink
        self._store = cursor_store
        self._initial_after = initial_after
        self._clock: Clock = clock if clock is not None else SystemClock()
        self._rng = rng
        self._registry = (
            registry
            if registry is not None
            else getattr(page_source, "poller_registry", None) or PollerRegistry()
        )
        self._lease_store = lease_store
        self._lease_ttl = lease_ttl
        self._owner = uuid.uuid4().hex
        self._log = logger if logger is not None else _LOG
        self._metrics = metrics
        self._on_missed = on_missed
        self._on_invalid_cursor = on_invalid_cursor
        self._on_error = on_error

        self._poll: PollState | None = None
        self._tracker = AckTracker(on_advance=self._signal_advance)
        self._advance = asyncio.Event()
        self._stopping = asyncio.Event()
        self._task: asyncio.Task[None] | None = None
        self._ioloop: asyncio.AbstractEventLoop | None = None
        self._state: Literal["new", "running", "stopped"] = "new"
        self._drain: tuple[bool, float | None] = (True, 30.0)
        self._uncommitted: str | None = None
        self._committed: str | None = None
        self._lease_error: PollerLeaseLostError | None = None
        self._error: BaseException | None = None
        self._counters = {
            "polls": 0,
            "empty_polls": 0,
            "events": 0,
            "errors": 0,
            "missed_pages": 0,
            "cursor_resets": 0,
            "submit_failures": 0,
            "commit_failures": 0,
        }

    # ------------------------------------------------------------------ public API
    @property
    def error(self) -> BaseException | None:
        """The terminal error that stopped the worker (``None`` while healthy or after a stop)."""
        return self._error

    @property
    def running(self) -> bool:
        """Whether the worker is currently running."""
        return self._state == "running"

    def stats(self) -> PollerStats:
        """Counters snapshot."""
        return PollerStats(
            **self._counters,
            after=self._poll.after if self._poll is not None else self._initial_after,
            safe_cursor=self._tracker.safe_cursor,
            committed_cursor=self._committed,
        )

    def start(self) -> asyncio.Task[None]:
        """Run :meth:`run` as a background task (its errors surface via :meth:`wait`)."""
        if self._task is not None:
            raise RuntimeError("This poller was already started")
        self._task = asyncio.get_running_loop().create_task(
            self.run(), name=f"anarchy-events-poller-{self._bot_id}"
        )
        return self._task

    async def wait(self) -> None:
        """Wait for a started worker to end, re-raising its terminal error."""
        if self._task is not None:
            await self._task

    async def stop(self, timeout: float | None = 30.0, *, drain: bool = True) -> None:  # noqa: ASYNC109
        """Ask the worker to stop and wait for it.

        The in-flight long poll is cancelled (re-fetching is safe: the cursor did not move). With
        ``drain=True`` the sink is given up to ``timeout`` seconds to finish what it already
        accepted so the
        final cursor flush covers it; whatever is unfinished stays un-acknowledged (re-delivered
        later).
        """
        self._drain = (drain, timeout)
        self._stopping.set()
        task = self._task
        if task is None or task.done():
            return
        try:
            await wait_within(
                asyncio.shield(task), None if timeout is None else timeout + _STOP_GRACE
            )
        except TimeoutError:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        except asyncio.CancelledError:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
            raise
        except Exception:  # terminal error already stored in self._error; stop() itself succeeded
            _LOG.debug("poller ended with an error during stop", exc_info=True)

    async def run(self) -> None:
        """Poll until :meth:`stop` or a terminal error. Raises the terminal error (or a conflict).

        Raises:
            PollerConflictError: another poller is active for this bot.
            PollerLeaseLostError: the cross-process lease was lost.
            AnarchyError: ``invalid_token`` / ``webhook_mode`` / other unrecoverable API errors.
        """
        if self._sink is None:
            raise ConfigurationError(
                "EventPoller.run() needs a sink; use stream() to iterate instead"
            )
        if self._state != "new":
            raise ClosedClientError("This event poller already ran; create a new one")
        self._state = "running"
        self._ioloop = asyncio.get_running_loop()
        background: list[asyncio.Task[None]] = []
        claimed = False
        leased = False
        try:
            self._registry.acquire(self._bot_id, self)
            claimed = True
            leased = await self._acquire_lease()
            self._poll = PollState(
                self._config,
                initial_after=await self._starting_cursor(),
                rng=self._rng,
                clock=self._clock,
            )
            background.append(
                asyncio.create_task(self._commit_loop(), name="anarchy-poller-commit")
            )
            if leased:
                background.append(
                    asyncio.create_task(self._lease_loop(), name="anarchy-poller-lease")
                )
            await self._loop()
            if self._lease_error is not None:
                raise self._lease_error  # noqa: TRY301
        except _Stopped:
            if self._lease_error is not None:  # stop was triggered by the lease watchdog
                self._error = self._lease_error
                raise self._lease_error from None
        except asyncio.CancelledError:
            raise
        except BaseException as exc:
            self._error = exc
            raise
        finally:
            try:
                await self._shutdown(background, claimed=claimed, leased=leased)
            finally:
                self._state = "stopped"

    # ------------------------------------------------------------------ iteration
    async def stream(self) -> AsyncIterator[Event]:
        """Yield events one by one; a page's cursor is persisted after you finished its last event.

        The single-poller guard (and lease) are released when the generator is *closed*: wrap it in
        ``contextlib.aclosing(poller.stream())`` (a bare ``break`` leaves closing to the garbage
        collector). Events of a page you did not finish are re-delivered by the next poll
        (at-least-once).
        """
        if self._state != "new":
            raise ClosedClientError("This event poller already ran; create a new one")
        self._state = "running"
        self._ioloop = asyncio.get_running_loop()
        claimed = False
        leased = False
        background: list[asyncio.Task[None]] = []
        try:
            self._registry.acquire(self._bot_id, self)
            claimed = True
            leased = await self._acquire_lease()
            self._poll = PollState(
                self._config,
                initial_after=await self._starting_cursor(),
                rng=self._rng,
                clock=self._clock,
            )
            if leased:
                background.append(
                    asyncio.create_task(self._lease_loop(), name="anarchy-poller-lease")
                )
            while not self._stopping.is_set():
                page, decision = await self._next_page()
                for event in page.events:
                    self._counters["events"] += 1
                    yield event
                if self._lease_error is not None:
                    raise self._lease_error  # noqa: TRY301
                self._poll.advance(page.cursor)
                await self._persist(page.cursor)
                if decision.idle_delay > 0:
                    await self._interruptible(self._clock.sleep(decision.idle_delay))
        except _Stopped:
            if self._lease_error is not None:
                self._error = self._lease_error
                raise self._lease_error from None
            return
        except BaseException as exc:
            if not isinstance(exc, (asyncio.CancelledError, GeneratorExit)):
                self._error = exc
            raise
        finally:
            try:
                await self._shutdown(background, claimed=claimed, leased=leased, drain=False)
            finally:
                self._state = "stopped"

    def _require_sink(self) -> EventSink:
        if self._sink is None:
            raise ConfigurationError("This event poller has no sink")
        return self._sink

    def _require_poll(self) -> PollState:
        if self._poll is None:
            raise ClosedClientError("The event poller is not running")
        return self._poll

    # ------------------------------------------------------------------ the loop
    async def _loop(self) -> None:
        sink = self._require_sink()
        poll = self._require_poll()
        while not self._stopping.is_set():
            page, decision = await self._next_page()
            await self._deliver(sink, page)
            poll.advance(page.cursor)
            if self._lease_error is not None:
                return
            if decision.idle_delay > 0:
                await self._interruptible(self._clock.sleep(decision.idle_delay))

    async def _next_page(self) -> tuple[EventPage, PageDecision]:
        poll = self._require_poll()
        while True:
            if self._stopping.is_set():
                raise _Stopped
            req = poll.request()
            started = poll.now()
            try:
                page = await self._interruptible(
                    self._source.fetch(req.after, req.wait, req.limit, req.types)
                )
            except (_Stopped, asyncio.CancelledError):
                raise
            except Exception as exc:
                decision = poll.on_error(exc)
                await self._on_poll_error(exc, decision, req.after)
                if decision.kind == "terminal":
                    raise
                if decision.kind == "retry":
                    await self._interruptible(self._clock.sleep(decision.delay))
                continue
            self._counters["polls"] += 1
            if not page.events:
                self._counters["empty_polls"] += 1
            page_decision = poll.on_page(page, poll.now() - started)
            if page.missed:
                await self._report_missed(req.after, page)
            return page, page_decision

    async def _on_poll_error(
        self, exc: Exception, decision: ErrorDecision, previous: str | None
    ) -> None:
        self._counters["errors"] += 1
        if decision.kind == "reset_cursor":
            self._counters["cursor_resets"] += 1
            self._log.warning(
                "event cursor was ahead of the queue: restarting from the newest event"
            )
            if self._store is not None:
                try:
                    await self._store.delete(self._bot_id)
                except Exception as store_exc:
                    self._log.warning(
                        "could not delete the stored cursor: %s", type(store_exc).__name__
                    )
            self._uncommitted = None
            await self._callback(self._on_invalid_cursor, previous)
        elif decision.kind == "terminal":
            self._log.error("event polling stopped: %s", decision.reason)
        else:
            self._log.warning(
                "event polling failed (%s); retrying in %.1fs", decision.reason, decision.delay
            )
        await self._callback(
            self._on_error, PollerError(exc, decision.kind, decision.delay, decision.reason)
        )

    async def _report_missed(self, previous: str | None, page: EventPage) -> None:
        self._counters["missed_pages"] += 1
        self._log.warning("events were lost upstream (missed=true) before cursor %s", page.cursor)
        recorder = self._metrics
        if recorder is not None and recorder.enabled:
            from AnarchyBots.observability.metrics import EVENTS_MISSED

            recorder.inc(EVENTS_MISSED)
        await self._callback(self._on_missed, MissedEvents(previous, page.cursor, len(page.events)))

    async def _deliver(self, sink: EventSink, page: EventPage) -> None:
        """Open the page's batch and submit its events, retrying the *remaining* ones on failure."""
        poll = self._require_poll()
        handles = self._tracker.open(page.cursor, len(page.events))
        on_enqueue = self._config.ack == "on_enqueue"
        index = 0
        while index < len(page.events):
            event = page.events[index]
            handle = handles[index]
            try:
                if on_enqueue:
                    await sink.submit(event, ack=None)
                    handle.done()
                else:
                    await sink.submit(event, ack=handle)
            except asyncio.CancelledError:
                raise
            except ClosedClientError:
                raise
            except Exception as exc:
                self._counters["submit_failures"] += 1
                delay = poll.retry_delay()
                self._log.warning(
                    "could not hand an event to the sink (%s); retrying in %.1fs",
                    type(exc).__name__,
                    delay,
                )
                await self._callback(
                    self._on_error, PollerError(exc, "submit", delay, type(exc).__name__)
                )
                await self._interruptible(self._clock.sleep(delay))
                continue
            self._counters["events"] += 1
            index += 1

    # ------------------------------------------------------------------ cursor persistence
    def _signal_advance(self, _cursor: str) -> None:
        loop = self._ioloop
        if loop is None or loop.is_closed():
            return
        try:
            running = asyncio.get_running_loop()
        except RuntimeError:
            running = None
        if running is loop:
            self._advance.set()
        else:
            loop.call_soon_threadsafe(self._advance.set)

    async def _starting_cursor(self) -> str | None:
        if self._initial_after is not None:
            return self._initial_after
        if self._store is None:
            return None
        try:
            return await self._store.get(self._bot_id)
        except Exception as exc:
            raise ConfigurationError(
                f"Could not read the stored event cursor ({type(exc).__name__}); "
                "refusing to guess a start "
                "position because that could skip or replay events",
                bot_id=self._bot_id,
            ) from exc

    async def _persist(self, cursor: str) -> None:
        """Store ``cursor`` (used by the stream flavour, where the consumer is the acknowledger)."""
        if self._store is None or cursor == self._committed:
            return
        try:
            await self._store.set(self._bot_id, cursor)
            self._committed = cursor
        except Exception as exc:
            self._counters["commit_failures"] += 1
            self._log.warning("could not persist the event cursor: %s", type(exc).__name__)
            await self._callback(
                self._on_error, PollerError(exc, "commit", 0.0, type(exc).__name__)
            )

    async def _commit_pending(self) -> bool:
        cursor = self._tracker.take_advanced() or self._uncommitted
        if cursor is None or self._store is None:
            return True
        try:
            await self._store.set(self._bot_id, cursor)
        except Exception as exc:
            self._uncommitted = cursor
            self._counters["commit_failures"] += 1
            self._log.warning("could not persist the event cursor: %s", type(exc).__name__)
            await self._callback(
                self._on_error, PollerError(exc, "commit", 0.0, type(exc).__name__)
            )
            return False
        self._uncommitted = None
        self._committed = cursor
        return True

    async def _commit_loop(self) -> None:
        failures = 0
        while True:
            await self._advance.wait()
            self._advance.clear()
            if await self._commit_pending():
                failures = 0
                continue
            failures += 1
            await self._clock.sleep(min(30.0, float(2 ** min(failures, 5))))
            self._advance.set()  # retry the uncommitted cursor

    # ------------------------------------------------------------------ lease
    async def _acquire_lease(self) -> bool:
        store = self._lease_store
        if store is None:
            return False
        if not await store.acquire_lease(
            self._bot_id, LEASE_NAME, owner=self._owner, ttl=self._lease_ttl
        ):
            raise PollerConflictError(
                "Another worker holds the event-poller lease for this bot", bot_id=self._bot_id
            )
        return True

    async def _lease_loop(self) -> None:
        store = self._lease_store
        if store is None:  # pragma: no cover - guarded by the caller
            return
        while True:
            await self._clock.sleep(self._lease_ttl / 3)
            try:
                ok = await store.renew_lease(
                    self._bot_id, LEASE_NAME, owner=self._owner, ttl=self._lease_ttl
                )
            except Exception as exc:
                self._log.warning("lease renewal failed: %s", type(exc).__name__)
                continue  # transient store error: the TTL still protects us until it expires
            if not ok:
                self._lease_error = PollerLeaseLostError(
                    "The event-poller lease was lost; stopping to avoid two pollers on one queue",
                    bot_id=self._bot_id,
                )
                self._stopping.set()
                return

    # ------------------------------------------------------------------ plumbing
    async def _interruptible(self, awaitable: Awaitable[Any]) -> Any:
        """Await ``awaitable`` but abort (cancelling it) as soon as stop() is requested."""
        work = asyncio.ensure_future(awaitable)
        stop = asyncio.ensure_future(self._stopping.wait())
        try:
            done, _ = await asyncio.wait({work, stop}, return_when=asyncio.FIRST_COMPLETED)
            if work in done:
                return work.result()
            raise _Stopped
        finally:
            for task in (work, stop):
                if not task.done():
                    task.cancel()
            await asyncio.gather(work, stop, return_exceptions=True)

    async def _callback(self, cb: Callable[[Any], Awaitable[None] | None] | None, arg: Any) -> None:
        if cb is None:
            return
        try:
            await _maybe_await(cb(arg))
        except asyncio.CancelledError:
            raise
        except Exception:
            self._log.exception("an event poller callback raised; ignored")

    async def _shutdown(
        self,
        background: list[asyncio.Task[None]],
        *,
        claimed: bool,
        leased: bool,
        drain: bool | None = None,
    ) -> None:
        """Release everything this poller holds - even if it is cancelled while draining."""
        do_drain, timeout = self._drain
        if drain is not None:
            do_drain = drain
        cancelled: asyncio.CancelledError | None = None
        try:
            wait_idle = getattr(self._sink, "wait_idle", None)
            if do_drain and wait_idle is not None:
                await wait_idle(timeout)
        except asyncio.CancelledError as exc:
            cancelled = exc  # finish the cleanup below, then re-raise
        except Exception:
            self._log.debug("the sink failed while draining", exc_info=True)
        try:
            for task in background:
                task.cancel()
            if background:
                await asyncio.gather(*background, return_exceptions=True)
            with contextlib.suppress(Exception):
                await self._commit_pending()
            if leased and self._lease_store is not None:
                with contextlib.suppress(Exception):
                    await self._lease_store.release_lease(
                        self._bot_id, LEASE_NAME, owner=self._owner
                    )
        finally:
            if claimed:
                self._registry.release(self._bot_id, self)
        if cancelled is not None:
            raise cancelled


# --------------------------------------------------------------------------------------
# synchronous iteration
# --------------------------------------------------------------------------------------
def iter_events_sync(
    page_source: SyncPageSource,
    config: EventConfig | None = None,
    *,
    bot_id: str,
    cursor_store: CursorStore | None = None,
    initial_after: str | None = None,
    clock: Clock | None = None,
    rng: random.Random | None = None,
    registry: PollerRegistry | None = None,
    on_missed: Callable[[MissedEvents], None] | None = None,
    on_invalid_cursor: Callable[[str | None], None] | None = None,
    on_error: Callable[[PollerError], None] | None = None,
    should_stop: Callable[[], bool] | None = None,
    logger: logging.Logger | None = None,
) -> Iterator[Event]:
    """Blocking ``for event in iter_events_sync(...)``: the synchronous client's long-poll loop.

    Same rules as :class:`EventPoller` (shared :class:`PollState`): jittered pause after fast empty
    pages,
    ``invalid_cursor`` recovery, back-off on 429/5xx/network, a stop on ``invalid_token`` /
    ``webhook_mode`` (the error is raised). The page cursor is stored (``cursor_store.set_sync``)
    only when
    you ask for the next event after finishing the page's last one. Close the generator (``break`` /
    ``.close()``) to release the single-poller guard.
    """
    cfg = config if config is not None else EventConfig()
    clk: Clock = clock if clock is not None else SystemClock()
    log = logger if logger is not None else _LOG
    guard = (
        registry
        if registry is not None
        else getattr(page_source, "poller_registry", None) or PollerRegistry()
    )
    owner = object()
    guard.acquire(bot_id, owner)
    try:
        start = initial_after
        if start is None and cursor_store is not None:
            start = cursor_store.get_sync(bot_id)
        poll = PollState(cfg, initial_after=start, rng=rng, clock=clk)
        while not (should_stop is not None and should_stop()):
            req = poll.request()
            started = poll.now()
            try:
                page = page_source.fetch(req.after, req.wait, req.limit, req.types)
            except Exception as exc:
                decision = poll.on_error(exc)
                if decision.kind == "reset_cursor":
                    log.warning(
                        "event cursor was ahead of the queue: restarting from the newest event"
                    )
                    if cursor_store is not None:
                        cursor_store.delete_sync(bot_id)
                    if on_invalid_cursor is not None:
                        on_invalid_cursor(req.after)
                if on_error is not None:
                    on_error(PollerError(exc, decision.kind, decision.delay, decision.reason))
                if decision.kind == "terminal":
                    raise
                if decision.kind == "retry":
                    clk.sleep_sync(decision.delay)
                continue
            page_decision = poll.on_page(page, poll.now() - started)
            if page.missed:
                log.warning("events were lost upstream (missed=true) before cursor %s", page.cursor)
                if on_missed is not None:
                    on_missed(MissedEvents(req.after, page.cursor, len(page.events)))
            yield from page.events
            poll.advance(page.cursor)
            if cursor_store is not None:
                cursor_store.set_sync(bot_id, page.cursor)
            if page_decision.idle_delay > 0:
                clk.sleep_sync(page_decision.idle_delay)
    finally:
        guard.release(bot_id, owner)
