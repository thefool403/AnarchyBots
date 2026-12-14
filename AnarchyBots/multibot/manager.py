"""``MultiBotManager``: many bots in one process, each fully isolated, one supervised worker per bot.

What is shared, and what never is
---------------------------------
**Never shared** (each client owns its own): credentials, HTTP session and connection pool, per-bot rate-limit
buckets, event cursor, de-duplication, handlers, command registry, middleware, live sessions, tasks, metrics
context. The manager keeps no per-bot state of its own beyond the name/identity index and the worker's status.

**Shared on purpose** (and only because you ask the manager to build the clients with ``create_client``):

* one :class:`~AnarchyBots.rate_limits.IPCoordinator` - upstream charges ``bot-api-ip`` to the *egress
  address*, so bots behind one address must draw from one quota; the coordinator grants it fairly (FIFO),
  it never raises a limit. **Never** rotate proxies/addresses to get around a quota.
* optionally a rate-limit backend / a ``Storage`` (Redis, SQLite) so several *processes* coordinate; every key is
  namespaced by the bot's verified id.

Failure isolation: a crash, an ``invalid_token`` or a slow handler of one bot ends/restarts only that bot's
worker (see :mod:`AnarchyBots.multibot.worker`). Shutdown is bounded: workers drain for up to the deadline, then
everything is cancelled and awaited - no task or connection outlives :meth:`MultiBotManager.shutdown`.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import random
from typing import TYPE_CHECKING, Any, Final, Self

from AnarchyBots.async_client import AsyncAnarchyClient
from AnarchyBots.config import ClientConfig, StorageConfig
from AnarchyBots.exceptions import ClosedClientError, ConfigurationError
from AnarchyBots.multibot.config import ManagerConfig
from AnarchyBots.multibot.errors import DuplicateBotError
from AnarchyBots.multibot.registry import BotRegistry, ManagedBot
from AnarchyBots.multibot.status import ManagerStats, WorkerState, WorkerStatus
from AnarchyBots.multibot.worker import BotWorker
from AnarchyBots.rate_limits import IPCoordinator, MemoryBackend, RateLimiter
from AnarchyBots.storage import create_storage
from AnarchyBots.transport._httpx import build_default_tls_context
from AnarchyBots.utils.aio import wait_within
from AnarchyBots.utils.clock import Clock, SystemClock
from AnarchyBots.webhook import WebhookRouter

if TYPE_CHECKING:
    import ssl
    from collections.abc import Awaitable, Callable, Sequence
    from types import TracebackType

    import httpx

    from AnarchyBots.auth import CredentialProvider, SecretToken
    from AnarchyBots.models import BotIdentity
    from AnarchyBots.rate_limits import RateLimitBackend
    from AnarchyBots.storage import Storage
    from AnarchyBots.webhook.verify import WebhookSecret

__all__ = ["MultiBotManager"]

_LOG: Final = logging.getLogger("AnarchyBots.multibot")


class MultiBotManager(BotRegistry):
    """Registers clients, runs one supervised event worker per bot and shuts everything down gracefully.

    Args:
        config: Bounds and restart policy (:class:`ManagerConfig`).
        client_config: Default :class:`~AnarchyBots.config.ClientConfig` for ``create_client``.
        ip_coordinator: The shared address-level quota. Default: a manager-private one with its own in-memory
            backend, so *all* clients created by this manager draw from one ``bot-api-ip`` bucket.
        rate_limit_backend: Optional shared backend for the per-bot buckets (e.g. Redis, to coordinate several
            processes serving the same bots). Default: each client keeps a private in-memory backend.
        storage: Optional shared :class:`~AnarchyBots.storage.Storage` (cursors, de-dup, leases, durable queue)
            handed to every client that ``create_client`` builds, namespaced by verified bot id. Never closed
            by the manager. Default: each client builds its own in-memory storage.
        clock: Injected clock (tests).
        httpx_transport: Inject one ``httpx.AsyncBaseTransport`` for every created client (tests:
            ``FakeAnarchyServer.async_transport()``).
        tls_context: One verifying :class:`ssl.SSLContext` shared by **every** client ``create_client`` builds.
            Default: the manager builds ONE default context lazily (honouring ``http.verify_tls``) the first time a
            client opens real sockets, instead of each ``httpx`` client building its own (about 0.2 s of CPU and
            650 KB each). It is an instance attribute (never module state), is never
            closed or mutated, and is skipped for a client whose config disables verification, trusts another CA bundle
            or uses a different ``http.http2`` setting.
        rng: Random source for restart jitter (tests).
    """

    def __init__(
        self,
        config: ManagerConfig | None = None,
        *,
        client_config: ClientConfig | None = None,
        ip_coordinator: IPCoordinator | None = None,
        rate_limit_backend: RateLimitBackend | None = None,
        storage: Storage | None = None,
        clock: Clock | None = None,
        httpx_transport: httpx.AsyncBaseTransport | None = None,
        tls_context: ssl.SSLContext | None = None,
        rng: random.Random | None = None,
    ) -> None:
        self._cfg = config if config is not None else ManagerConfig()
        super().__init__(
            max_bots=self._cfg.max_bots,
            allow_duplicate_identities=self._cfg.allow_duplicate_identities,
        )
        self._clock: Clock = clock if clock is not None else SystemClock()
        self._client_config = client_config
        self._ip: IPCoordinator = (
            ip_coordinator
            if ip_coordinator is not None
            else IPCoordinator(name="manager", backend=MemoryBackend())
        )
        self._backend = rate_limit_backend
        self._injected_storage = storage
        self._own_storage: Storage | None = None
        self._httpx_transport = httpx_transport
        self._tls_context = tls_context
        self._tls_supplied = tls_context is not None
        self._rng = rng if rng is not None else random.Random()  # noqa: S311 - restart-delay jitter, not a security use  # nosec B311
        self._gate = asyncio.Semaphore(self._cfg.startup_concurrency)
        self._listeners: list[
            Callable[[str, str | None, BaseException], Awaitable[None] | None]
        ] = []
        self._router: WebhookRouter | None = None
        self._closed = False

    # ------------------------------------------------------------------ properties
    @property
    def config(self) -> ManagerConfig:
        return self._cfg

    @property
    def ip_coordinator(self) -> IPCoordinator:
        """The address-level quota shared by every client this manager builds."""
        return self._ip

    @property
    def closed(self) -> bool:
        return self._closed

    @property
    def storage(self) -> Storage:
        """Shared storage: the injected one, else a manager-owned in-memory one (used for the webhook router's
        de-duplication and durable queue)."""
        if self._injected_storage is not None:
            return self._injected_storage
        if self._own_storage is None:
            self._own_storage = create_storage(StorageConfig(), clock=self._clock)
        return self._own_storage

    @property
    def webhook_router(self) -> WebhookRouter:
        """Routes signed webhook deliveries to per-bot receivers (one unique route per bot).

        Receivers share the manager's :attr:`storage` (de-dup + durable queue), namespaced by the *verified*
        bot id; webhook-mode workers drain the same queue into their bot's dispatcher.
        """
        self._ensure_open()
        if self._router is None:
            store = self.storage
            self._router = WebhookRouter(dedup=store.dedup, queue=store.queue, clock=self._clock)
        return self._router

    def _ensure_open(self) -> None:
        if self._closed:
            raise ClosedClientError("The multi-bot manager was shut down")

    @property
    def tls_context(self) -> ssl.SSLContext | None:
        """The shared TLS context (``None`` until the first real-socket client is created)."""
        return self._tls_context

    def _shared_tls_context(self, config: ClientConfig | None) -> ssl.SSLContext | None:
        """The one context to hand to a new client, or ``None`` when it should build its own."""
        if self._tls_supplied:
            return self._tls_context  # the caller's explicit choice: the client validates it
        base = self._client_config if self._client_config is not None else ClientConfig()
        effective = config if config is not None else base
        if (
            effective.http.verify_tls != base.http.verify_tls
            or effective.http.http2 != base.http.http2
        ):
            # This client trusts something else, or speaks another HTTP version (httpcore sets the ALPN list on
            # the context when it connects, so clients with different ``http2`` must not share one): it builds
            # (or skips) its own context.
            return None
        if self._tls_context is None:
            self._tls_context = build_default_tls_context(base)  # None when verification is off
        return self._tls_context

    # ------------------------------------------------------------------ clients
    def create_client(
        self,
        name: str,
        token: str | SecretToken | None = None,
        *,
        credentials: CredentialProvider | None = None,
        config: ClientConfig | None = None,
        httpx_transport: httpx.AsyncBaseTransport | None = None,
        **client_kwargs: Any,
    ) -> AsyncAnarchyClient:
        """Build a client **owned by the manager** (closed on :meth:`remove` / :meth:`shutdown`) and register it.

        It gets its own credentials, HTTP pool, limiter state, cursor and handlers, plus the manager's shared
        ``IPCoordinator`` (and rate-limit backend / storage if configured). Extra keyword arguments go to
        :class:`~AnarchyBots.async_client.AsyncAnarchyClient`.
        """
        self._ensure_open()
        self._check_name(name)
        if name in self:
            raise DuplicateBotError(f"a bot named {name!r} is already registered")
        transport = httpx_transport if httpx_transport is not None else self._httpx_transport
        if transport is not None:
            client_kwargs["httpx_transport"] = transport
        elif "tls_context" not in client_kwargs:
            shared_tls = self._shared_tls_context(config)
            if shared_tls is not None:
                client_kwargs["tls_context"] = shared_tls
        if self._backend is not None:
            client_kwargs.setdefault("rate_limit_backend", self._backend)
        if self._injected_storage is not None:
            client_kwargs.setdefault("storage", self._injected_storage)
        client_kwargs.setdefault("ip_coordinator", self._ip)
        if "clock" not in client_kwargs and not isinstance(self._clock, SystemClock):
            client_kwargs["clock"] = self._clock
        client = AsyncAnarchyClient(
            token,
            credentials=credentials,
            config=config if config is not None else self._client_config,
            **client_kwargs,
        )
        try:
            self.add(name, client, owned=True)
        except BaseException:
            # nothing was sent yet, so there is nothing to await; drop the half-built client
            with contextlib.suppress(Exception):
                asyncio.get_running_loop().create_task(client.aclose())
            raise
        return client

    def add(self, name: str, client: AsyncAnarchyClient, *, owned: bool = False) -> ManagedBot:
        """Register an existing client (not closed by the manager unless ``owned=True``).

        A client built outside ``create_client`` uses whatever ``IPCoordinator`` it was given; if that is not
        this manager's one the shared address quota is **not** coordinated for it (warning, or
        ``ConfigurationError`` with ``ManagerConfig(require_shared_ip=True)``).
        """
        self._ensure_open()
        limiter = client.rate_limiter
        if isinstance(limiter, RateLimiter) and limiter.ip_coordinator is not self._ip:
            if self._cfg.require_shared_ip:
                raise ConfigurationError(
                    f"client {name!r} does not use the manager's shared IPCoordinator; build it with "
                    "manager.create_client(...) or pass ip_coordinator=manager.ip_coordinator"
                )
            _LOG.warning("client %r does not share the manager's IPCoordinator", name)
        return super().add(name, client, owned=owned)

    # ------------------------------------------------------------------ identity
    async def verify(self, name: str, *, refresh: bool = False) -> BotIdentity:
        """``GET /me`` for ``name`` (bounded by ``startup_concurrency``) and index the **server-reported** id.

        Raises:
            DuplicateBotError: another entry verified to the same bot (unless allowed).
        """
        self._ensure_open()
        entry = self.entry(name)
        identity = entry.client.identity
        if identity is None or refresh:
            async with self._gate:
                identity = await entry.client.me()
        self.bind_identity(name, identity)
        return identity

    async def verify_all(
        self, *, return_exceptions: bool = False
    ) -> dict[str, BotIdentity | BaseException]:
        """Verify every registered bot concurrently (bounded by ``startup_concurrency``)."""
        names = list(self.names)
        results = await asyncio.gather(*(self.verify(n) for n in names), return_exceptions=True)
        out: dict[str, BotIdentity | BaseException] = dict(zip(names, results, strict=True))
        if not return_exceptions:
            for value in out.values():
                if isinstance(value, BaseException):
                    raise value
        return out

    # ------------------------------------------------------------------ workers
    def _worker_for(self, entry: ManagedBot) -> BotWorker:
        if entry.worker is None:
            entry.worker = BotWorker(
                entry,
                self._cfg,
                clock=self._clock,
                startup_gate=self._gate,
                bind_identity=self.bind_identity,
                report_error=self._report_error,
                webhook_queue=lambda: self.storage.queue,
                rng=self._rng,
            )
        return entry.worker

    def start(self, name: str) -> WorkerStatus:
        """Start ``name``'s event worker in the background (verify, then poll - or drain its webhook queue).

        Returns at once; the worker verifies the bot, picks polling or webhook delivery from the **verified**
        ``eventsMode`` and supervises itself. Use :meth:`wait_ready` to wait until workers are up.
        """
        self._ensure_open()
        worker = self._worker_for(self.entry(name))
        worker.start()
        return worker.status()

    def start_all(self) -> None:
        """Start every registered bot's worker (start-up ``GET /me`` calls are bounded by the manager)."""
        for entry in self:
            self.start(entry.name)

    async def wait_ready(
        self,
        names: Sequence[str] | None = None,
        *,
        timeout: float | None = 30.0,  # noqa: ASYNC109
    ) -> dict[str, WorkerStatus]:
        """Wait until each named worker left ``STARTING`` (``RUNNING``, ``STANDBY``, ``FAILED`` ...).

        Returns the final statuses; raises ``TimeoutError`` if ``timeout`` elapses first.
        """
        wanted = list(names) if names is not None else list(self.names)

        async def settled() -> None:
            pending = (WorkerState.CREATED, WorkerState.STARTING)
            while any(self.status(n).state in pending for n in wanted):  # noqa: ASYNC110
                # states are plain attributes (no event to await), so poll briefly
                await asyncio.sleep(0.005)

        await wait_within(settled(), timeout)
        return {n: self.status(n) for n in wanted}

    async def stop(self, name: str, timeout: float | None = None) -> WorkerStatus:  # noqa: ASYNC109
        """Stop ``name``'s worker gracefully (the client stays registered and usable for REST calls)."""
        entry = self.entry(name)
        worker = self._worker_for(entry)
        await worker.stop(self._cfg.shutdown_timeout if timeout is None else timeout)
        return worker.status()

    async def stop_all(self, timeout: float | None = None) -> None:  # noqa: ASYNC109
        """Stop every worker concurrently (one slow bot cannot delay the others)."""
        limit = self._cfg.shutdown_timeout if timeout is None else timeout
        await asyncio.gather(
            *(self._worker_for(e).stop(limit) for e in self), return_exceptions=True
        )

    async def restart(self, name: str, timeout: float | None = None) -> WorkerStatus:  # noqa: ASYNC109
        """Stop and start ``name``'s worker (also revives a ``FAILED`` one, with a fresh restart budget)."""
        await self.stop(name, timeout)
        return self.start(name)

    def status(self, name: str) -> WorkerStatus:
        """A snapshot of one bot."""
        entry = self.entry(name)
        if entry.worker is None:
            return WorkerStatus(
                name=name, state=WorkerState.CREATED, bot_id=entry.bot_id, owned=entry.owned
            )
        return entry.worker.status()

    def statuses(self) -> tuple[WorkerStatus, ...]:
        return tuple(self.status(e.name) for e in self)

    def stats(self) -> ManagerStats:
        """Aggregate counters (no chat content, no credentials)."""
        workers = self.statuses()
        by_state: dict[str, int] = {}
        for w in workers:
            by_state[w.state.value] = by_state.get(w.state.value, 0) + 1
        return ManagerStats(
            bots=len(self),
            max_bots=self._cfg.max_bots,
            by_state=by_state,
            workers=workers,
            ip_coordinator=self._ip.name,
            closed=self._closed,
        )

    # ------------------------------------------------------------------ errors
    def on_error(
        self, listener: Callable[[str, str | None, BaseException], Awaitable[None] | None]
    ) -> Callable[[str, str | None, BaseException], Awaitable[None] | None]:
        """Register ``listener(name, bot_id, exception)`` for every worker failure (decorator).

        The listener runs inside the failing worker's supervisor only; its own errors are logged and ignored.
        """
        self._listeners.append(listener)
        return listener

    async def _report_error(self, name: str, bot_id: str | None, exc: BaseException) -> None:
        for listener in tuple(self._listeners):
            try:
                result = listener(name, bot_id, exc)
                if asyncio.iscoroutine(result) or isinstance(result, asyncio.Future):
                    await result
            except asyncio.CancelledError:
                raise
            except Exception:
                _LOG.exception("multi-bot error listener raised; ignored")

    # ------------------------------------------------------------------ webhooks
    async def register_webhook(
        self, name: str, route: str, secrets: Sequence[WebhookSecret]
    ) -> str:
        """Serve ``name`` at the unique ``route`` of :attr:`webhook_router` (secrets newest first).

        The bot is verified first (``GET /me``): the route is bound to the **server-reported** bot id, and the
        receiver rejects any delivery whose *signed body* names another bot - a route or header is never
        identity. The bot must be webhook-mode upstream (set in the app/portal; there is no API for it); start
        its worker with :meth:`start` so the queue is drained.
        """
        identity = await self.verify(name)
        self.webhook_router.register(route, bot_id=identity.bot.bot_id, secrets=secrets)
        self.entry(name).routes.append(route)
        return route

    # ------------------------------------------------------------------ removal and shutdown
    async def remove(
        self,
        name: str,
        *,
        close: bool | None = None,
        timeout: float | None = None,  # noqa: ASYNC109
    ) -> ManagedBot:
        """Stop ``name``'s worker, drop its webhook routes, unregister it and close its client.

        ``close=None`` closes the client only if the manager created it (``create_client``).
        """
        entry = self.entry(name)
        limit = self._cfg.shutdown_timeout if timeout is None else timeout
        if entry.worker is not None:
            await entry.worker.stop(limit)
        if self._router is not None:
            for route in entry.routes:
                with contextlib.suppress(Exception):
                    await self._router.aremove(route)
        entry.routes.clear()
        self.unregister(name)
        if close is True or (close is None and entry.owned):
            await entry.client.aclose(grace=min(limit, 5.0))
        return entry

    async def shutdown(self, timeout: float | None = None) -> None:  # noqa: ASYNC109
        """Stop every worker, close the webhook router and every owned client; idempotent.

        Workers drain for up to ``timeout`` seconds (default ``ManagerConfig.shutdown_timeout``); whatever is
        still running at the deadline is cancelled and awaited, so nothing outlives the call.
        """
        if self._closed:
            return
        self._closed = True
        limit = self._cfg.shutdown_timeout if timeout is None else timeout
        entries = list(self)
        outcomes = await asyncio.gather(
            *(self._shutdown_one(e, limit) for e in entries), return_exceptions=True
        )
        for entry, outcome in zip(entries, outcomes, strict=True):
            if isinstance(outcome, Exception):
                _LOG.warning("shutting down %r: %s", entry.name, type(outcome).__name__)
        if self._router is not None:
            with contextlib.suppress(Exception):
                await self._router.aclose(limit)
        if self._own_storage is not None:
            with contextlib.suppress(Exception):
                await self._own_storage.aclose()

    async def _shutdown_one(self, entry: ManagedBot, limit: float) -> None:
        try:
            if entry.worker is not None:
                await entry.worker.stop(limit)
        finally:
            if entry.owned:
                await entry.client.aclose(grace=min(limit, 5.0))

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        await self.shutdown()

    def __repr__(self) -> str:
        return f"MultiBotManager(bots={len(self)}, max_bots={self._cfg.max_bots}, closed={self._closed})"
