"""Per-client runtime glue: handlers, commands, middleware, polling and webhook intake in one object.

``BotRuntime`` composes, **for one client**, the pieces that already exist elsewhere:

* an :class:`~AnarchyBots.events.EventDispatcher` (bounded queue, per-thread ordering, failure-isolated
  handlers, de-duplication, deletion hooks),
* an :class:`~AnarchyBots.events.EventPoller` (long polling with cursor persistence driven by the ack
  strategy) over ``client.events.poll``,
* an optional :class:`~AnarchyBots.commands.CommandApp` (commands, groups, buttons, cooldowns, permissions),
* an optional webhook intake (:class:`~AnarchyBots.webhook.WebhookReceiver` + durable queue +
  :class:`~AnarchyBots.webhook.WebhookWorker`).

You rarely touch it directly: the async client exposes it through thin methods
(``@bot.on("message")``, ``@bot.command("ping")``, ``await bot.run_polling()``, ``await bot.feed_webhook(...)``).
Everything here is **per client** - there is no module-level state, so a hundred clients in one process never
share handlers, cursors, queues, dedup marks or tasks.

Delivery is **at least once**: the cursor only moves after the events of a page were handled
(``EventConfig.ack == "after_handle"``), a redelivered event is de-duplicated on its ``eventId``, and a handler
that raises is reported (error hooks) and the event acknowledged so one poison event cannot stall the bot
(``failure_policy="hold"`` keeps it unacknowledged instead). Nothing here claims exactly-once processing.

The runtime is *async only*: the dispatcher, the command framework and live audio run on an event loop. The
synchronous client offers REST plus ``for event in bot.events.stream()`` / ``bot.run_polling(handler)``.

Polling and webhook delivery are exclusive upstream (``409 webhook_mode``). Polling refuses to start for a bot
whose verified identity reports ``eventsMode == "webhook"`` and never retries ``webhook_mode``; switching the
mode needs the app/portal - there is no API for it.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Final, Literal

from AnarchyBots.commands import CommandApp, normalize_prefixes
from AnarchyBots.events import (
    DispatcherStats,
    EventDispatcher,
    EventPoller,
    PageSource,
    PollerConflictError,
    PollerStats,
    QueueSink,
    parse_event,
)
from AnarchyBots.events.types import Event
from AnarchyBots.exceptions import ClosedClientError, ConfigurationError, WebhookModeError
from AnarchyBots.utils.sentinel import UNSET
from AnarchyBots.webhook import WebhookReceiver, WebhookVerifier, WebhookWorker, WorkerStats

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Mapping, Sequence

    from AnarchyBots.async_client import AsyncAnarchyClient
    from AnarchyBots.config import EventConfig
    from AnarchyBots.events.ack import Acknowledgement
    from AnarchyBots.events.dispatcher import (
        ErrorHook,
        FailurePolicy,
        HandlerRegistration,
        OverflowPolicy,
        SubmitResult,
    )
    from AnarchyBots.events.filters import Filter
    from AnarchyBots.events.poller import MissedEvents, PollerError
    from AnarchyBots.models import BotIdentity
    from AnarchyBots.storage.protocols import EventQueue
    from AnarchyBots.webhook import WebhookResult
    from AnarchyBots.webhook.verify import WebhookSecret

__all__ = ["BotRuntime", "MiddlewareKind", "RuntimeStats"]

MiddlewareKind = Literal["event", "command", "interaction", "request"]

_LOG: Final = logging.getLogger("AnarchyBots.runtime")
_DEFAULT_SHUTDOWN_TIMEOUT: Final = 10.0
_MIN_DEDUP_TTL: Final = 3600.0


@dataclass(frozen=True, slots=True)
class RuntimeStats:
    """A snapshot of one client's runtime (counters only; never chat content)."""

    polling: bool
    handlers: int
    dispatcher: DispatcherStats | None = None
    poller: PollerStats | None = None
    worker: WorkerStats | None = None


class _ClientPages(PageSource):
    """Adapts ``client.events.poll`` to the poller's page-source protocol."""

    def __init__(self, client: AsyncAnarchyClient) -> None:
        self._client = client

    async def fetch(self, after: str | None, wait: int, limit: int, types: Sequence[str]) -> Any:
        return await self._client.events.poll(
            after=UNSET if after is None else after, wait=wait, limit=limit, types=types
        )


def _override_events(
    base: EventConfig, wait: int | None, limit: int | None, types: Sequence[str] | None
) -> EventConfig:
    update: dict[str, object] = {}
    if wait is not None:
        update["wait"] = wait
    if limit is not None:
        update["limit"] = limit
    if types is not None:
        update["types"] = tuple(types)
    return base.model_copy(update=update) if update else base


def _consume_exception(task: asyncio.Task[None]) -> None:
    """Mark a finished worker task as observed (its error is raised by ``wait_polling``)."""
    if not task.cancelled():
        task.exception()


async def _maybe_await(value: object) -> None:
    if asyncio.iscoroutine(value) or isinstance(value, asyncio.Future):
        await value


class BotRuntime:
    """Event handling, commands and delivery plumbing of **one** :class:`AsyncAnarchyClient`.

    Created lazily by ``client.runtime`` (the first ``on`` / ``command`` / ``start_polling`` ... call).

    Args:
        client: The client this runtime serves (it is the only thing the runtime ever talks to).
        overflow: What the dispatcher does when its bounded queue is full (``"block"`` = backpressure).
        failure_policy: ``"ack_and_report"`` (default) or ``"hold"`` (see the module docstring).
        shutdown_timeout: Seconds :meth:`aclose` waits for in-flight handlers before cancelling them.
    """

    def __init__(
        self,
        client: AsyncAnarchyClient,
        *,
        overflow: OverflowPolicy = "block",
        failure_policy: FailurePolicy = "ack_and_report",
        shutdown_timeout: float = _DEFAULT_SHUTDOWN_TIMEOUT,
        command_options: Mapping[str, Any] | None = None,
    ) -> None:
        if shutdown_timeout < 0:
            raise ConfigurationError("shutdown_timeout must be >= 0")
        self.client = client
        self._overflow: OverflowPolicy = overflow
        self._failure_policy: FailurePolicy = failure_policy
        self._shutdown_timeout = shutdown_timeout
        self._command_options: dict[str, Any] = dict(command_options or {})

        self._dispatcher: EventDispatcher | None = None
        self._commands: CommandApp | None = None
        self._commands_attached = False
        self._bound = False
        self._lock = asyncio.Lock()

        self._poller: EventPoller | None = None
        self._poller_task: asyncio.Task[None] | None = None
        self._receiver: WebhookReceiver | None = None
        self._worker: WebhookWorker | None = None
        self._worker_queue: EventQueue | None = None

        self._poll_error_hooks: list[Callable[[PollerError], Awaitable[None] | None]] = []
        self._missed_hooks: list[Callable[[MissedEvents], Awaitable[None] | None]] = []
        self._invalid_cursor_hooks: list[Callable[[str | None], Awaitable[None] | None]] = []
        self._closed = False

    def __repr__(self) -> str:
        return (
            f"BotRuntime(bot_id={self.client.bot_id!r}, polling={self.polling}, "
            f"handlers={self._handler_count()})"
        )

    # ------------------------------------------------------------------ components
    @property
    def dispatcher(self) -> EventDispatcher:
        """The bot's event dispatcher (created on first use; its ``bot_id`` is bound once verified)."""
        self._ensure_open()
        if self._dispatcher is None:
            client = self.client
            identity = client.identity
            self._dispatcher = EventDispatcher(
                client.config.events,
                bot_id=identity.bot.bot_id if identity is not None else None,
                clock=client.clock,
                metrics=client.metrics,
                overflow=self._overflow,
                failure_policy=self._failure_policy,
            )
        return self._dispatcher

    @property
    def commands(self) -> CommandApp:
        """The bot's command app (created on first use and attached to the dispatcher at start-up)."""
        self._ensure_open()
        if self._commands is None:
            self._commands = CommandApp(
                self.client, clock=self.client.clock, **self._command_options
            )
            if self._bound:
                self._attach_commands()
        return self._commands

    @property
    def poller(self) -> EventPoller | None:
        """The most recent poller (``None`` before the first :meth:`start_polling`)."""
        return self._poller

    @property
    def polling(self) -> bool:
        """Whether a polling worker has been started and has not ended yet."""
        task = self._poller_task
        return task is not None and not task.done()

    @property
    def webhook_receiver(self) -> WebhookReceiver | None:
        """The webhook receiver once :meth:`feed_webhook` created it (use it to rotate secrets)."""
        return self._receiver

    def configure(
        self,
        *,
        overflow: OverflowPolicy | None = None,
        failure_policy: FailurePolicy | None = None,
        shutdown_timeout: float | None = None,
        command_options: Mapping[str, Any] | None = None,
    ) -> None:
        """Change runtime options **before** the dispatcher / command app exist.

        Raises:
            ConfigurationError: a handler was already registered (the dispatcher is built), or
                command options were given after the command app was created.
        """
        if (overflow is not None or failure_policy is not None) and self._dispatcher is not None:
            raise ConfigurationError(
                "configure(overflow=..., failure_policy=...) must be called before the first "
                "handler is registered"
            )
        if command_options is not None and self._commands is not None:
            raise ConfigurationError(
                "configure(command_options=...) must be called before the first command is registered"
            )
        if overflow is not None:
            self._overflow = overflow
        if failure_policy is not None:
            self._failure_policy = failure_policy
        if shutdown_timeout is not None:
            if shutdown_timeout < 0:
                raise ConfigurationError("shutdown_timeout must be >= 0")
            self._shutdown_timeout = shutdown_timeout
        if command_options is not None:
            self._command_options = dict(command_options)

    # ------------------------------------------------------------------ registration
    def on(
        self,
        *types: str,
        filter: Filter | None = None,  # noqa: A002 - mirrors the public decorator keyword
    ) -> Callable[[Any], Any]:
        """Decorator: ``@bot.on("message")`` / ``@bot.on("message", "interaction", filter=by_thread("1"))``.

        Handlers may be sync or async; they receive the typed event. No type (or ``"*"``) = every event.
        """
        return self.dispatcher.on(*types, filter=filter)

    def add_handler(
        self,
        handler: Callable[[Any], Awaitable[None] | None],
        *types: str,
        filter: Filter | None = None,  # noqa: A002
    ) -> HandlerRegistration:
        """Register ``handler`` without a decorator; returns the registration (``remove_handler``)."""
        return self.dispatcher.add_handler(handler, *types, filter=filter)

    def remove_handler(self, registration: HandlerRegistration) -> bool:
        """Unregister a handler returned by :meth:`add_handler`."""
        return self.dispatcher.remove_handler(registration)

    def on_error(self, hook: ErrorHook) -> ErrorHook:
        """Register ``hook(EventError)`` for handler/middleware failures, timeouts and drops (decorator)."""
        self.dispatcher.add_error_hook(hook)
        return hook

    def on_poll_error(
        self, hook: Callable[[PollerError], Awaitable[None] | None]
    ) -> Callable[[PollerError], Awaitable[None] | None]:
        """Register ``hook(PollerError)`` for failed polls, cursor writes and submits (decorator)."""
        self._poll_error_hooks.append(hook)
        return hook

    def on_missed(
        self, hook: Callable[[MissedEvents], Awaitable[None] | None]
    ) -> Callable[[MissedEvents], Awaitable[None] | None]:
        """Register ``hook(MissedEvents)`` called when the server reports ``missed: true`` (never silent)."""
        self._missed_hooks.append(hook)
        return hook

    def on_invalid_cursor(
        self, hook: Callable[[str | None], Awaitable[None] | None]
    ) -> Callable[[str | None], Awaitable[None] | None]:
        """Register ``hook(previous_cursor)`` called after an ``invalid_cursor`` recovery."""
        self._invalid_cursor_hooks.append(hook)
        return hook

    def on_message_deleted(self, purger: Any) -> Any:
        """Register a content purger for ``message.deleted``.

        ``purger`` is a :class:`~AnarchyBots.storage.protocols.MessageContentPurger` or a callable
        ``(bot_id, thread_id, message_id)`` (sync or async). The SDK stores no chat content; if your
        application keeps a copy, delete it here ("what you already received is yours").
        """
        self.dispatcher.add_purger(purger)
        return purger

    def use(self, middleware: Any, *, kind: MiddlewareKind = "event") -> None:
        """Add a middleware ``(subject, call_next)`` of the given ``kind``.

        ``"event"`` (default) wraps every event, ``"command"`` / ``"interaction"`` wrap the command app's
        invocations, ``"request"`` wraps outgoing REST requests (guard-railed: it can never read or change
        the credentials or retarget a request). Order: registration order inbound, reverse outbound.
        """
        if kind == "event":
            self.dispatcher.add_middleware(middleware)
        elif kind == "command":
            self.commands.use(middleware)
        elif kind == "interaction":
            self.commands.use_interaction(middleware)
        elif kind == "request":
            self.client.use_request(middleware)
        else:  # pragma: no cover - guarded by the Literal type
            raise ConfigurationError(f"unknown middleware kind {kind!r}")

    # ------------------------------------------------------------------ lifecycle helpers
    def _ensure_open(self) -> None:
        if self._closed:
            raise ClosedClientError("The bot runtime was closed", bot_id=self.client.bot_id)

    def _handler_count(self) -> int:
        return len(self._dispatcher._handlers) if self._dispatcher is not None else 0  # pyright: ignore[reportPrivateUsage]

    def _attach_commands(self) -> None:
        if self._commands is None or self._commands_attached:
            return
        app = self._commands
        identity = self.client.identity
        if identity is not None and "prefixes" not in self._command_options:
            own = identity.bot.command_prefix
            if own and own not in app.prefixes:
                app.prefixes = normalize_prefixes(
                    (own, *app.prefixes), enable_slash_style=app.enable_slash_style
                )
        app.attach(self.dispatcher)
        self._commands_attached = True

    async def prepare(self) -> BotIdentity:
        """Verify the bot (``GET /me`` once, then cached), bind its id to the dispatcher and commands, and
        start the dispatcher. Idempotent. Never trusts a caller-supplied bot id."""
        self._ensure_open()
        client = self.client
        identity = client.identity
        if identity is None:
            identity = await client.me()
        async with self._lock:
            self._ensure_open()
            dispatcher = self.dispatcher
            if dispatcher.bot_id not in (None, identity.bot.bot_id):
                raise ConfigurationError(
                    "the bot behind this client changed after handlers were bound; "
                    "create a new client for the other bot"
                )
            dispatcher.bot_id = identity.bot.bot_id
            if not self._bound:
                self._bound = True
                self._attach_commands()
            await dispatcher.start()
        return identity

    # ------------------------------------------------------------------ polling
    async def start_polling(
        self,
        *,
        wait: int | None = None,
        limit: int | None = None,
        types: Sequence[str] | None = None,
        after: str | None = None,
        persist_cursor: bool = True,
        lease: bool = True,
        lease_ttl: float = 60.0,
    ) -> EventPoller:
        """Start the long-polling worker in the background and return it.

        The worker feeds the dispatcher, persists the cursor in the client's storage only after the events of
        a page were handled, recovers from ``invalid_cursor``, reports ``missed``, backs off on 429/5xx/network
        errors and **stops with the error** on ``invalid_token`` (it can never be fixed by waiting). Terminal
        errors surface from :meth:`wait_polling` / :meth:`run_polling`.

        Args:
            wait / limit / types: Override ``EventConfig`` for this worker.
            after: ``None`` = continue from the stored cursor (or the newest event); ``"0"`` = everything kept.
            persist_cursor: Store the cursor in ``client.storage`` (memory/SQLite/Redis per ``StorageConfig``).
            lease: Also take a lease in ``client.storage.state`` so a *second process* sharing that storage
                cannot poll the same bot at the same time (it waits as a hot standby instead).
            lease_ttl: Lease lifetime in seconds (renewed every third of it).

        Raises:
            WebhookModeError: the verified identity says the bot receives events by webhook (raised locally,
                before any request; switching modes needs the app/portal).
            PollerConflictError: this client is already polling.
        """
        self._ensure_open()
        client = self.client
        identity = await self.prepare()
        bot = identity.bot
        if bot.uses_webhook:
            raise WebhookModeError(
                "this bot receives its events by webhook (eventsMode='webhook'); polling would be "
                "refused with 409 webhook_mode. Feed webhooks with feed_webhook(), or remove the "
                "webhook in the app/portal to poll.",
                bot_id=bot.bot_id,
            )
        if client.poller_registry.is_active(bot.bot_id) or self.polling:
            raise PollerConflictError(f"a poller is already running for this bot ({bot.bot_id})")

        config = _override_events(client.config.events, wait, limit, types)
        storage = client.storage
        sink: Any = self.dispatcher
        if config.ack == "on_enqueue":
            await self.start_queue_worker(storage.queue)
            sink = QueueSink(storage.queue, bot.bot_id)
        poller = EventPoller(
            _ClientPages(client),
            config,
            bot_id=bot.bot_id,
            sink=sink,
            cursor_store=storage.cursors if persist_cursor else None,
            initial_after=after,
            clock=client.clock,
            registry=client.poller_registry,
            lease_store=storage.state if lease else None,
            lease_ttl=lease_ttl,
            metrics=client.metrics,
            on_missed=self._fan_out_missed,
            on_invalid_cursor=self._fan_out_invalid_cursor,
            on_error=self._fan_out_poll_error,
        )
        self._poller = poller
        task = poller.start()
        task.add_done_callback(
            _consume_exception
        )  # a terminal error is delivered by wait_polling()
        self._poller_task = task
        return poller

    async def wait_polling(self) -> None:
        """Wait until the polling worker ended; re-raises its terminal error (if any).

        Cancelling the caller does **not** cancel the worker: call :meth:`stop_polling` for a graceful stop.
        """
        task = self._poller_task
        if task is not None:
            await asyncio.shield(task)

    async def stop_polling(self, timeout: float | None = 30.0, *, drain: bool = True) -> None:  # noqa: ASYNC109
        """Stop the polling worker gracefully (idempotent).

        With ``drain=True`` the dispatcher gets up to ``timeout`` seconds to finish what it already accepted,
        so the final cursor flush covers it; unfinished events stay unacknowledged and are re-delivered later.
        The dispatcher itself keeps running (``feed_event`` / webhooks / a later ``start_polling`` still work);
        :meth:`aclose` stops it.
        """
        poller = self._poller
        if poller is not None:
            await poller.stop(timeout, drain=drain)

    async def run_polling(
        self,
        *,
        wait: int | None = None,
        limit: int | None = None,
        types: Sequence[str] | None = None,
        after: str | None = None,
        persist_cursor: bool = True,
        lease: bool = True,
        lease_ttl: float = 60.0,
    ) -> None:
        """Poll until cancelled or a terminal error; shuts down gracefully when cancelled.

        ``asyncio.run(bot.run_polling())`` is a complete bot. Cancellation (Ctrl+C, ``task.cancel()``) stops
        the worker with a bounded drain and then re-raises ``CancelledError``.
        """
        await self.start_polling(
            wait=wait,
            limit=limit,
            types=types,
            after=after,
            persist_cursor=persist_cursor,
            lease=lease,
            lease_ttl=lease_ttl,
        )
        try:
            await self.wait_polling()
        except asyncio.CancelledError:
            await asyncio.shield(self.stop_polling(self._shutdown_timeout))
            raise

    # ------------------------------------------------------------------ push intake
    async def feed_event(
        self, event: Event | Mapping[str, Any], *, ack: Acknowledgement | None = None
    ) -> SubmitResult:
        """Hand one event to the dispatcher (``"accepted"`` / ``"duplicate"`` / ``"foreign"``).

        Use it for events you obtained yourself, e.g. from your own verified webhook endpoint or a test.
        Events addressed to another bot are refused; duplicates (same ``eventId``) are ignored.

        ``"accepted"`` only means *queued*. To acknowledge a message of your own durable source (a Redis
        stream, an outbox ...) after the event was **handled**, pass ``ack=EventCompletion()`` and ``await
        completion.wait()``; with ``configure(failure_policy="hold")`` a failed event settles as ``"held"``
        (do not acknowledge it) instead of ``"done"``. Duplicates and foreign events settle at once.
        """
        await self.prepare()
        parsed = event if isinstance(event, Event) else parse_event(event)
        return await self.dispatcher.submit(parsed, ack=ack)

    async def start_queue_worker(self, queue: EventQueue | None = None) -> WebhookWorker:
        """Drain a durable ``EventQueue`` (namespaced by this bot's verified id) into the dispatcher.

        Used for webhook delivery and for ``EventConfig(ack="on_enqueue")``. Default queue:
        ``client.storage.queue``. Idempotent for the same queue.
        """
        identity = await self.prepare()
        target = queue if queue is not None else self.client.storage.queue
        if self._worker is not None and self._worker.running:
            if self._worker_queue is target:
                return self._worker
            raise ConfigurationError("a queue worker for a different queue is already running")
        worker = WebhookWorker(
            target, identity.bot.bot_id, self.dispatcher, clock=self.client.clock
        )
        await worker.start()
        self._worker, self._worker_queue = worker, target
        return worker

    async def stop_queue_worker(self, timeout: float | None = 30.0) -> None:  # noqa: ASYNC109
        """Stop the queue worker started by :meth:`start_queue_worker` (idempotent). Events that were not
        finished stay in the durable queue and are delivered after the next start (at-least-once)."""
        worker = self._worker
        if worker is not None:
            await worker.stop(timeout)

    async def feed_webhook(
        self,
        raw_body: bytes,
        headers: Mapping[str, str],
        *,
        secrets: Sequence[WebhookSecret] | None = None,
    ) -> WebhookResult:
        """Verify, de-duplicate and durably enqueue one webhook delivery; handlers run out of band.

        ``raw_body`` must be the **raw** request body (before JSON parsing). Return
        ``result.status`` / ``result.body`` from your HTTP endpoint **at once**: Anarchy waits 5 s and never
        retries a timeout. A ``503`` means the event could not be stored durably - never acknowledge it.

        The signature secret comes from ``secrets`` (newest first; several allow rotation) or
        ``client.config.webhook.secrets``; it is used when the receiver is first created. Rotate later with
        ``bot.runtime.webhook_receiver.verifier.replace_secrets(...)``. The bot identity comes from the
        **verified body**, never from a header or route.

        Two operational notes: (1) ``secrets=`` is read **only on the first call**; later values are ignored,
        so use the rotation call above. (2) The first call verifies the bot with ``GET /me``; call
        ``await bot.runtime.prepare()`` at start-up so that request is not made inside the 5 s window.
        Also read the request body **with a size limit** (``config.webhook.max_body_bytes``, default 256 KiB):
        the receiver can only reject an oversized body after it is already in memory (the ``AnarchyBots.webhook``
        framework integrations do this for you).
        """
        identity = await self.prepare()
        receiver = self._receiver
        if receiver is None:
            receiver = self._build_receiver(identity.bot.bot_id, secrets)
            self._receiver = receiver
        await self.start_queue_worker()
        return await receiver.handle(raw_body, headers)

    def _build_receiver(
        self, bot_id: str, secrets: Sequence[WebhookSecret] | None
    ) -> WebhookReceiver:
        client = self.client
        cfg = client.config.webhook
        chosen: Sequence[WebhookSecret] = tuple(secrets) if secrets else cfg.secrets
        if not chosen:
            raise ConfigurationError(
                "feed_webhook needs the webhook secret: pass secrets=[...] or set "
                "ClientConfig.webhook.secrets (it is shown once when the bot is created)"
            )
        storage = client.storage
        verifier = WebhookVerifier(
            chosen,
            tolerance_seconds=cfg.tolerance_seconds,
            max_body_bytes=cfg.max_body_bytes,
            clock=client.clock,
        )
        return WebhookReceiver(
            verifier,
            bot_id=bot_id,
            dedup=storage.dedup,
            queue=storage.queue,
            clock=client.clock,
            dedup_ttl=max(_MIN_DEDUP_TTL, 2.0 * cfg.tolerance_seconds),
            require_https_proxy_header=cfg.require_https_proxy_header,
        )

    # ------------------------------------------------------------------ fan-out of poller callbacks
    async def _fan_out(self, hooks: Sequence[Callable[[Any], Any]], arg: Any, what: str) -> None:
        for hook in tuple(hooks):
            try:
                await _maybe_await(hook(arg))
            except asyncio.CancelledError:
                raise
            except Exception:
                _LOG.exception("%s hook raised; ignored", what)

    async def _fan_out_poll_error(self, error: PollerError) -> None:
        await self._fan_out(self._poll_error_hooks, error, "poll error")

    async def _fan_out_missed(self, missed: MissedEvents) -> None:
        _LOG.warning(
            "events were lost upstream (missed): cursor %s -> %s",
            missed.previous_cursor,
            missed.new_cursor,
        )
        await self._fan_out(self._missed_hooks, missed, "missed")

    async def _fan_out_invalid_cursor(self, previous: str | None) -> None:
        await self._fan_out(self._invalid_cursor_hooks, previous, "invalid cursor")

    # ------------------------------------------------------------------ introspection / shutdown
    def stats(self) -> RuntimeStats:
        """Counters of the dispatcher, poller and webhook worker (no chat content)."""
        return RuntimeStats(
            polling=self.polling,
            handlers=self._handler_count(),
            dispatcher=self._dispatcher.stats() if self._dispatcher is not None else None,
            poller=self._poller.stats() if self._poller is not None else None,
            worker=self._worker.stats if self._worker is not None else None,
        )

    async def aclose(self, timeout: float | None = None) -> None:  # noqa: ASYNC109
        """Stop polling, the queue worker, the webhook receiver and the dispatcher (idempotent).

        In-flight handlers get ``timeout`` seconds (default: ``shutdown_timeout``) before they are cancelled;
        everything is awaited, so no task outlives the call.
        """
        if self._closed:
            return
        self._closed = True
        limit = self._shutdown_timeout if timeout is None else timeout
        errors: list[BaseException] = []

        async def guarded(awaitable: Awaitable[object]) -> None:
            try:
                await awaitable
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                errors.append(exc)

        try:
            if self._poller is not None:
                await guarded(self._poller.stop(limit, drain=True))
            if self._worker is not None:
                await guarded(self._worker.stop(limit))
            if self._receiver is not None:
                await guarded(self._receiver.aclose(limit))
            if self._commands is not None and self._dispatcher is not None:
                self._commands.detach(self._dispatcher)
            if self._dispatcher is not None:
                await guarded(self._dispatcher.stop(limit))
        finally:
            task = self._poller_task
            if task is not None and not task.done():
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await task
        for exc in errors:
            _LOG.warning("error while closing the runtime: %s", type(exc).__name__)
