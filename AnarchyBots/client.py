"""The synchronous client: :class:`AnarchyClient`.

>>> with AnarchyClient(token=TOKEN) as bot:          # doctest: +SKIP
...     identity = bot.me()
...     bot.send_message(thread_id="48213", content="Hello from Python!")

It has exactly the same REST functionality and semantics as :class:`~AnarchyBots.AnarchyClient` (both are thin
drivers of the same sans-IO operations) and is thread-safe. It never uses ``asyncio`` and never needs an event loop.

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
from AnarchyBots.events.dedup import EventDeduplicator
from AnarchyBots.exceptions import ClosedClientError, ConfigurationError, WebhookModeError
from AnarchyBots.media import read_media_source
from AnarchyBots.rate_limits import RateLimiter
from AnarchyBots.resources import (
    EventsResource,
    LiveResource,
    MediaResource,
    MessagesResource,
    ProfileResource,
    ThreadsResource,
    WebhooksResource,
)
from AnarchyBots.resources._context import DEFAULT_UPLOAD_CONTENT_TYPE_MODE, UploadContentTypeMode
from AnarchyBots.resources._flow import Operation, ReadMedia, Step, drive_sync
from AnarchyBots.resources._ops import me_op, one
from AnarchyBots.resources._wiring import build_wiring
from AnarchyBots.storage import create_storage
from AnarchyBots.transport import Transport
from AnarchyBots.utils.clock import Clock, SystemClock
from AnarchyBots.utils.sentinel import UNSET, _Unset  # pyright: ignore[reportPrivateUsage]

if TYPE_CHECKING:
    import ssl
    from collections.abc import Callable, Mapping, Sequence
    from types import TracebackType

    import httpx

    from AnarchyBots.auth import CredentialProvider, SecretToken
    from AnarchyBots.config import ClientConfig
    from AnarchyBots.events import PollerRegistry
    from AnarchyBots.events.types import Event
    from AnarchyBots.media import MediaCache, MediaSource, MediaUrlGuard
    from AnarchyBots.middleware import MiddlewareTransport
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
    from AnarchyBots.storage import Storage
    from AnarchyBots.transport import PoolStats, RateLimitGate

__all__ = ["AnarchyClient"]

_NO_COPY = (
    "AnarchyClient cannot be copied or pickled: it owns a connection pool, credentials and rate-limit state "
    "that must never be shared between instances. Create a new client instead."
)


def _supports_sync(limiter: RateLimiter) -> bool:
    ip_backend = limiter.ip_coordinator.backend or limiter.backend
    return limiter.backend.supports_sync and ip_backend.supports_sync


T = TypeVar("T")
_log = logging.getLogger("AnarchyBots.client")


class AnarchyClient:
    """Synchronous client for **one** Anarchy bot (Developer or Community).

    Args:
        token: The bot token (``anb_...``, shown once when the bot was created). Exactly one of ``token`` /
            ``credentials`` is required; a token is held in a redacting :class:`~AnarchyBots.auth.SecretToken`
            and never appears in ``repr``, logs, URLs or exceptions.
        credentials: A :class:`~AnarchyBots.auth.CredentialProvider` (asked before every attempt, so a rotated
            token takes effect at once).
        config: A :class:`~AnarchyBots.config.ClientConfig` (defaults are safe; see ``docs/configuration.md``).
        bot_id: Optional known bot id; namespaces rate-limit buckets before ``GET /me`` has verified it.
        httpx_transport: Inject an ``httpx.BaseTransport`` (tests: ``httpx.MockTransport`` or
            ``FakeAnarchyServer.sync_transport()``).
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
        middleware: *Request* middleware ``def mw(spec, call_next) -> ApiResponse`` wrapped around every outgoing
            REST request (see :mod:`AnarchyBots.middleware`; guard-railed: it can never read or change the
            credentials, retarget a request or change its body kind).

    The synchronous client covers REST plus polling iteration (``for event in bot.events.stream()`` and
    :meth:`run_polling`). The dispatcher, command framework, webhook workers and live audio are **async only**:
    use :class:`~AnarchyBots.async_client.AsyncAnarchyClient` for them. It never uses ``asyncio``.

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
        httpx_transport: httpx.BaseTransport | None = None,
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
            use_asyncio=False,
        )
        self._config = wiring.config
        self._wiring_ctx = wiring.ctx
        self._limiter: RateLimiter | RateLimitGate = wiring.limiter
        if isinstance(wiring.limiter, RateLimiter) and not _supports_sync(wiring.limiter):
            raise ConfigurationError(
                "the synchronous AnarchyClient needs a rate-limit backend that supports blocking calls "
                "(MemoryBackend, or a RedisBackend built on the synchronous redis client); "
                "use AsyncAnarchyClient with an asyncio Redis backend"
            )
        self._owned_redis: Any = wiring.owned_redis
        self._storage_obj: Storage | None = storage
        self._owns_storage = False
        self._transport = Transport(
            wiring.config,
            wiring.credentials,
            bot_id_getter=lambda: self._wiring_ctx.bot_id,
            limiter=wiring.limiter,
            httpx_transport=httpx_transport,
            tls_context=tls_context,
            hooks=wiring.hooks,
            clock=self._clk,
        )
        self._request_target: Transport | MiddlewareTransport = self._transport
        if middleware:
            from AnarchyBots.middleware import MiddlewareTransport

            self._request_target = MiddlewareTransport(self._transport, tuple(middleware))
        self._profile = ProfileResource(self)
        self._messages = MessagesResource(self)
        self._threads = ThreadsResource(self)
        self._media = MediaResource(self)
        self._events = EventsResource(self)
        self._webhooks = WebhooksResource(self)
        self._live = LiveResource(self)
        self._closed = False

    # ------------------------------------------------------------------ namespaces
    @property
    def profile(self) -> ProfileResource:
        """Profile and gallery (``PATCH /me``, icon, cover, gallery)."""
        return self._profile

    @property
    def messages(self) -> MessagesResource:
        """Send, read, edit and delete messages."""
        return self._messages

    @property
    def threads(self) -> ThreadsResource:
        """The chats the bot is in."""
        return self._threads

    @property
    def media(self) -> MediaResource:
        """Image uploads (``POST /media``)."""
        return self._media

    @property
    def events(self) -> EventsResource:
        """Poll the event queue; send a test ``ping``."""
        return self._events

    @property
    def webhooks(self) -> WebhooksResource:
        """Webhook diagnostics."""
        return self._webhooks

    @property
    def live(self) -> LiveResource:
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
        """Whether :meth:`close` was called."""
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
        """This client storage (cursors, dedup, state/leases, durable queue), built lazily from
        ``config.storage`` and closed with the client unless you injected it."""
        return self._storage()

    @property
    def poller_registry(self) -> PollerRegistry:
        """The guard that prevents two active pollers for this bot inside this client."""
        return self._ctx.poller_registry

    def __repr__(self) -> str:
        return (
            f"AnarchyClient(bot_id={self.bot_id!r}, base_url={self._config.http.base_url!r}, "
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
    def me(self) -> BotIdentity:
        """``GET /me``: the bot, its chats (``threadList``) and webhook health. Always calls the server and
        refreshes :attr:`identity`; it has a per-bot limit (``bot-read``): call it at start-up, not in a loop."""
        return self._run(one(me_op(self._ctx)))

    def capabilities(self, *, refresh: bool = False) -> BotCapabilities:
        """What this bot may do (kind, live rooms, read-all, events mode...), from the cached identity.

        Calls ``GET /me`` only if nothing is cached or ``refresh`` is set.
        """
        identity = self._ctx.identity
        if identity is None or refresh:
            identity = self.me()
        return BotCapabilities.from_identity(identity)

    # ------------------------------------------------------------------ convenience
    def send_message(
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
        """Shortcut for :meth:`messages.send <AnarchyBots.resources.messages.MessagesResource.send>`."""
        return self._messages.send(
            thread_id,
            content,
            buttons=buttons,
            embed=embed,
            image=image,
            reply_to=reply_to,
            idempotency_key=idempotency_key,
        )

    def edit_message(
        self,
        thread_id: str | int,
        message_id: str | int,
        *,
        content: str | _Unset = UNSET,
        remove_buttons: bool | Sequence[str] | _Unset = UNSET,
    ) -> Message:
        """Shortcut for ``messages.edit``."""
        return self._messages.edit(
            thread_id, message_id, content=content, remove_buttons=remove_buttons
        )

    def delete_message(
        self, thread_id: str | int, message_id: str | int, *, missing_ok: bool = False
    ) -> bool:
        """Shortcut for ``messages.delete``."""
        return self._messages.delete(thread_id, message_id, missing_ok=missing_ok)

    def get_message(self, thread_id: str | int, message_id: str | int) -> ChatMessage:
        """Shortcut for ``messages.get``."""
        return self._messages.get(thread_id, message_id)

    def upload_media(self, source: MediaSource, *, use_cache: bool = True) -> MediaUpload:
        """Shortcut for ``media.upload``."""
        return self._media.upload(source, use_cache=use_cache)

    # ------------------------------------------------------------------ middleware and polling loop
    def use_request(self, middleware: Any, *, extra_allowed_headers: Sequence[str] = ()) -> None:
        """Add a request middleware ``def mw(spec, call_next)`` around every outgoing REST call.

        It can add allow-listed headers or observe/replace the response, but never read or change the
        credentials, the origin, the method/path or the body kind (violations raise before anything is sent).
        """
        from AnarchyBots.middleware import MiddlewareTransport

        target = self._request_target
        if not isinstance(target, MiddlewareTransport):
            target = MiddlewareTransport(
                self._transport, (), extra_allowed_headers=tuple(extra_allowed_headers)
            )
            self._request_target = target
        target.use(middleware)

    def run_polling(
        self,
        handler: Callable[[Event], None],
        *,
        wait: int | None = None,
        limit: int | None = None,
        types: Sequence[str] | None = None,
        after: str | None = None,
        persist_cursor: bool = True,
        should_stop: Callable[[], bool] | None = None,
        on_error: Callable[[Event, Exception], None] | None = None,
        raise_errors: bool = False,
    ) -> None:
        """Blocking polling loop: call ``handler(event)`` for every event (no event loop, no threads).

        The same rules as ``events.stream()``: queue activation, jittered pause after fast empty pages, back-off
        on 429/5xx/network errors, ``invalid_cursor`` recovery, and a **stop with the error** on
        ``invalid_token``. The cursor is stored only after the handler finished the events of a page
        (at-least-once: make the handler idempotent; events are de-duplicated on ``event_id`` in memory).

        Args:
            handler: ``def handler(event)``; it receives typed events (``UnknownEvent`` for new types).
            should_stop: Checked between polls (set a flag from a signal handler).
            on_error: ``on_error(event, exception)`` for a handler that raised (the event is then acknowledged
                so one poison event cannot stall the bot).
            raise_errors: Re-raise the handler exception instead: the loop stops and the failed page stays
                unacknowledged (it is delivered again after a restart).

        Raises:
            WebhookModeError: the bot receives events by webhook; polling is refused (nothing is polled).
        """
        identity = self._ctx.identity or self.me()
        bot_id = identity.bot.bot_id
        if identity.bot.uses_webhook:
            raise WebhookModeError(
                "this bot receives its events by webhook (eventsMode='webhook'); polling would be "
                "refused with 409 webhook_mode. Remove the webhook in the app/portal to poll.",
                bot_id=bot_id,
            )
        events = self._config.events
        seen = EventDeduplicator(events.dedup_capacity, events.dedup_ttl, clock=self._clk)
        for event in self.events.stream(
            after=after,
            wait=wait,
            limit=limit,
            types=types,
            persist_cursor=persist_cursor,
            should_stop=should_stop,
        ):
            if event.bot_id and event.bot_id != bot_id:
                _log.warning("ignoring an event addressed to a different bot (type=%s)", event.type)
                continue
            if seen.check_and_mark(event.event_id):
                continue
            try:
                handler(event)
            except Exception as exc:
                seen.forget_sync(event.event_id)
                if raise_errors:
                    raise
                _log.warning(
                    "handler failed for %s event %s: %s",
                    event.type,
                    event.event_id,
                    type(exc).__name__,
                )
                if on_error is not None:
                    try:
                        on_error(event, exc)
                    except Exception:
                        _log.exception("on_error callback raised; ignored")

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
    def close(self, *, grace: float = 0.0) -> None:
        """Close the HTTP pool (waiting up to ``grace`` seconds for in-flight requests) and owned resources.

        Idempotent. After closing, every call raises :class:`~AnarchyBots.exceptions.ClosedClientError`.
        """
        if self._closed:
            return
        self._closed = True
        self._ctx.closed = True
        try:
            self._transport.close(grace=grace)
        finally:
            try:
                if self._owned_redis is not None:
                    self._owned_redis.close()
            finally:
                if self._owns_storage and self._storage_obj is not None:
                    self._storage_obj.close()

    def __enter__(self) -> Self:
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        self.close()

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

    def _verified_bot_id(self) -> str:
        identity = self._ctx.identity
        if identity is None:
            identity = self.me()
        return identity.bot.bot_id

    def _run(self, flow: Flow[T]) -> T:
        self._ctx.ensure_open()
        return drive_sync(flow, self._execute)

    def _execute(self, step: Step) -> Any:
        if isinstance(step, Operation):
            response = self._request_target.request(step.spec)
            return step.parse(response)
        assert isinstance(step, ReadMedia)  # noqa: S101 - exhaustive: Step is Operation | ReadMedia
        return read_media_source(step.source, max_bytes=step.max_bytes, base_dir=step.base_dir)
