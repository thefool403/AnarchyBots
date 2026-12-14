"""Construction of the per-client collaborators (shared by ``AsyncAnarchyClient`` and ``AnarchyClient``).

Nothing here is module-level state: every call builds fresh, independent objects (credentials provider, logger,
rate limiter, media guard/cache, context), so two clients never share anything unless the caller passes the
*same* object on purpose (a shared ``rate_limit_backend`` / ``ip_coordinator`` / ``storage``).
"""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from AnarchyBots.auth import CredentialProvider, resolve_credentials
from AnarchyBots.config import ClientConfig
from AnarchyBots.exceptions import ConfigurationError
from AnarchyBots.media import MediaCache, MediaUrlGuard
from AnarchyBots.observability.logging import InstanceLogger, logger_from_config
from AnarchyBots.rate_limits import RateLimiter
from AnarchyBots.resources._context import ClientContext, UploadContentTypeMode
from AnarchyBots.utils.optional import require

if TYPE_CHECKING:
    from collections.abc import Iterable

    from AnarchyBots.auth import SecretToken
    from AnarchyBots.models.bot import BotIdentity
    from AnarchyBots.observability.metrics import MetricsRecorder
    from AnarchyBots.observability.tracing import Tracer
    from AnarchyBots.rate_limits import IPCoordinator, RateLimitBackend
    from AnarchyBots.transport.protocols import RateLimitGate
    from AnarchyBots.utils.clock import Clock

__all__ = ["AsyncLimiterGate", "Wiring", "build_wiring"]

_log = logging.getLogger("AnarchyBots.client")
_VERBOSE_LEVELS = frozenset({"DEBUG", "INFO"})
"""``LoggingConfig.level`` values that switch automatic request logging on."""


@dataclass(slots=True)
class Wiring:
    """Everything a client needs besides its transport."""

    config: ClientConfig
    credentials: CredentialProvider
    ctx: ClientContext
    limiter: RateLimiter | RateLimitGate
    hooks: list[object]
    owned_redis: Any = None
    """A Redis client this wiring created for the rate-limit backend (closed with the client)."""
    notes: list[str] = field(default_factory=list[str])


class AsyncLimiterGate:
    """Adapter that lets the async transport reach async-only (Redis) rate-limit backends.

    The transport reports an HTTP answer through the synchronous ``note_response``; for an in-memory backend that
    is enough. For a distributed backend a ``429`` cooldown must also be pushed to the other workers, which
    needs ``await limiter.anote_response(...)``: this gate does both (local state immediately, shared state in a
    tracked background task that the client awaits on close).
    """

    def __init__(self, limiter: RateLimiter) -> None:
        self._limiter = limiter
        self._tasks: set[asyncio.Task[None]] = set()

    @property
    def limiter(self) -> RateLimiter:
        return self._limiter

    async def acquire(
        self, endpoint: str, *, thread_id: str | None = None, max_wait: float | None = None
    ) -> object:
        return await self._limiter.acquire(endpoint, thread_id=thread_id, max_wait=max_wait)

    def acquire_sync(
        self, endpoint: str, *, thread_id: str | None = None, max_wait: float | None = None
    ) -> object:
        return self._limiter.acquire_sync(endpoint, thread_id=thread_id, max_wait=max_wait)

    def note_response(
        self,
        endpoint: str,
        *,
        status: int,
        rule: str | None,
        retry_after: float | None,
        thread_id: str | None = None,
    ) -> None:
        self._limiter.note_response(
            endpoint, status=status, rule=rule, retry_after=retry_after, thread_id=thread_id
        )
        if status != 429 or self._limiter.backend.supports_sync:
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:  # pragma: no cover - the async transport always runs in a loop
            return
        task = loop.create_task(
            self._propagate(endpoint, status, rule, retry_after, thread_id),
            name="anarchy-ratelimit-cooldown",
        )
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def _propagate(
        self,
        endpoint: str,
        status: int,
        rule: str | None,
        retry_after: float | None,
        thread_id: str | None,
    ) -> None:
        try:
            await self._limiter.anote_response(
                endpoint, status=status, rule=rule, retry_after=retry_after, thread_id=thread_id
            )
        except Exception:
            # A failing shared store must not break the request path; the local cooldown is already applied.
            _log.warning(
                "could not share a rate-limit cooldown with the distributed backend", exc_info=False
            )

    async def drain(self) -> None:
        """Wait for pending cooldown propagations (called when the client closes)."""
        if self._tasks:
            await asyncio.gather(*list(self._tasks), return_exceptions=True)


def _logger(
    config: ClientConfig,
    logger: logging.Logger | InstanceLogger | None,
    bot_id: str | None,
    secrets: Iterable[object],
) -> InstanceLogger:
    if isinstance(logger, InstanceLogger):
        logger.add_secrets(secrets)
        return logger
    if isinstance(logger, logging.Logger):
        return InstanceLogger(
            logger,
            level=config.logging.level,
            bot_id=bot_id,
            log_content=config.logging.log_content,
            secrets=secrets,
        )
    return logger_from_config(config.logging, bot_id=bot_id, secrets=secrets)


def _redis_backend(config: ClientConfig, *, use_asyncio: bool) -> tuple[RateLimitBackend, Any]:
    """The distributed rate-limit backend selected by ``StorageConfig(backend="redis")``."""
    from AnarchyBots.rate_limits import RedisBackend

    url = config.storage.redis_url
    if url is None:  # pragma: no cover - StorageConfig validates this
        raise ConfigurationError("storage.backend='redis' needs storage.redis_url")
    if use_asyncio:
        client = require("redis.asyncio", extra="redis", package="redis").Redis.from_url(
            url.get_secret_value()
        )
    else:
        client = require("redis", extra="redis", package="redis").Redis.from_url(
            url.get_secret_value()
        )
    return RedisBackend(client), client


def build_wiring(
    *,
    token: str | SecretToken | None,
    credentials: CredentialProvider | None,
    config: ClientConfig | None,
    bot_id: str | None,
    rate_limiter: RateLimiter | RateLimitGate | None,
    rate_limit_backend: RateLimitBackend | None,
    ip_coordinator: IPCoordinator | None,
    logger: logging.Logger | InstanceLogger | None,
    hooks: Iterable[object] | None,
    metrics: MetricsRecorder | None,
    tracer: Tracer | None,
    media_cache: MediaCache | bool | None,
    media_guard: MediaUrlGuard | None,
    upload_content_type: UploadContentTypeMode,
    clock: Clock | None,
    use_asyncio: bool,
) -> Wiring:
    """Resolve credentials, logger, rate limiter, media helpers and hooks for one client."""
    cfg = config if config is not None else ClientConfig()
    provider = resolve_credentials(token, credentials)
    current = provider.get_token()  # fails fast (ConfigurationError) on a bad / missing credential
    log = _logger(cfg, logger, bot_id, [current])

    owned_redis: Any = None
    limiter: RateLimiter | RateLimitGate
    if rate_limiter is not None:
        if rate_limit_backend is not None or ip_coordinator is not None:
            raise ConfigurationError(
                "pass either rate_limiter= or rate_limit_backend=/ip_coordinator=, not both"
            )
        limiter = rate_limiter
    else:
        backend = rate_limit_backend
        if backend is None and cfg.storage.backend == "redis":
            backend, owned_redis = _redis_backend(cfg, use_asyncio=use_asyncio)
        limiter = RateLimiter(
            cfg.rate_limit,
            bot_key=bot_id or f"token-{current.stable_key}",
            backend=backend,
            ip_coordinator=ip_coordinator,
            clock=clock,
            namespace=cfg.storage.namespace_prefix,
        )

    if media_cache is True:
        cache: MediaCache | None = MediaCache()
    elif media_cache is False or media_cache is None:
        cache = None
    else:
        cache = media_cache
    ctx = ClientContext(
        config=cfg,
        log=log,
        media_guard=media_guard if media_guard is not None else MediaUrlGuard(),
        media_cache=cache,
        upload_content_type=upload_content_type,
        bot_id_hint=bot_id,
    )

    hook_list: list[object] = list(hooks) if hooks is not None else []
    # Request logging is attached when the caller asked for logs (a logger, or a verbose LoggingConfig level)
    # or for telemetry. At the default WARNING level with no logger/metrics/tracer NOTHING is attached, so the
    # request path stays free of observability overhead (measured ~0.5 us/attempt when it is off).
    wants_logs = logger is not None or cfg.logging.level in _VERBOSE_LEVELS
    if wants_logs or metrics is not None or tracer is not None:
        from AnarchyBots.observability import ObservabilityHooks

        # a caller-supplied ObservabilityHooks is respected as is: never log every request twice
        if not any(isinstance(h, ObservabilityHooks) for h in hook_list):
            obs = ObservabilityHooks(metrics=metrics, tracer=tracer, logger=log, bot_id=bot_id)
            hook_list.append(obs)

            def _bind(identity: BotIdentity) -> None:
                obs.set_bot(identity.bot.bot_id, identity.bot.kind)

            ctx.on_identity(_bind)
    return Wiring(
        config=cfg,
        credentials=provider,
        ctx=ctx,
        limiter=limiter,
        hooks=hook_list,
        owned_redis=owned_redis,
    )
