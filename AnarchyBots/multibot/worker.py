"""``BotWorker``: one supervised event worker per bot.

The supervisor runs ``verify -> start delivery path -> wait`` and decides what happens when that fails:

* **terminal** errors (``invalid_token``, ``webhook_mode``, a configuration error, a duplicate identity,
  any other 4xx the server will repeat) end *this* worker in ``FAILED``; waiting would not fix them;
* **standby**: another process holds the bot's polling lease -> wait and try again (never counted as failure);
* anything else (an unexpected crash, a lost lease) -> restart with bounded exponential back-off and jitter,
  at most ``max_restarts`` times in a row (a worker that stayed healthy for ``healthy_after`` seconds starts
  over) - then ``FAILED`` (circuit open).

A worker only ever touches its own client: one bot's crash, auth failure or slow handler cannot reach another
bot's worker. Everything is cancellation-safe: ``stop`` and cancelling the supervisor leave no task behind.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from typing import TYPE_CHECKING, Any, Final

from AnarchyBots.commands.errors import CommandRegistrationError
from AnarchyBots.events.poller import PollerConflictError
from AnarchyBots.exceptions import (
    AnarchyError,
    APIError,
    AuthenticationError,
    ClosedClientError,
    ConfigurationError,
    ConflictError,
)
from AnarchyBots.multibot.errors import DuplicateBotError
from AnarchyBots.multibot.status import WorkerMode, WorkerState, WorkerStatus
from AnarchyBots.utils.aio import wait_within
from AnarchyBots.utils.redact import redact_text

if TYPE_CHECKING:
    import random
    from collections.abc import Awaitable, Callable

    from AnarchyBots.models import BotIdentity
    from AnarchyBots.multibot.config import ManagerConfig
    from AnarchyBots.multibot.registry import ManagedBot
    from AnarchyBots.storage.protocols import EventQueue
    from AnarchyBots.utils.clock import Clock

__all__ = ["BotWorker", "is_terminal_error"]

_LOG: Final = logging.getLogger("AnarchyBots.multibot")
_MAX_ERROR_TEXT: Final = 300
_START_PROBE_TIMEOUT: Final = 5.0
_STOP_GRACE: Final = 5.0


class _UnexpectedExitError(AnarchyError):
    """The polling worker ended without an error although nobody asked it to stop."""


def is_terminal_error(exc: BaseException) -> bool:
    """Whether retrying ``exc`` cannot help (so the worker must end in ``FAILED`` instead of restarting)."""
    if isinstance(
        exc,
        (
            AuthenticationError,
            ConflictError,
            ConfigurationError,
            DuplicateBotError,
            ClosedClientError,
            CommandRegistrationError,
        ),
    ):
        return True
    return (
        isinstance(exc, APIError)
        and exc.http_status is not None
        and 400 <= exc.http_status < 500
        and exc.http_status != 429
    )


def describe_error(exc: BaseException) -> str:
    """``"Type: redacted message"``, truncated. Exception text from the SDK is already redacted; the extra
    pass also covers foreign exceptions that might echo a token."""
    text = redact_text(f"{type(exc).__name__}: {exc}")
    return text if len(text) <= _MAX_ERROR_TEXT else text[: _MAX_ERROR_TEXT - 1] + "…"


class BotWorker:
    """Supervises the delivery of one bot's events. Created by the manager; see the module docstring."""

    def __init__(
        self,
        entry: ManagedBot,
        config: ManagerConfig,
        *,
        clock: Clock,
        startup_gate: asyncio.Semaphore,
        bind_identity: Callable[[str, BotIdentity], Any],
        report_error: Callable[[str, str | None, BaseException], Awaitable[None] | None],
        webhook_queue: Callable[[], EventQueue],
        rng: random.Random,
    ) -> None:
        self._entry = entry
        self._cfg = config
        self._clock = clock
        self._gate = startup_gate
        self._bind = bind_identity
        self._report = report_error
        self._webhook_queue = webhook_queue
        self._rng = rng

        self._state = WorkerState.CREATED
        self._mode: WorkerMode | None = None
        self._restarts = 0
        self._consecutive = 0
        self._last_error: str | None = None
        self._last_cause: str | None = None
        self._stop = asyncio.Event()
        self._task: asyncio.Task[None] | None = None

    # ------------------------------------------------------------------ introspection
    @property
    def state(self) -> WorkerState:
        return self._state

    @property
    def running(self) -> bool:
        """Whether the supervisor task is alive (``STARTING`` .. ``RESTARTING``)."""
        return self._task is not None and not self._task.done()

    def status(self) -> WorkerStatus:
        client = self._entry.client
        stats = client.runtime_stats()
        return WorkerStatus(
            name=self._entry.name,
            state=self._state,
            bot_id=self._entry.bot_id,
            mode=self._mode,
            restarts=self._restarts,
            consecutive_failures=self._consecutive,
            last_error=self._last_error,
            last_error_cause=self._last_cause,
            handled=stats.dispatcher.handled if stats is not None and stats.dispatcher else 0,
            polls=stats.poller.polls if stats is not None and stats.poller else 0,
            owned=self._entry.owned,
        )

    # ------------------------------------------------------------------ control
    def start(self) -> None:
        """Start (or, after a stop/failure, restart) the supervisor. Idempotent while running."""
        if self.running:
            return
        self._stop = asyncio.Event()
        self._restarts = 0
        self._consecutive = 0
        self._state = WorkerState.STARTING
        self._task = asyncio.get_running_loop().create_task(
            self._supervise(), name=f"anarchy-multibot-{self._entry.name}"
        )

    async def stop(self, timeout: float | None = 30.0) -> None:  # noqa: ASYNC109
        """Stop gracefully: the delivery path drains for up to ``timeout`` seconds, then everything is
        cancelled and awaited. Idempotent; a worker that was never started simply becomes ``STOPPED``."""
        task = self._task
        if task is None or task.done():
            if self._state not in (WorkerState.FAILED, WorkerState.CREATED):
                self._state = WorkerState.STOPPED
            return
        self._state = WorkerState.STOPPING
        self._stop.set()
        runtime = self._entry.client._runtime  # pyright: ignore[reportPrivateUsage]
        bound = (
            None if timeout is None else timeout + _STOP_GRACE
        )  # a hard deadline, whatever the runtime does
        try:
            if runtime is not None:
                await wait_within(runtime.stop_polling(timeout, drain=True), bound)
                await wait_within(runtime.stop_queue_worker(timeout), bound)
        except asyncio.CancelledError:
            await self._cancel_supervisor(task)
            raise
        except (
            Exception
        ) as exc:  # includes the deadline (TimeoutError): fall through to the hard cancel
            _LOG.warning(
                "worker %r: error while stopping: %s", self._entry.name, type(exc).__name__
            )
        try:
            await wait_within(asyncio.shield(task), None if timeout is None else timeout + 2.0)
        except asyncio.CancelledError:
            await self._cancel_supervisor(task)
            raise
        except TimeoutError:
            await self._cancel_supervisor(task)
        except Exception:
            _LOG.debug("supervisor ended with an error while stopping", exc_info=True)
        if self.state is not WorkerState.FAILED:  # the supervisor may have failed meanwhile
            self._state = WorkerState.STOPPED

    @staticmethod
    async def _cancel_supervisor(task: asyncio.Task[None]) -> None:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)

    async def wait(self) -> None:
        """Wait until the supervisor ended (stopped or failed)."""
        task = self._task
        if task is not None:
            await asyncio.gather(task, return_exceptions=True)

    # ------------------------------------------------------------------ supervision
    async def _supervise(self) -> None:
        cfg = self._cfg
        delay = cfg.restart_initial_delay
        try:
            while not self._stop.is_set():
                started = self._clock.monotonic()
                try:
                    await self._run_once()
                    break  # a clean return means a stop was requested
                except asyncio.CancelledError:
                    raise
                except PollerConflictError as exc:
                    self._state = WorkerState.STANDBY
                    self._remember(exc)
                    await self._sleep(self._jitter(cfg.standby_retry))
                    continue
                except Exception as exc:
                    await self._note_failure(exc)
                    if is_terminal_error(exc):
                        self._state = WorkerState.FAILED
                        return
                    ran = self._clock.monotonic() - started
                    if ran >= cfg.healthy_after:
                        self._consecutive, delay = 0, cfg.restart_initial_delay
                    self._consecutive += 1
                    if self._consecutive > cfg.max_restarts:
                        self._last_error = (
                            f"restart budget exhausted after {cfg.max_restarts} attempts; last: "
                            f"{self._last_error}"
                        )[:_MAX_ERROR_TEXT]
                        self._state = WorkerState.FAILED
                        return
                    self._state = WorkerState.RESTARTING
                    self._restarts += 1
                    await self._sleep(self._jitter(delay))
                    delay = min(delay * cfg.restart_multiplier, cfg.restart_max_delay)
        finally:
            if self._state != WorkerState.FAILED:
                self._state = WorkerState.STOPPED

    async def _run_once(self) -> None:
        entry, client = self._entry, self._entry.client
        self._state = WorkerState.STARTING
        async with self._gate:
            identity = client.identity if client.identity is not None else await client.me()
        self._bind(entry.name, identity)
        runtime = client.runtime
        if identity.bot.uses_webhook:
            await runtime.start_queue_worker(self._webhook_queue())
            self._mode = "webhook"
            self._state = WorkerState.RUNNING
            await self._stop.wait()
            return
        await runtime.start_polling(lease=self._cfg.lease, lease_ttl=self._cfg.lease_ttl)
        self._mode = "polling"
        await self._until_first_poll(runtime)
        if self._state is WorkerState.STARTING:
            self._state = WorkerState.RUNNING
        await runtime.wait_polling()
        if not self._stop.is_set():
            raise _UnexpectedExitError("the polling worker ended without being asked to stop")

    async def _until_first_poll(self, runtime: Any) -> None:
        """RUNNING means 'actually polling': wait for the first poll (or the worker ending, e.g. standby)."""
        deadline = asyncio.get_running_loop().time() + _START_PROBE_TIMEOUT
        while runtime.polling and asyncio.get_running_loop().time() < deadline:
            poller = runtime.poller
            if poller is not None and poller.stats().polls > 0:
                return
            await asyncio.sleep(0.002)

    # ------------------------------------------------------------------ helpers
    def _remember(self, exc: BaseException) -> None:
        self._last_error = describe_error(exc)
        self._last_cause = exc.cause if isinstance(exc, APIError) else None

    async def _note_failure(self, exc: BaseException) -> None:
        self._remember(exc)
        _LOG.warning(
            "bot worker %r failed: %s (%s)",
            self._entry.name,
            type(exc).__name__,
            "terminal" if is_terminal_error(exc) else "will restart",
        )
        try:
            result = self._report(self._entry.name, self._entry.bot_id, exc)
            if asyncio.iscoroutine(result) or isinstance(result, asyncio.Future):
                await result
        except asyncio.CancelledError:
            raise
        except Exception:
            _LOG.exception("error listener raised; ignored")

    def _jitter(self, delay: float) -> float:
        spread = self._cfg.restart_jitter
        return max(0.0, delay * (1.0 + spread * (2.0 * self._rng.random() - 1.0)))

    async def _sleep(self, delay: float) -> None:
        """Sleep ``delay`` seconds on the injected clock, waking early when a stop is requested."""
        sleeper = asyncio.ensure_future(self._clock.sleep(delay))
        waiter = asyncio.ensure_future(self._stop.wait())
        try:
            await asyncio.wait({sleeper, waiter}, return_when=asyncio.FIRST_COMPLETED)
        finally:
            for task in (sleeper, waiter):
                task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await asyncio.gather(sleeper, waiter, return_exceptions=True)
