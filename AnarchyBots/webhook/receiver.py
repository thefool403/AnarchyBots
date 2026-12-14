"""The webhook receive pipeline: verify -> de-duplicate -> durably enqueue -> acknowledge.

A :class:`WebhookReceiver` serves **one bot**. It never runs application handlers: it answers the
HTTP request as soon as the event is *durably accepted* (upstream waits only 5 s and does not even
read the answer) and leaves the slow work to a :class:`~AnarchyBots.webhook.worker.WebhookWorker`
that consumes the queue.

Guarantees (and their honest limits):

* **Nothing is acknowledged unless it is durable.** If ``EventQueue.put`` raises, the receiver
  answers ``503`` (upstream retries up to 3 times on 5xx) and removes the de-duplication mark so the
  retry is accepted instead of being swallowed as a "duplicate".
* **Concurrent duplicates yield one enqueue.** Inside a process, simultaneous deliveries of the
  same ``eventId`` are coalesced onto the first one (the second answers with the first's outcome).
  Across processes the shared :class:`~AnarchyBots.storage.protocols.DedupStore` provides the
  atomic claim.
* **Cancellation cannot half-commit.** The mark-and-enqueue step runs in a shielded task: a client
  that disconnects mid-request cannot leave an event marked but not queued.
* **At-least-once, not exactly-once.** A process crash between the dedup mark and the enqueue can
  still lose one event (upstream does not retry a timeout or a reset it never saw answered), and a
  failed *un-mark* is remembered only in memory. Consumers must de-duplicate on ``eventId`` anyway.
* Replays of an old, validly signed delivery are answered ``200`` as duplicates while the dedup
  mark lives (``dedup_ttl >= 2 x tolerance`` is enforced) and rejected as stale afterwards.

HTTP status mapping: ``401`` any authenticity failure (no detail is returned), ``413`` body too
large, ``415`` wrong content type (opt-in), ``400`` authentic but malformed body, ``200``
accepted or duplicate, ``503`` could not durably accept (retry).
"""

from __future__ import annotations

import asyncio
import logging
import threading
from collections import OrderedDict
from concurrent.futures import Future as ConcurrentFuture
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import TYPE_CHECKING, Any, Final, Literal

from AnarchyBots.exceptions import ConfigurationError, WebhookVerificationError
from AnarchyBots.observability.logging import get_logger
from AnarchyBots.utils.clock import Clock, SystemClock
from AnarchyBots.webhook._headers import HeaderInput, collect_headers, single_header
from AnarchyBots.webhook._log import emit as log_kv
from AnarchyBots.webhook.verify import WebhookVerifier

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping

    from AnarchyBots.config import WebhookConfig
    from AnarchyBots.storage.protocols import DedupStore, EventQueue
    from AnarchyBots.webhook.verify import VerifiedDelivery

__all__ = ["WebhookAction", "WebhookReceiver", "WebhookResult", "status_for_reason"]

WebhookAction = Literal["accepted", "duplicate", "rejected", "failed"]

_JSON_HEADERS: Final[Mapping[str, str]] = MappingProxyType(
    {"content-type": "application/json", "cache-control": "no-store"}
)
_BODY_OK: Final = b'{"ok":true}'
_BODY_UNAUTHORIZED: Final = b'{"error":"unauthorized"}'
_BODY_TOO_LARGE: Final = b'{"error":"payload_too_large"}'
_BODY_BAD_REQUEST: Final = b'{"error":"invalid_request"}'
_BODY_UNSUPPORTED: Final = b'{"error":"unsupported_media_type"}'
_BODY_UNAVAILABLE: Final = b'{"error":"unavailable"}'
_BODY_NOT_FOUND: Final = b'{"error":"not_found"}'

_MAX_UNMARKED: Final = 1024
"""Bound of the remembered "un-mark failed" ids (memory stays bounded under a broken store)."""


@dataclass(frozen=True, slots=True)
class WebhookResult:
    """What the HTTP layer should send back.

    Attributes:
        status: HTTP status code.
        action: ``"accepted"`` (durably queued), ``"duplicate"`` (already accepted; still 2xx),
            ``"rejected"`` (authenticity/format failure, 4xx) or ``"failed"`` (could not accept;
            5xx, upstream retries).
        reason: Stable internal tag (:attr:`WebhookVerificationError.reason` or
            ``enqueue_failed`` / ``dedup_unavailable`` / ``internal`` / ``unknown_route``...).
            **For logs and metrics only: never sent to the caller.**
        event_id: The verified ``eventId`` (only for ``accepted`` / ``duplicate`` / ``failed``
            after verification).
        body: The (tiny, generic) response body.
        headers: Response headers to send.
    """

    status: int
    action: WebhookAction
    reason: str | None = None
    event_id: str | None = None
    body: bytes = _BODY_OK
    headers: Mapping[str, str] = field(default_factory=lambda: _JSON_HEADERS)

    @property
    def ok(self) -> bool:
        """``True`` for a 2xx answer (accepted or duplicate)."""
        return 200 <= self.status < 300


_FORWARDED_PROTO: Final = frozenset({"x-forwarded-proto"})


def _forwarded_https(headers: HeaderInput) -> bool:
    """``X-Forwarded-Proto`` is present exactly once and equals ``https`` (strict: no lists)."""
    value, duplicated = single_header(
        collect_headers(headers, _FORWARDED_PROTO), "x-forwarded-proto"
    )
    return not duplicated and value is not None and value.strip().lower() == "https"


def status_for_reason(reason: str | None) -> int:
    """Map a :class:`WebhookVerificationError` ``reason`` to the HTTP status to answer."""
    if reason == "body_too_large":
        return 413
    if reason == "bad_body":
        return 400
    return 401


def rejection(reason: str | None, *, status: int | None = None) -> WebhookResult:
    code = status if status is not None else status_for_reason(reason)
    body = {
        400: _BODY_BAD_REQUEST,
        404: _BODY_NOT_FOUND,
        413: _BODY_TOO_LARGE,
        415: _BODY_UNSUPPORTED,
    }.get(code, _BODY_UNAUTHORIZED)
    return WebhookResult(status=code, action="rejected", reason=reason, body=body)


class WebhookReceiver:
    """Verify, de-duplicate and durably enqueue webhook deliveries for one bot.

    Args:
        verifier: The bot's :class:`~AnarchyBots.webhook.verify.WebhookVerifier`.
        bot_id: The **verified** id of the bot served by this endpoint: the verified body's
            ``botId`` must match it, and it namespaces dedup marks and queue items.
        dedup: Shared :class:`DedupStore` (atomic check-and-mark, namespaced per bot id).
        queue: Durable :class:`EventQueue`; its ``put`` **must raise** when it cannot store.
        clock: Injected clock.
        dedup_ttl: Lifetime of a dedup mark in seconds. Must be at least twice the signature
            tolerance, otherwise a captured delivery could be replayed after its mark expired but
            before its timestamp does.
        max_body_bytes: Body limit (default: the verifier's).
        require_json_content_type: Answer ``415`` unless ``Content-Type`` contains ``json``.
            Off by default: the signature, not the content type, is the gate.
        logger: Logger (defaults to ``AnarchyBots.webhook``). Secrets, signatures and event
            content are never logged.
        on_result: Optional hook called with every :class:`WebhookResult` (metrics/audit). Its
            exceptions are logged and swallowed.

    Use :meth:`handle` from async code and :meth:`handle_sync` from threaded servers (Flask); do
    not mix both on one instance.
    """

    def __init__(
        self,
        verifier: WebhookVerifier,
        *,
        bot_id: str,
        dedup: DedupStore,
        queue: EventQueue,
        clock: Clock | None = None,
        dedup_ttl: float = 3600.0,
        max_body_bytes: int | None = None,
        require_json_content_type: bool = False,
        require_https_proxy_header: bool = False,
        logger: logging.Logger | None = None,
        on_result: Callable[[WebhookResult], None] | None = None,
    ) -> None:
        if not bot_id:
            raise ConfigurationError("bot_id is required: a receiver serves exactly one bot.")
        if dedup_ttl < 2 * verifier.tolerance_seconds:
            raise ConfigurationError(
                "dedup_ttl must be at least twice the signature tolerance "
                f"({2 * verifier.tolerance_seconds}s) to keep replay protection."
            )
        self._verifier = verifier
        self.bot_id = bot_id
        self._dedup = dedup
        self._queue = queue
        self._clock: Clock = clock if clock is not None else SystemClock()
        self._dedup_ttl = dedup_ttl
        self.max_body_bytes = (
            max_body_bytes if max_body_bytes is not None else verifier.max_body_bytes
        )
        if self.max_body_bytes < 1:
            raise ConfigurationError("max_body_bytes must be >= 1.")
        self._require_json = require_json_content_type
        self._require_https_proxy = require_https_proxy_header
        self._log = logger if logger is not None else get_logger("webhook")
        self._on_result = on_result

        self._inflight: dict[str, asyncio.Future[bool]] = {}
        self._tasks: set[asyncio.Task[WebhookResult]] = set()
        self._sync_lock = threading.Lock()
        self._sync_inflight: dict[str, ConcurrentFuture[bool]] = {}
        self._unmarked: OrderedDict[str, None] = OrderedDict()
        self._unmarked_lock = threading.Lock()
        self._closed = False

    @classmethod
    def from_config(
        cls,
        config: WebhookConfig,
        *,
        bot_id: str,
        dedup: DedupStore,
        queue: EventQueue,
        clock: Clock | None = None,
        **kwargs: Any,
    ) -> WebhookReceiver:
        """Build a receiver (and its verifier) from :class:`~AnarchyBots.config.WebhookConfig`.

        ``config.secrets`` must hold at least one secret; ``require_https_proxy_header`` is honoured.
        Extra keyword arguments (``dedup_ttl``, ``logger``, ``on_result``...) go to the constructor.
        """
        verifier = WebhookVerifier.from_config(config, clock=clock)
        kwargs.setdefault("require_https_proxy_header", config.require_https_proxy_header)
        return cls(verifier, bot_id=bot_id, dedup=dedup, queue=queue, clock=clock, **kwargs)

    def __repr__(self) -> str:
        return f"WebhookReceiver(bot_id={self.bot_id!r})"

    @property
    def verifier(self) -> WebhookVerifier:
        """The verifier (use it to rotate secrets at runtime)."""
        return self._verifier

    # ------------------------------------------------------------------ shared steps
    def _precheck(
        self,
        raw_body: bytes | bytearray | memoryview,
        headers: HeaderInput,
        content_length: int | None,
        content_type: str | None,
    ) -> WebhookResult | None:
        """Cheap checks that need no secret: lifecycle, size, content type, transport."""
        if self._closed:
            return self._failed("closed", None)
        too_large = (content_length is not None and content_length > self.max_body_bytes) or (
            len(raw_body) > self.max_body_bytes
        )
        if too_large:
            return rejection("body_too_large")
        if self._require_json and (content_type is None or "json" not in content_type.lower()):
            return rejection("unsupported_media_type", status=415)
        if self._require_https_proxy and not _forwarded_https(headers):
            return rejection("insecure_transport", status=400)
        return None

    def _prepare(
        self,
        raw_body: bytes | bytearray | memoryview,
        headers: HeaderInput,
        content_length: int | None,
        content_type: str | None,
    ) -> VerifiedDelivery | WebhookResult:
        early = self._precheck(raw_body, headers, content_length, content_type)
        if early is not None:
            return self._emit(early)
        try:
            return self._verifier.verify(raw_body, headers, expected_bot_id=self.bot_id)
        except WebhookVerificationError as exc:
            return self._emit(rejection(exc.reason))

    def _accepted(self, event_id: str) -> WebhookResult:
        return WebhookResult(status=200, action="accepted", event_id=event_id)

    def _duplicate(self, event_id: str) -> WebhookResult:
        return WebhookResult(status=200, action="duplicate", reason="duplicate", event_id=event_id)

    def _failed(
        self, reason: str, event_id: str | None, exc: BaseException | None = None
    ) -> WebhookResult:
        if exc is not None:
            log_kv(
                self._log,
                logging.ERROR,
                "webhook.accept_failed",
                reason=reason,
                bot_id=self.bot_id,
                error=type(exc).__name__,
            )
        return WebhookResult(
            status=503, action="failed", reason=reason, event_id=event_id, body=_BODY_UNAVAILABLE
        )

    def _emit(self, result: WebhookResult) -> WebhookResult:
        if result.action == "rejected":
            level = (
                logging.WARNING if result.reason in ("bad_body", "bot_mismatch") else logging.DEBUG
            )
            log_kv(self._log, level, "webhook.rejected", reason=result.reason, bot_id=self.bot_id)
        if self._on_result is not None:
            try:
                self._on_result(result)
            except Exception:
                self._log.exception("webhook on_result hook failed")
        return result

    # ------------------------------------------------------------------ "un-mark failed" memory
    def _remember_unmarked(self, event_id: str) -> None:
        with self._unmarked_lock:
            self._unmarked[event_id] = None
            self._unmarked.move_to_end(event_id)
            while len(self._unmarked) > _MAX_UNMARKED:
                self._unmarked.popitem(last=False)

    def _take_unmarked(self, event_id: str) -> bool:
        with self._unmarked_lock:
            if event_id in self._unmarked:
                del self._unmarked[event_id]
                return True
            return False

    # ------------------------------------------------------------------ async pipeline
    async def handle(
        self,
        raw_body: bytes | bytearray | memoryview,
        headers: HeaderInput,
        *,
        content_length: int | None = None,
        content_type: str | None = None,
    ) -> WebhookResult:
        """Process one delivery and return what to answer. Never raises for a bad delivery.

        Args:
            raw_body: The raw request body (read with a size guard, see the integrations).
            headers: Request headers (mapping or ``(name, value)`` pairs).
            content_length: The declared ``Content-Length`` if any (rejects early, unread).
            content_type: The ``Content-Type`` header if any.
        """
        prepared = self._prepare(raw_body, headers, content_length, content_type)
        if isinstance(prepared, WebhookResult):
            return prepared
        event_id = prepared.event_id

        existing = self._inflight.get(event_id)
        if existing is not None:
            accepted = await asyncio.shield(existing)  # never cancel the shared future
            return self._emit(
                self._duplicate(event_id) if accepted else self._failed("enqueue_failed", event_id)
            )

        loop = asyncio.get_running_loop()
        fut: asyncio.Future[bool] = loop.create_future()
        self._inflight[event_id] = fut
        task = loop.create_task(
            self._run_commit(prepared, fut), name=f"webhook-commit-{self.bot_id}"
        )
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        # shield: a disconnecting client cancels *this* coroutine, never the commit.
        return self._emit(await asyncio.shield(task))

    async def _run_commit(
        self, delivery: VerifiedDelivery, fut: asyncio.Future[bool]
    ) -> WebhookResult:
        result: WebhookResult | None = None
        try:
            result = await self._commit(delivery)
            return result
        finally:
            self._inflight.pop(delivery.event_id, None)
            if not fut.done():
                fut.set_result(result is not None and result.ok)

    async def _commit(self, delivery: VerifiedDelivery) -> WebhookResult:
        event_id = delivery.event_id
        try:
            duplicate = await self._dedup.seen(self.bot_id, event_id, ttl=self._dedup_ttl)
        except Exception as exc:
            return self._failed("dedup_unavailable", event_id, exc)
        if duplicate and not self._take_unmarked(event_id):
            return self._duplicate(event_id)
        try:
            await self._queue.put(self.bot_id, delivery.raw_body)
        except Exception as exc:
            await self._unmark(event_id)
            return self._failed("enqueue_failed", event_id, exc)
        return self._accepted(event_id)

    async def _unmark(self, event_id: str) -> None:
        try:
            await self._dedup.forget(self.bot_id, event_id)
        except Exception as exc:
            self._remember_unmarked(event_id)
            log_kv(
                self._log,
                logging.ERROR,
                "webhook.unmark_failed",
                bot_id=self.bot_id,
                error=type(exc).__name__,
            )

    # ------------------------------------------------------------------ blocking pipeline
    def handle_sync(
        self,
        raw_body: bytes | bytearray | memoryview,
        headers: HeaderInput,
        *,
        content_length: int | None = None,
        content_type: str | None = None,
    ) -> WebhookResult:
        """Blocking twin of :meth:`handle` (uses the stores' ``*_sync`` methods; thread-safe)."""
        prepared = self._prepare(raw_body, headers, content_length, content_type)
        if isinstance(prepared, WebhookResult):
            return prepared
        event_id = prepared.event_id

        with self._sync_lock:
            existing = self._sync_inflight.get(event_id)
            mine: ConcurrentFuture[bool] | None = None
            if existing is None:
                mine = ConcurrentFuture()
                self._sync_inflight[event_id] = mine
        if existing is not None:
            accepted = existing.result()
            return self._emit(
                self._duplicate(event_id) if accepted else self._failed("enqueue_failed", event_id)
            )
        assert mine is not None  # noqa: S101 - narrowing for type checkers
        result: WebhookResult | None = None
        try:
            result = self._commit_sync(prepared)
            return self._emit(result)
        finally:
            with self._sync_lock:
                self._sync_inflight.pop(event_id, None)
            mine.set_result(result is not None and result.ok)

    def _commit_sync(self, delivery: VerifiedDelivery) -> WebhookResult:
        event_id = delivery.event_id
        try:
            duplicate = self._dedup.seen_sync(self.bot_id, event_id, ttl=self._dedup_ttl)
        except Exception as exc:
            return self._failed("dedup_unavailable", event_id, exc)
        if duplicate and not self._take_unmarked(event_id):
            return self._duplicate(event_id)
        try:
            self._queue.put_sync(self.bot_id, delivery.raw_body)
        except Exception as exc:
            try:
                self._dedup.forget_sync(self.bot_id, event_id)
            except Exception as forget_exc:
                self._remember_unmarked(event_id)
                log_kv(
                    self._log,
                    logging.ERROR,
                    "webhook.unmark_failed",
                    bot_id=self.bot_id,
                    error=type(forget_exc).__name__,
                )
            return self._failed("enqueue_failed", event_id, exc)
        return self._accepted(event_id)

    # ------------------------------------------------------------------ lifecycle
    @property
    def pending_commits(self) -> int:
        """Commits still running (useful for graceful shutdown and tests)."""
        return len(self._tasks)

    async def aclose(self, timeout: float | None = 10.0) -> None:  # noqa: ASYNC109
        """Stop accepting deliveries (they get ``503``) and wait for running commits."""
        self._closed = True
        if self._tasks:
            await asyncio.wait(set(self._tasks), timeout=timeout)

    def close(self) -> None:
        """Stop accepting deliveries (blocking flavour: nothing to wait for)."""
        self._closed = True
