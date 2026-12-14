"""Multi-bot webhook routing: one endpoint, many bots, nothing shared that should not be.

Each bot gets its own opaque *route* (a URL path segment such as ``/webhooks/<route>``), its own
:class:`~AnarchyBots.webhook.verify.WebhookVerifier` (its own secret(s)), and its own
:class:`~AnarchyBots.webhook.receiver.WebhookReceiver` (own in-flight table; dedup marks and queue
items namespaced by the bot id).

**The route is a lookup key, never proof of identity.** Identity is the ``botId`` of the *signed*
body, which must equal the bot the route was registered for. A delivery signed with bot A's secret
and posted to bot B's route fails the signature check; a delivery for bot B signed with a leaked
secret of bot A is rejected as ``bot_mismatch``.

Two ways to provide secrets:

* **registry** - ``router.register("a1b2c3d4...", bot_id=..., secrets=[...])`` at start-up (or at
  runtime; :meth:`WebhookRouter.remove` and :meth:`WebhookRouter.register` are safe while serving);
* **resolver** - ``WebhookRouter(resolver=async_fn)`` where ``async_fn(route)`` returns a
  :class:`BotWebhookConfig` (or ``None``) from your database/secret manager. Results are cached for
  ``cache_ttl`` seconds (secret rotation takes effect within that window), concurrent lookups of
  the same route are coalesced, and unknown routes are negatively cached briefly so garbage routes
  cannot hammer your database.

Unknown routes answer ``404`` after the same signature work a known route with a bad signature
would do, so response timing does not tell an attacker which routes exist.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import re
import secrets as _secrets
from collections import OrderedDict
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import TYPE_CHECKING, Final, TypeAlias

from AnarchyBots.exceptions import ConfigurationError, WebhookVerificationError
from AnarchyBots.observability.logging import get_logger
from AnarchyBots.utils.clock import Clock, SystemClock
from AnarchyBots.webhook._log import emit as log_kv
from AnarchyBots.webhook.receiver import WebhookReceiver, WebhookResult, rejection
from AnarchyBots.webhook.verify import (
    DEFAULT_MAX_BODY_BYTES,
    WebhookSecret,
    WebhookVerifier,
)

if TYPE_CHECKING:
    from collections.abc import Sequence

    from AnarchyBots.storage.protocols import DedupStore, EventQueue
    from AnarchyBots.webhook._headers import HeaderInput

__all__ = ["BotWebhookConfig", "SecretResolver", "WebhookRouter", "is_valid_route"]

_ROUTE_RE: Final = re.compile(r"[A-Za-z0-9_.~-]{8,128}")
_NEGATIVE_MAX: Final = 1024
_NEGATIVE_TTL: Final = 5.0


def is_valid_route(route: str) -> bool:
    """Whether ``route`` is an acceptable route token (8-128 URL-safe characters)."""
    return _ROUTE_RE.fullmatch(route) is not None


@dataclass(frozen=True, slots=True, repr=False)
class BotWebhookConfig:
    """What the router needs to serve one bot: its verified id and its secret(s) (newest first)."""

    bot_id: str
    secrets: tuple[WebhookSecret, ...]

    def __post_init__(self) -> None:
        if not self.bot_id:
            raise ConfigurationError("bot_id is required.")
        if not self.secrets:
            raise ConfigurationError("At least one webhook secret is required.")

    def __repr__(self) -> str:
        return f"BotWebhookConfig(bot_id={self.bot_id!r}, secrets={len(self.secrets)})"


SecretResolver: TypeAlias = Callable[[str], Awaitable[BotWebhookConfig | None]]
"""``async def resolver(route: str) -> BotWebhookConfig | None`` (``None`` = unknown route)."""


class WebhookRouter:
    """Route deliveries to per-bot receivers. See the module docstring for the model.

    Args:
        dedup: Shared :class:`DedupStore` (namespaced per verified bot id).
        queue: Shared durable :class:`EventQueue` (namespaced per verified bot id).
        resolver: Optional async secret resolver for routes that are not registered.
        clock: Injected clock.
        tolerance_seconds / max_body_bytes / dedup_ttl: Defaults for the receivers it creates.
        max_routes: Upper bound of registered + cached routes (bounded memory).
        cache_ttl: Seconds a resolver result is reused before it is looked up again.
        logger: Logger. ``on_result``: hook receiving every :class:`WebhookResult`.
    """

    def __init__(
        self,
        *,
        dedup: DedupStore,
        queue: EventQueue,
        resolver: SecretResolver | None = None,
        clock: Clock | None = None,
        tolerance_seconds: int = 300,
        max_body_bytes: int = DEFAULT_MAX_BODY_BYTES,
        dedup_ttl: float = 3600.0,
        max_routes: int = 10_000,
        cache_ttl: float = 60.0,
        require_https_proxy_header: bool = False,
        logger: logging.Logger | None = None,
        on_result: Callable[[WebhookResult], None] | None = None,
    ) -> None:
        if max_routes < 1 or cache_ttl <= 0:
            raise ConfigurationError("max_routes must be >= 1 and cache_ttl > 0.")
        self._dedup = dedup
        self._queue = queue
        self._resolver = resolver
        self._clock: Clock = clock if clock is not None else SystemClock()
        self._tolerance = tolerance_seconds
        self.max_body_bytes = max_body_bytes
        self._dedup_ttl = dedup_ttl
        self._max_routes = max_routes
        self._cache_ttl = cache_ttl
        self._require_https_proxy = require_https_proxy_header
        self._log = logger if logger is not None else get_logger("webhook")
        self._on_result = on_result

        self._static: dict[str, WebhookReceiver] = {}
        self._cache: OrderedDict[str, tuple[float, WebhookReceiver]] = OrderedDict()
        self._negative: OrderedDict[str, float] = OrderedDict()
        self._resolving: dict[str, asyncio.Task[WebhookReceiver | None]] = {}
        # A decoy verifier with a random, never-disclosed secret equalises unknown-route timing.
        self._decoy = WebhookVerifier(
            [_secrets.token_bytes(32)],
            tolerance_seconds=tolerance_seconds,
            max_body_bytes=max_body_bytes,
            clock=self._clock,
        )

    def __repr__(self) -> str:
        return f"WebhookRouter(routes={len(self._static)}, cached={len(self._cache)})"

    # ------------------------------------------------------------------ registry
    def _new_receiver(self, config: BotWebhookConfig) -> WebhookReceiver:
        verifier = WebhookVerifier(
            config.secrets,
            tolerance_seconds=self._tolerance,
            max_body_bytes=self.max_body_bytes,
            clock=self._clock,
        )
        return WebhookReceiver(
            verifier,
            bot_id=config.bot_id,
            dedup=self._dedup,
            queue=self._queue,
            clock=self._clock,
            dedup_ttl=self._dedup_ttl,
            require_https_proxy_header=self._require_https_proxy,
            logger=self._log,
            on_result=self._on_result,
        )

    def register(
        self, route: str, *, bot_id: str, secrets: Sequence[WebhookSecret]
    ) -> WebhookReceiver:
        """Serve ``bot_id`` at ``route`` (safe to call while the router is serving)."""
        if not is_valid_route(route):
            raise ConfigurationError("A route must be 8-128 URL-safe characters [A-Za-z0-9_.~-].")
        if route in self._static:
            raise ConfigurationError("That route is already registered.")
        if len(self._static) + len(self._cache) >= self._max_routes:
            raise ConfigurationError("The router reached max_routes.")
        receiver = self._new_receiver(BotWebhookConfig(bot_id, tuple(secrets)))
        self._static[route] = receiver
        self._cache.pop(route, None)
        self._negative.pop(route, None)
        return receiver

    def add_receiver(self, route: str, receiver: WebhookReceiver) -> None:
        """Serve a pre-built receiver at ``route`` (custom limits, hooks, stores)."""
        if not is_valid_route(route):
            raise ConfigurationError("A route must be 8-128 URL-safe characters [A-Za-z0-9_.~-].")
        if route in self._static:
            raise ConfigurationError("That route is already registered.")
        self._static[route] = receiver
        self._cache.pop(route, None)

    def remove(self, route: str) -> WebhookReceiver | None:
        """Stop serving ``route``; returns its receiver (call ``aclose()`` on it to drain)."""
        self._cache.pop(route, None)
        return self._static.pop(route, None)

    async def aremove(self, route: str) -> bool:
        """Remove ``route`` and wait for the commits it still has in flight."""
        receiver = self.remove(route)
        if receiver is None:
            return False
        await receiver.aclose()
        return True

    def get(self, route: str) -> WebhookReceiver | None:
        """The registered (not resolver-cached) receiver of ``route``."""
        return self._static.get(route)

    @property
    def route_count(self) -> int:
        """Registered routes (resolver-cached routes are not counted)."""
        return len(self._static)

    # ------------------------------------------------------------------ resolution
    async def _lookup(self, route: str) -> WebhookReceiver | None:
        receiver = self._static.get(route)
        if receiver is not None:
            return receiver
        if self._resolver is None or not is_valid_route(route):
            return None
        now = self._clock.monotonic()
        cached = self._cache.get(route)
        if cached is not None and cached[0] > now:
            return cached[1]
        negative_until = self._negative.get(route)
        if negative_until is not None and negative_until > now:
            return None
        task = self._resolving.get(route)
        if task is None:
            task = asyncio.get_running_loop().create_task(self._resolve(route, cached))
            self._resolving[route] = task

            def _forget(_task: asyncio.Task[WebhookReceiver | None], key: str = route) -> None:
                self._resolving.pop(key, None)

            task.add_done_callback(_forget)
        return await asyncio.shield(task)

    async def _resolve(
        self, route: str, stale: tuple[float, WebhookReceiver] | None
    ) -> WebhookReceiver | None:
        assert self._resolver is not None  # noqa: S101 - narrowing for type checkers
        config = await self._resolver(route)
        now = self._clock.monotonic()
        if config is None:
            self._cache.pop(route, None)
            self._negative[route] = now + _NEGATIVE_TTL
            while len(self._negative) > _NEGATIVE_MAX:
                self._negative.popitem(last=False)
            return None
        receiver = stale[1] if stale is not None else None
        if receiver is not None and receiver.bot_id == config.bot_id:
            receiver.verifier.replace_secrets(
                config.secrets
            )  # rotation: keep dedup/in-flight state
        else:
            receiver = self._new_receiver(config)
        self._cache[route] = (now + self._cache_ttl, receiver)
        self._cache.move_to_end(route)
        while len(self._cache) + len(self._static) > self._max_routes and self._cache:
            self._cache.popitem(last=False)
        return receiver

    # ------------------------------------------------------------------ handling
    def _unknown(
        self, raw_body: bytes | bytearray | memoryview, headers: HeaderInput
    ) -> WebhookResult:
        # Same size/header/timestamp/HMAC work a bad signature on a real route costs.
        with contextlib.suppress(WebhookVerificationError):
            self._decoy.verify_signature(raw_body, headers)
        result = rejection("unknown_route", status=404)
        log_kv(self._log, logging.DEBUG, "webhook.unknown_route")
        if self._on_result is not None:
            try:
                self._on_result(result)
            except Exception:
                self._log.exception("webhook on_result hook failed")
        return result

    async def handle(
        self,
        route: str,
        raw_body: bytes | bytearray | memoryview,
        headers: HeaderInput,
        *,
        content_length: int | None = None,
        content_type: str | None = None,
    ) -> WebhookResult:
        """Process one delivery posted to ``route``. Never raises for a bad delivery."""
        try:
            receiver = await self._lookup(route)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            log_kv(self._log, logging.ERROR, "webhook.resolver_failed", error=type(exc).__name__)
            return WebhookResult(
                status=503,
                action="failed",
                reason="resolver_failed",
                body=b'{"error":"unavailable"}',
            )
        if receiver is None:
            return self._unknown(raw_body, headers)
        return await receiver.handle(
            raw_body, headers, content_length=content_length, content_type=content_type
        )

    def handle_sync(
        self,
        route: str,
        raw_body: bytes | bytearray | memoryview,
        headers: HeaderInput,
        *,
        content_length: int | None = None,
        content_type: str | None = None,
    ) -> WebhookResult:
        """Blocking twin of :meth:`handle` for **registered** routes (the async resolver is not
        consulted; use :meth:`handle` from an event loop for resolver-backed routes)."""
        receiver = self._static.get(route)
        if receiver is None:
            return self._unknown(raw_body, headers)
        return receiver.handle_sync(
            raw_body, headers, content_length=content_length, content_type=content_type
        )

    def body_limit_for(self, route: str) -> int:
        """Largest body to read for ``route`` (its receiver's limit, else the router default)."""
        receiver = self._static.get(route)
        return receiver.max_body_bytes if receiver is not None else self.max_body_bytes

    async def aclose(self, timeout: float | None = 10.0) -> None:  # noqa: ASYNC109
        """Drain every receiver (registered and cached)."""
        receivers = [*self._static.values(), *(r for _, r in self._cache.values())]
        await asyncio.gather(*(r.aclose(timeout) for r in receivers), return_exceptions=True)
