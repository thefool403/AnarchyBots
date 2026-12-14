"""The asynchronous client: :class:`AsyncAnarchyClient`.

>>> async with AsyncAnarchyClient(token=TOKEN) as bot:          # doctest: +SKIP
...     identity = await bot.me()
...     await bot.send_message(thread_id="48213", content="Hello from Python!")

One client = one bot: it owns its credentials, HTTP connection pool, rate-limit state, retry/idempotency
tracker, media allow-list and (lazily) its storage. Nothing is shared between clients unless you pass the same
object to both on purpose (a ``rate_limit_backend`` / ``ip_coordinator`` / ``storage``), and **nothing is read
from the environment** unless you pass an ``EnvCredentialProvider`` or call ``ClientConfig.from_env()``.

Unofficial SDK; the official reference is https://api.anarchyapps.org/developers/bots.
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Any, NoReturn, Self, TypeVar

from AnarchyBots.auth import StaticCredentialProvider
from AnarchyBots.capabilities import BotCapabilities
from AnarchyBots.exceptions import ClosedClientError
from AnarchyBots.media import aread_media_source
from AnarchyBots.rate_limits import RateLimiter
from AnarchyBots.resources import (
    AsyncEventsResource,
    AsyncLiveResource,
    AsyncMediaResource,
    AsyncMessagesResource,
    AsyncProfileResource,
    AsyncThreadsResource,
    AsyncWebhooksResource,
)
from AnarchyBots.resources._context import DEFAULT_UPLOAD_CONTENT_TYPE_MODE, UploadContentTypeMode
from AnarchyBots.resources._flow import Operation, ReadMedia, Step, drive_async
from AnarchyBots.resources._ops import me_op, one
from AnarchyBots.resources._wiring import AsyncLimiterGate, build_wiring
from AnarchyBots.storage import create_storage
from AnarchyBots.transport import AsyncTransport
from AnarchyBots.utils.clock import Clock, SystemClock
from AnarchyBots.utils.sentinel import UNSET, _Unset  # pyright: ignore[reportPrivateUsage]

if TYPE_CHECKING:
    import ssl
    from collections.abc import Awaitable, Callable, Mapping, Sequence
    from types import TracebackType

    import httpx

    from AnarchyBots.auth import CredentialProvider, SecretToken
    from AnarchyBots.commands import Command, CommandApp, Group
    from AnarchyBots.config import ClientConfig
    from AnarchyBots.events import (
        ErrorHook,
        EventDispatcher,
        EventPoller,
        HandlerRegistration,
        MissedEvents,
        PollerError,
        PollerRegistry,
    )
    from AnarchyBots.events.ack import Acknowledgement
    from AnarchyBots.events.dispatcher import FailurePolicy, OverflowPolicy, SubmitResult
    from AnarchyBots.events.filters import Filter
    from AnarchyBots.events.types import Event
    from AnarchyBots.media import MediaCache, MediaSource, MediaUrlGuard
    from AnarchyBots.middleware import AsyncMiddlewareTransport
    from AnarchyBots.models import (
        BotIdentity,
        Button,
        ChatMessage,
        Embed,
        MediaUpload,
        Message,
    )
    from AnarchyBots.observability.logging import InstanceLogger
    from AnarchyBots.observability.metrics import MetricsRecorder
    from AnarchyBots.observability.tracing import Tracer
    from AnarchyBots.rate_limits import IPCoordinator, RateLimitBackend, RateLimitStats
    from AnarchyBots.resources._context import ClientContext
    from AnarchyBots.resources._flow import Flow
    from AnarchyBots.resources.results import SentMessage
    from AnarchyBots.runtime import BotRuntime, MiddlewareKind, RuntimeStats
    from AnarchyBots.storage import Storage
    from AnarchyBots.transport import PoolStats, RateLimitGate
    from AnarchyBots.webhook import WebhookResult
    from AnarchyBots.webhook.verify import WebhookSecret

__all__ = ["AsyncAnarchyClient"]

_NO_COPY = (
    "AsyncAnarchyClient cannot be copied or pickled: it owns a connection pool, credentials and rate-limit state "
    "that must never be shared between instances. Create a new client instead."
)

T = TypeVar("T")
F = TypeVar("F", bound="Callable[..., Any]")
_log = logging.getLogger("AnarchyBots.client")


class AsyncAnarchyClient:
    """Asynchronous client for **one** Anarchy bot (Developer or Community).

    Args:
        token: The bot token (``anb_...``, shown once when the bot was created). Exactly one of ``token`` /
            ``credentials`` is required; a token is held in a redacting :class:`~AnarchyBots.auth.SecretToken`
            and never appears in ``repr``, logs, URLs or exceptions.
        credentials: A :class:`~AnarchyBots.auth.CredentialProvider` (asked before every attempt, so a rotated
            token takes effect at once).
        config: A :class:`~AnarchyBots.config.ClientConfig` (defaults are safe; see ``docs/configuration.md``).
        bot_id: Optional known bot id; namespaces rate-limit buckets before ``GET /me`` has verified it.
        httpx_transport: Inject an ``httpx.AsyncBaseTransport`` (tests: ``httpx.MockTransport`` or
            ``FakeAnarchyServer.async_transport()``).
        rate_limiter / rate_limit_backend / ip_coordinator: Replace or configure client-side rate limiting
            (see :mod:`AnarchyBots.rate_limits`). Share one ``ip_coordinator`` between clients that use the same
            egress address; a Redis backend coordinates several workers of the same bot. Proxies must never be
            used to evade a shared quota.
        storage: A :class:`~AnarchyBots.storage.Storage` (cursor/dedup/queue/state). Default: built lazily from
            ``config.storage`` and closed with the client; an injected one is never closed by the client.
        hooks: Extra transport hook objects (``on_request`` / ``on_response`` / ``on_error`` / ``on_retry``).
        metrics / tracer: Opt-in telemetry (:mod:`AnarchyBots.observability`); disabled by default.
        logger: A stdlib logger or :class:`~AnarchyBots.observability.logging.InstanceLogger`; the SDK never
            configures global logging.
        clock: Injectable :class:`~AnarchyBots.utils.clock.Clock` (tests).
        media_cache: ``True`` or a :class:`~AnarchyBots.media.MediaCache` to reuse uploaded URLs for identical
            bytes (default: off).
        media_guard: A custom :class:`~AnarchyBots.media.MediaUrlGuard` (e.g. with an ``allowed_hosts`` list).
        upload_content_type: ``"sniffed"`` (default: the real image MIME type, as in the upstream curl examples)
            or ``"octet-stream"`` (what the official TypeScript client sends).
        tls_context: A verifying :class:`ssl.SSLContext` to **share** between many clients (one per process is
            enough): every ``httpx`` client otherwise builds its own, about 0.2 s of CPU and 650 KB each. It must use
            ``CERT_REQUIRED``, host-name checking and TLS >= 1.2 (``ssl.create_default_context()`` does) and cannot be
            combined with ``http.verify_tls=False``/a CA path; weaker contexts need ``NetworkConfig(admin_approved=True,
            allow_insecure_tls=True)``. The SDK never mutates, closes, logs or repr's it. Share it only between clients with
            the same ``http.http2`` setting (httpcore sets the ALPN list on the context when it connects). Ignored when
            ``httpx_transport`` is injected.
        middleware: *Request* middleware ``async def mw(spec, call_next) -> ApiResponse`` wrapped around every
            outgoing REST request (see :mod:`AnarchyBots.middleware`; guard-railed: a middleware can never read
            or change the credentials, retarget a request or change its body kind). Event and command middleware
            are added with :meth:`use`.

    Event handling (``on`` / ``command`` / ``button`` / ``run_polling`` / ``feed_webhook``) is provided by a
    lazily created :class:`~AnarchyBots.runtime.BotRuntime`; it is **async only**.

    Raises:
        ConfigurationError: no/invalid credentials, or an invalid configuration combination.
    """

    def __init__(
        self,
        token: str | SecretToken | None = None,
        *,
        credentials: CredentialProvider | None = None,
        config: ClientConfig | None = None,
        bot_id: str | None = None,
        httpx_transport: httpx.AsyncBaseTransport | None = None,
        rate_limiter: RateLimiter | RateLimitGate | None = None,
        rate_limit_backend: RateLimitBackend | None = None,
        ip_coordinator: IPCoordinator | None = None,
        storage: Storage | None = None,
        hooks: Sequence[object] | None = None,
        metrics: MetricsRecorder | None = None,
        tracer: Tracer | None = None,
        logger: logging.Logger | InstanceLogger | None = None,
        clock: Clock | None = None,
        media_cache: MediaCache | bool | None = None,
        media_guard: MediaUrlGuard | None = None,
        upload_content_type: UploadContentTypeMode = DEFAULT_UPLOAD_CONTENT_TYPE_MODE,
        middleware: Sequence[Any] | None = None,
        tls_context: ssl.SSLContext | None = None,
    ) -> None:
        self._clk: Clock = clock if clock is not None else SystemClock()
        self._metrics = metrics
        wiring = build_wiring(
            token=token,
            credentials=credentials,
            config=config,
            bot_id=bot_id,
            rate_limiter=rate_limiter,
            rate_limit_backend=rate_limit_backend,
            ip_coordinator=ip_coordinator,
            logger=logger,
            hooks=hooks,
            metrics=metrics,
            tracer=tracer,
            media_cache=media_cache,
            media_guard=media_guard,
            upload_content_type=upload_content_type,
            clock=self._clk,
            use_asyncio=True,
        )
        self._config = wiring.config
        self._wiring_ctx = wiring.ctx
        self._limiter: RateLimiter | RateLimitGate = wiring.limiter
        self._gate: AsyncLimiterGate | None = None
        gate: RateLimitGate
        if isinstance(wiring.limiter, RateLimiter):
            self._gate = AsyncLimiterGate(wiring.limiter)
            gate = self._gate
        else:
            gate = wiring.limiter
        self._owned_redis: Any = wiring.owned_redis
        self._storage_obj: Storage | None = storage
        self._owns_storage = False
        self._transport = AsyncTransport(
            wiring.config,
            wiring.credentials,
            bot_id_getter=lambda: self._wiring_ctx.bot_id,
            limiter=gate,
            httpx_transport=httpx_transport,
            tls_context=tls_context,
            hooks=wiring.hooks,
            clock=self._clk,
        )
        self._request_target: AsyncTransport | AsyncMiddlewareTransport = self._transport
        if middleware:
            from AnarchyBots.middleware import AsyncMiddlewareTransport

            self._request_target = AsyncMiddlewareTransport(self._transport, tuple(middleware))
        self._runtime: BotRuntime | None = None
        self._profile = AsyncProfileResource(self)
        self._messages = AsyncMessagesResource(self)
        self._threads = AsyncThreadsResource(self)
        self._media = AsyncMediaResource(self)
        self._events = AsyncEventsResource(self)
        self._webhooks = AsyncWebhooksResource(self)
        self._live = AsyncLiveResource(self)
        self._closed = False
        self._closing = False

    # ------------------------------------------------------------------ namespaces
    @property
    def profile(self) -> AsyncProfileResource:
        """Profile and gallery (``PATCH /me``, icon, cover, gallery)."""
        return self._profile

    @property
    def messages(self) -> AsyncMessagesResource:
        """Send, read, edit and delete messages."""
        return self._messages

    @property
    def threads(self) -> AsyncThreadsResource:
        """The chats the bot is in."""
        return self._threads

    @property
    def media(self) -> AsyncMediaResource:
        """Image uploads (``POST /media``)."""
        return self._media

    @property
    def events(self) -> AsyncEventsResource:
        """Poll the event queue; send a test ``ping``."""
        return self._events

    @property
    def webhooks(self) -> AsyncWebhooksResource:
        """Webhook diagnostics."""
        return self._webhooks

    @property
    def live(self) -> AsyncLiveResource:
        """Live-room REST calls (community bots)."""
        return self._live

    # ------------------------------------------------------------------ state
    @property
    def config(self) -> ClientConfig:
        """The (immutable) configuration of this client."""
        return self._config

    @property
    def bot_id(self) -> str | None:
        """The verified bot id once :meth:`me` succeeded, else the ``bot_id`` hint (or ``None``)."""
        return self._wiring_ctx.bot_id

    @property
    def identity(self) -> BotIdentity | None:
        """The cached ``GET /me`` result (``None`` before the first :meth:`me`)."""
        return self._wiring_ctx.identity

    @property
    def closed(self) -> bool:
        """Whether :meth:`aclose` was called."""
        return self._closed

    @property
    def rate_limiter(self) -> RateLimiter | RateLimitGate:
        """The client-side limiter in use (statistics: :meth:`rate_limit_stats`)."""
        return self._limiter

    def rate_limit_stats(self) -> RateLimitStats | None:
        """Usage statistics of the built-in limiter (``None`` if a custom gate was injected)."""
        limiter = self._limiter
        return limiter.stats() if isinstance(limiter, RateLimiter) else None

    def pool_stats(self) -> PoolStats:
        """HTTP connection-pool and request counters."""
        return self._transport.pool_stats()

    @property
    def clock(self) -> Clock:
        """The clock all local timing (limiter, retries, polling pauses) uses."""
        return self._clk

    @property
    def metrics(self) -> MetricsRecorder | None:
        """The opt-in metrics recorder passed to the constructor (``None`` = telemetry off)."""
        return self._metrics

    @property
    def storage(self) -> Storage:
        """This client's storage (cursors, dedup, state/leases, durable queue), built lazily from
        ``config.storage`` and closed with the client unless you injected it."""
        return self._storage()

    @property
    def poller_registry(self) -> PollerRegistry:
        """The guard that prevents two active pollers for this bot inside this client."""
        return self._ctx.poller_registry

    def __repr__(self) -> str:
        return (
            f"AsyncAnarchyClient(bot_id={self.bot_id!r}, base_url={self._config.http.base_url!r}, "
            f"closed={self._closed})"
        )

    # A copy would silently share the connection pool, credentials and rate-limit state with the
    # original (and pickling would try to serialise them): refuse both, loudly.
    def __copy__(self) -> NoReturn:
        raise TypeError(_NO_COPY)

    def __deepcopy__(self, memo: dict[int, Any]) -> NoReturn:
        raise TypeError(_NO_COPY)

    def __reduce__(self) -> NoReturn:
        raise TypeError(_NO_COPY)

    # ------------------------------------------------------------------ identity
    async def me(self) -> BotIdentity:
        """``GET /me``: the bot, its chats (``threadList``) and webhook health. Always calls the server and
        refreshes :attr:`identity`; it has a per-bot limit (``bot-read``): call it at start-up, not in a loop."""
        return await self._run(one(me_op(self._ctx)))

    async def capabilities(self, *, refresh: bool = False) -> BotCapabilities:
        """What this bot may do (kind, live rooms, read-all, events mode...), from the cached identity.

        Calls ``GET /me`` only if nothing is cached or ``refresh`` is set.
        """
        identity = self._ctx.identity
        if identity is None or refresh:
            identity = await self.me()
        return BotCapabilities.from_identity(identity)

    # ------------------------------------------------------------------ convenience
    async def send_message(
        self,
        thread_id: str | int,
        content: str | None = None,
        *,
        buttons: Sequence[Button | Mapping[str, Any] | tuple[str, str]] | None = None,
        embed: Embed | Mapping[str, Any] | None = None,
        image: str | MediaUpload | None = None,
        reply_to: str | int | None = None,
        idempotency_key: str | None = None,
    ) -> SentMessage:
        """Shortcut for :meth:`messages.send <AnarchyBots.resources.messages.AsyncMessagesResource.send>`."""
        return await self._messages.send(
            thread_id,
            content,
            buttons=buttons,
            embed=embed,
            image=image,
            reply_to=reply_to,
            idempotency_key=idempotency_key,
        )

    async def edit_message(
        self,
        thread_id: str | int,
        message_id: str | int,
        *,
        content: str | _Unset = UNSET,
        remove_buttons: bool | Sequence[str] | _Unset = UNSET,
    ) -> Message:
        """Shortcut for ``messages.edit``."""
        return await self._messages.edit(
            thread_id, message_id, content=content, remove_buttons=remove_buttons
        )

    async def delete_message(
        self, thread_id: str | int, message_id: str | int, *, missing_ok: bool = False
    ) -> bool:
        """Shortcut for ``messages.delete``."""
        return await self._messages.delete(thread_id, message_id, missing_ok=missing_ok)

    async def get_message(self, thread_id: str | int, message_id: str | int) -> ChatMessage:
        """Shortcut for ``messages.get``."""
        return await self._messages.get(thread_id, message_id)

    async def upload_media(self, source: MediaSource, *, use_cache: bool = True) -> MediaUpload:
        """Shortcut for ``media.upload``."""
        return await self._media.upload(source, use_cache=use_cache)

    # ------------------------------------------------------------------ events and commands (async only)
    @property
    def runtime(self) -> BotRuntime:
        """The event/command runtime of this client (created on first use; see :mod:`AnarchyBots.runtime`)."""
        if self._runtime is None:
            if self._closed:
                raise ClosedClientError(bot_id=self.bot_id)
            from AnarchyBots.runtime import BotRuntime

            self._runtime = BotRuntime(self)
        return self._runtime

    @property
    def dispatcher(self) -> EventDispatcher:
        """The bot's :class:`~AnarchyBots.events.EventDispatcher`."""
        return self.runtime.dispatcher

    @property
    def commands(self) -> CommandApp:
        """The bot's :class:`~AnarchyBots.commands.CommandApp` (commands, groups, buttons)."""
        return self.runtime.commands

    def configure_runtime(
        self,
        *,
        overflow: OverflowPolicy | None = None,
        failure_policy: FailurePolicy | None = None,
        shutdown_timeout: float | None = None,
        command_options: Mapping[str, Any] | None = None,
    ) -> None:
        """Set dispatcher/command options (``overflow``, ``failure_policy``, ``CommandApp`` keyword
        arguments such as ``prefixes=`` / ``enable_slash_style=``) **before** registering handlers."""
        self.runtime.configure(
            overflow=overflow,
            failure_policy=failure_policy,
            shutdown_timeout=shutdown_timeout,
            command_options=command_options,
        )

    def on(
        self,
        *types: str,
        filter: Filter | None = None,  # noqa: A002 - mirrors the decorator keyword of the dispatcher
    ) -> Callable[[F], F]:
        """Decorator: ``@bot.on("message") async def on_message(event): print(event.message.content)``.

        Handlers (sync or async) receive the typed event; no type (or ``"*"``) = every event. Unknown event
        types arrive as :class:`~AnarchyBots.events.UnknownEvent`. Delivery is at-least-once: de-duplication
        on ``event_id`` is built in, but make handlers idempotent.
        """
        return self.runtime.on(*types, filter=filter)

    def add_handler(
        self,
        handler: Callable[[Any], Awaitable[None] | None],
        *types: str,
        filter: Filter | None = None,  # noqa: A002
    ) -> HandlerRegistration:
        """Register ``handler`` without a decorator (returns the registration to ``remove_handler``)."""
        return self.runtime.add_handler(handler, *types, filter=filter)

    def remove_handler(self, registration: HandlerRegistration) -> bool:
        """Unregister a handler returned by :meth:`add_handler`."""
        return self.runtime.remove_handler(registration)

    def command(
        self,
        name: str | None = None,
        *,
        aliases: Sequence[str] = (),
        description: str | None = None,
        usage: str | None = None,
        cooldown: Any = None,
        permissions: Any = None,
        hidden: bool = False,
    ) -> Callable[[Callable[..., Any]], Command]:
        """``@bot.command("ping") async def ping(ctx): await ctx.reply("Pong!")`` (see :mod:`AnarchyBots.commands`).

        Application-side parsing of the commands Anarchy delivers (``event.command``) or of raw text for
        developer bots; it is **not** native slash-command registration.
        """
        return self.commands.command(
            name,
            aliases=aliases,
            description=description,
            usage=usage,
            cooldown=cooldown,
            permissions=permissions,
            hidden=hidden,
        )

    def group(
        self,
        name: str | None = None,
        *,
        aliases: Sequence[str] = (),
        description: str | None = None,
        usage: str | None = None,
        cooldown: Any = None,
        permissions: Any = None,
        hidden: bool = False,
    ) -> Callable[[Callable[..., Any]], Group]:
        """``@bot.group("mod")`` then ``@mod.command("warn")`` registers ``!mod warn``."""
        return self.commands.group(
            name,
            aliases=aliases,
            description=description,
            usage=usage,
            cooldown=cooldown,
            permissions=permissions,
            hidden=hidden,
        )

    def button(
        self, pattern: str, *, privileged: bool = False, authorizer: Any = None
    ) -> Callable[[F], F]:
        """``@bot.button("again")`` / ``@bot.button("vote-*")``: route button presses.

        A press carries no role: a ``privileged=True`` route needs an authorizer and **fails closed**
        without one.
        """
        return self.commands.button(pattern, privileged=privileged, authorizer=authorizer)

    def use(self, middleware: Any, *, kind: MiddlewareKind = "event") -> None:
        """Add a middleware ``(subject, call_next)``: ``kind`` is ``"event"`` (default), ``"command"``,
        ``"interaction"`` or ``"request"`` (see :mod:`AnarchyBots.middleware` for the execution order)."""
        self.runtime.use(middleware, kind=kind)

    def use_request(self, middleware: Any, *, extra_allowed_headers: Sequence[str] = ()) -> None:
        """Add a request middleware ``async def mw(spec, call_next)`` around every outgoing REST call.

        It can add allow-listed headers or observe/replace the response, but never read or change the
        credentials, the origin, the method/path or the body kind (violations raise before anything is sent).
        """
        from AnarchyBots.middleware import AsyncMiddlewareTransport

        target = self._request_target
        if not isinstance(target, AsyncMiddlewareTransport):
            target = AsyncMiddlewareTransport(
                self._transport, (), extra_allowed_headers=tuple(extra_allowed_headers)
            )
            self._request_target = target
        target.use(middleware)

    def on_error(self, hook: ErrorHook) -> ErrorHook:
        """Register ``hook(EventError)`` for failed handlers/middleware, timeouts and drops (decorator)."""
        return self.runtime.on_error(hook)

    def on_poll_error(
        self, hook: Callable[[PollerError], Awaitable[None] | None]
    ) -> Callable[[PollerError], Awaitable[None] | None]:
        """Register ``hook(PollerError)`` for failed polls / cursor writes (decorator)."""
        return self.runtime.on_poll_error(hook)

    def on_missed(
        self, hook: Callable[[MissedEvents], Awaitable[None] | None]
    ) -> Callable[[MissedEvents], Awaitable[None] | None]:
        """Register ``hook(MissedEvents)`` for ``missed: true`` pages (events lost upstream; never silent)."""
        return self.runtime.on_missed(hook)

    def on_message_deleted(self, purger: Any) -> Any:
        """Register a content purger for ``message.deleted`` (delete your stored copy; the SDK stores none)."""
        return self.runtime.on_message_deleted(purger)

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
        """Start long polling in the background (see :meth:`BotRuntime.start_polling
        <AnarchyBots.runtime.BotRuntime.start_polling>`); refuses a bot that receives events by webhook."""
        return await self.runtime.start_polling(
            wait=wait,
            limit=limit,
            types=types,
            after=after,
            persist_cursor=persist_cursor,
            lease=lease,
            lease_ttl=lease_ttl,
        )

    async def wait_polling(self) -> None:
        """Wait for the polling worker to end (re-raises its terminal error)."""
        await self.runtime.wait_polling()

    async def stop_polling(self, timeout: float | None = 30.0, *, drain: bool = True) -> None:  # noqa: ASYNC109
        """Stop the polling worker gracefully (idempotent)."""
        if self._runtime is not None:
            await self._runtime.stop_polling(timeout, drain=drain)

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
        """Poll until cancelled or a terminal error, then shut down gracefully: ``asyncio.run(bot.run_polling())``."""
        await self.runtime.run_polling(
            wait=wait,
            limit=limit,
            types=types,
            after=after,
            persist_cursor=persist_cursor,
            lease=lease,
            lease_ttl=lease_ttl,
        )

    async def feed_event(
        self, event: Event | Mapping[str, Any], *, ack: Acknowledgement | None = None
    ) -> SubmitResult:
        """Hand one event you obtained yourself to the dispatcher (duplicates and other bots' events are refused).

        ``ack=EventCompletion()`` lets you await the *handling* of the event before you acknowledge it in your
        own durable source (see :meth:`AnarchyBots.runtime.BotRuntime.feed_event`).
        """
        return await self.runtime.feed_event(event, ack=ack)

    async def feed_webhook(
        self,
        raw_body: bytes,
        headers: Mapping[str, str],
        *,
        secrets: Sequence[WebhookSecret] | None = None,
    ) -> WebhookResult:
        """Verify + de-duplicate + durably enqueue one webhook delivery; handlers run out of band.

        Return ``result.status`` / ``result.body`` from your endpoint immediately (Anarchy waits 5 s).
        """
        return await self.runtime.feed_webhook(raw_body, headers, secrets=secrets)

    def runtime_stats(self) -> RuntimeStats | None:
        """Counters of the event runtime (``None`` if it was never used)."""
        return self._runtime.stats() if self._runtime is not None else None

    # ------------------------------------------------------------------ credentials
    def replace_token(self, token: str | SecretToken) -> None:
        """Use a new token from the next request on (e.g. after rotating it in *Settings > Developers*).

        The cached identity is dropped (the new token may belong to another bot) and nothing else is shared with
        other clients. In-flight requests finish with the old token.
        """
        provider = StaticCredentialProvider(token)
        self._transport.replace_credentials(provider)
        self._ctx.clear_identity()
        self._ctx.log.add_secrets([provider.get_token()])

    # ------------------------------------------------------------------ lifecycle
    async def aclose(self, *, grace: float = 0.0) -> None:
        """Close the HTTP pool (waiting up to ``grace`` seconds for in-flight requests) and owned resources.

        Idempotent. After closing, every call raises :class:`~AnarchyBots.exceptions.ClosedClientError`.
        """
        if self._closed or self._closing:
            return
        self._closing = True
        try:
            runtime = self._runtime
            if runtime is not None:
                # Stop polling / webhook workers / the dispatcher first: handlers may still be sending messages.
                await runtime.aclose(grace if grace > 0 else None)
        finally:
            self._closed = True
            self._ctx.closed = True
            try:
                await self._transport.aclose(grace=grace)
            finally:
                try:
                    if self._gate is not None:
                        await self._gate.drain()
                finally:
                    try:
                        if self._owned_redis is not None:
                            await self._owned_redis.aclose()
                    finally:
                        if self._owns_storage and self._storage_obj is not None:
                            await self._storage_obj.aclose()

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        await self.aclose()

    # ------------------------------------------------------------------ internals (resources)
    @property
    def _ctx(self) -> ClientContext:
        return self._wiring_ctx

    @property
    def _clock(self) -> Clock:
        return self._clk

    def _storage(self) -> Storage:
        """The client's storage (cursor/dedup/queue/state); built lazily from ``config.storage``."""
        if self._closed:
            raise ClosedClientError(bot_id=self.bot_id)
        if self._storage_obj is None:
            events = self._config.events
            self._storage_obj = create_storage(
                self._config.storage,
                clock=self._clk,
                dedup_ttl=events.dedup_ttl,
                dedup_capacity=events.dedup_capacity,
            )
            self._owns_storage = True
        return self._storage_obj

    async def _verified_bot_id(self) -> str:
        identity = self._ctx.identity
        if identity is None:
            identity = await self.me()
        return identity.bot.bot_id

    async def _run(self, flow: Flow[T]) -> T:
        self._ctx.ensure_open()
        return await drive_async(flow, self._execute)

    async def _execute(self, step: Step) -> Any:
        if isinstance(step, Operation):
            response = await self._request_target.request(step.spec)
            return step.parse(response)
        assert isinstance(step, ReadMedia)  # noqa: S101 - exhaustive: Step is Operation | ReadMedia
        return await aread_media_source(
            step.source, max_bytes=step.max_bytes, base_dir=step.base_dir
        )
