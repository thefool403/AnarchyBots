"""Synchronous transport: the blocking twin of :class:`AsyncTransport`.

It drives the *same* sans-IO :class:`~AnarchyBots.transport.executor.RequestExecutor`, so retry rules, error
mapping, idempotency and breaker behaviour are identical by construction. It uses ``httpx.Client`` and plain
threads: it never touches ``asyncio`` and works when an event loop is already running in another thread.
"""

from __future__ import annotations

import logging
import threading
from typing import TYPE_CHECKING, Self

import httpx

from AnarchyBots.auth import CredentialProvider, authorization_header
from AnarchyBots.exceptions import ClosedClientError, ConfigurationError
from AnarchyBots.transport._httpx import (
    build_client_kwargs,
    disable_cookies,
    proxy_secret_text,
)
from AnarchyBots.transport.executor import Action, AttemptPlan, RequestExecutor, RequestState
from AnarchyBots.transport.hooks import HookRunner, TransportHooks
from AnarchyBots.transport.spec import ApiResponse, RawResponse, RequestSpec
from AnarchyBots.transport.stats import PoolStats, TransportCounters, inspect_pool
from AnarchyBots.utils.clock import Clock, SystemClock

if TYPE_CHECKING:
    import ssl
    from collections.abc import Callable, Iterable
    from types import TracebackType

    from AnarchyBots.config import ClientConfig
    from AnarchyBots.retry.breaker import CircuitBreaker
    from AnarchyBots.retry.idempotency import IdempotencyTracker
    from AnarchyBots.retry.policy import RetryPolicy
    from AnarchyBots.transport.protocols import RateLimitGate

__all__ = ["Transport"]

_log = logging.getLogger("AnarchyBots.transport")
_HTTPX_ERRORS = (httpx.HTTPError, httpx.InvalidURL, httpx.StreamError, OSError)


class Transport:
    """Blocking executor of :class:`RequestSpec` objects. See :class:`AsyncTransport` for the contract.

    Thread-safe: one instance may be shared by several threads (the concurrency bound applies).
    Differences from the async twin: the overall ``total_timeout`` is enforced between attempts and by clamping
    per-phase timeouts (a blocking socket call cannot be interrupted), and hooks must be plain callables.
    """

    def __init__(
        self,
        config: ClientConfig,
        credentials: CredentialProvider,
        *,
        bot_id_getter: Callable[[], str | None] | None = None,
        limiter: RateLimitGate | None = None,
        httpx_transport: httpx.BaseTransport | None = None,
        hooks: Iterable[object] | TransportHooks | None = None,
        clock: Clock | None = None,
        policy: RetryPolicy | None = None,
        tracker: IdempotencyTracker | None = None,
        breaker: CircuitBreaker | None = None,
        tls_context: ssl.SSLContext | None = None,
    ) -> None:
        collected = TransportHooks.collect(hooks)
        if collected.has_async:
            raise ConfigurationError(
                "the synchronous Transport cannot run coroutine-function hooks; use plain functions "
                "or the AsyncTransport"
            )
        self._config = config
        self._credentials = credentials
        self._limiter = limiter
        self._clock: Clock = clock if clock is not None else SystemClock()
        self._hooks = HookRunner(collected)
        self._executor = RequestExecutor(
            config,
            policy=policy,
            tracker=tracker,
            breaker=breaker,
            clock=self._clock,
            bot_id_getter=bot_id_getter,
            secrets_getter=self._secrets,
        )
        self._client = httpx.Client(
            transport=httpx_transport,
            **build_client_kwargs(
                config,
                injected_transport=httpx_transport is not None,
                tls_context=tls_context,
            ),
        )
        disable_cookies(self._client)
        self._sem = threading.BoundedSemaphore(config.http.max_concurrency)
        self._counters = TransportCounters()
        self._idle = threading.Event()
        self._idle.set()
        self._closing = False
        self._closed = False

    # ------------------------------------------------------------------ properties
    @property
    def config(self) -> ClientConfig:
        return self._config

    @property
    def executor(self) -> RequestExecutor:
        return self._executor

    @property
    def closed(self) -> bool:
        return self._closing or self._closed

    def __repr__(self) -> str:
        return f"Transport(base_url={self._config.http.base_url!r}, closed={self.closed})"

    # ------------------------------------------------------------------ credentials
    def replace_credentials(self, credentials: CredentialProvider) -> None:
        """Swap the credential provider; takes effect from the next attempt."""
        self._credentials = credentials

    def _secrets(self) -> tuple[str, ...]:
        found: list[str] = []
        try:
            found.append(self._credentials.get_token().reveal())
        except Exception:
            _log.debug("could not read the token for redaction", exc_info=False)
        proxy = proxy_secret_text(self._config)
        if proxy:
            found.append(proxy)
        return tuple(found)

    # ------------------------------------------------------------------ public API
    def request(self, spec: RequestSpec) -> ApiResponse:
        """Blocking equivalent of :meth:`AsyncTransport.request` (same errors, same retry behaviour)."""
        self._ensure_open()
        state = self._executor.start(spec)
        self._counters.request_started()
        self._idle.clear()
        try:
            return self._run(state)
        except Exception:
            self._counters.error()
            raise
        finally:
            self._executor.release(state)
            if self._counters.request_finished() == 0:
                self._idle.set()

    def close(self, *, grace: float = 0.0) -> None:
        """Stop accepting requests, optionally wait up to ``grace`` seconds for in-flight ones, then close."""
        if self._closed:
            return
        self._closing = True
        if grace > 0 and self._counters.in_flight:
            self._idle.wait(grace)
        self._closed = True
        self._client.close()

    def __enter__(self) -> Self:
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        self.close()

    def pool_stats(self) -> PoolStats:
        total, active, idle = inspect_pool(self._client)
        http = self._config.http
        c = self._counters
        return PoolStats(
            in_flight=c.in_flight,
            max_concurrency=http.max_concurrency,
            max_connections=http.max_connections,
            max_keepalive_connections=http.max_keepalive_connections,
            requests_total=c.requests,
            attempts_total=c.attempts,
            retries_total=c.retries,
            errors_total=c.errors,
            closed=self.closed,
            connections_open=total,
            connections_active=active,
            connections_idle=idle,
        )

    # ------------------------------------------------------------------ internals
    def _ensure_open(self) -> None:
        if self._closing or self._closed:
            raise ClosedClientError("The transport is closed.")

    def _run(self, state: RequestState) -> ApiResponse:
        while True:
            if self._closing:
                closed = ClosedClientError(
                    "The transport was closed while the request was in progress."
                )
                raise self._executor.abort_error(state, closed)

            plan = self._executor.begin_attempt(state)
            try:
                if self._limiter is not None:
                    self._limiter.acquire_sync(state.spec.endpoint, thread_id=state.spec.thread_id)
                self._hooks.run_request(plan.info)
            except Exception as exc:
                self._executor.release(state)
                wrapped = self._executor.abort_error(state, exc)
                if wrapped is exc:
                    raise
                raise wrapped from exc

            self._counters.attempt()
            action = self._attempt(state, plan)

            if action.response_info is not None:
                self._hooks.run_soft("on_response", action.response_info)
            if action.error_info is not None:
                self._hooks.run_soft("on_error", action.error_info)

            if action.kind == "done":
                assert action.response is not None  # noqa: S101 - invariant of the executor
                return action.response
            if action.kind == "raise":
                assert action.error is not None  # noqa: S101
                raise action.error

            self._counters.retry()
            if action.retry_info is not None:
                self._hooks.run_soft("on_retry", action.retry_info)
            self._clock.sleep_sync(action.delay)

    def _attempt(self, state: RequestState, plan: AttemptPlan) -> Action:
        t0 = self._clock.monotonic()
        try:
            token = self._credentials.get_token()
            headers = {**plan.headers, "Authorization": authorization_header(token)}
            with self._sem:
                raw = self._exchange(plan, headers)
        except _HTTPX_ERRORS as exc:
            duration = self._clock.monotonic() - t0
            if self._closing:
                closed = ClosedClientError(
                    "The transport was closed while the request was in flight."
                )
                closed.__cause__ = exc
                self._executor.release(state)
                err = self._executor.abort_error(state, closed)
                raise err from err.__cause__
            remaining = self._executor.remaining(state)
            if remaining is not None and remaining <= 0 and isinstance(exc, httpx.TimeoutException):
                return self._executor.on_total_timeout(state, duration)
            return self._executor.on_exception(state, exc, duration)
        duration = self._clock.monotonic() - t0
        self._note_limiter(state, raw)
        return self._executor.on_response(state, raw, duration)

    def _note_limiter(self, state: RequestState, raw: RawResponse) -> None:
        if self._limiter is None:
            return
        status, rule, retry_after = self._executor.limiter_facts(raw, self._clock.time())
        try:
            self._limiter.note_response(
                state.spec.endpoint,
                status=status,
                rule=rule,
                retry_after=retry_after,
                thread_id=state.spec.thread_id,
            )
        except Exception:
            _log.warning("rate limiter failed to record a response", exc_info=True)

    def _exchange(self, plan: AttemptPlan, headers: dict[str, str]) -> RawResponse:
        request = self._client.build_request(
            plan.method,
            plan.url,
            params=dict(plan.query) or None,
            content=plan.content,
            headers=headers,
            timeout=plan.timeout,
        )
        response = self._client.send(request, stream=True, follow_redirects=False)
        try:
            limit = self._config.http.max_response_bytes
            declared = _declared_length(response)
            if declared is not None and declared > limit:
                return RawResponse(response.status_code, response.headers, b"", overflow=True)
            chunks: list[bytes] = []
            total = 0
            for chunk in response.iter_bytes():
                total += len(chunk)
                if total > limit:
                    return RawResponse(response.status_code, response.headers, b"", overflow=True)
                chunks.append(chunk)
            return RawResponse(response.status_code, response.headers, b"".join(chunks))
        finally:
            response.close()


def _declared_length(response: httpx.Response) -> int | None:
    value = response.headers.get("content-length")
    if value is None:
        return None
    try:
        length = int(value)
    except ValueError:
        return None
    return length if length >= 0 else None
