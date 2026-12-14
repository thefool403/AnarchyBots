"""Asynchronous transport: one persistent ``httpx.AsyncClient`` per bot, driven by the sans-IO executor."""

from __future__ import annotations

import asyncio
import contextlib
import inspect
import logging
from typing import TYPE_CHECKING, Self

import httpx

from AnarchyBots.auth import CredentialProvider, authorization_header
from AnarchyBots.exceptions import ClosedClientError
from AnarchyBots.transport._httpx import (
    build_client_kwargs,
    disable_cookies,
    proxy_secret_text,
)
from AnarchyBots.transport.executor import Action, AttemptPlan, RequestExecutor, RequestState
from AnarchyBots.transport.hooks import HookRunner, TransportHooks
from AnarchyBots.transport.spec import ApiResponse, RawResponse, RequestSpec
from AnarchyBots.transport.stats import PoolStats, TransportCounters, inspect_pool
from AnarchyBots.utils.aio import wait_within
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

__all__ = ["AsyncTransport"]

_log = logging.getLogger("AnarchyBots.transport")
_HTTPX_ERRORS = (httpx.HTTPError, httpx.InvalidURL, httpx.StreamError, OSError)


class AsyncTransport:
    """Executes :class:`RequestSpec` objects over HTTP with rate limiting, retries and hooks.

    One instance belongs to exactly one bot: it owns the connection pool, the circuit breaker, the idempotency
    tracker and the concurrency bound. It is safe to share between tasks of **one** event loop.

    Args:
        config: Validated client configuration.
        credentials: Provides the bot token (asked before every attempt, so replacing it takes effect at once).
        bot_id_getter: Returns the verified bot id (for error context / metrics); may return ``None``.
        limiter: Optional client-side rate limiter (:class:`RateLimitGate`).
        httpx_transport: Inject an ``httpx.AsyncBaseTransport`` (tests: ``httpx.MockTransport``, respx).
        hooks: :class:`TransportHooks` and/or objects exposing ``on_request/on_response/on_error/on_retry``.
        clock: Injectable clock (monotonic timing and retry sleeps).
        policy / tracker / breaker: Optional pre-built collaborators (default: built from ``config``).
        tls_context: A pre-built, verifying ``ssl.SSLContext`` shared with other transports (see
            :func:`~AnarchyBots.transport._httpx.check_tls_context`); never closed or mutated by the SDK.
    """

    def __init__(
        self,
        config: ClientConfig,
        credentials: CredentialProvider,
        *,
        bot_id_getter: Callable[[], str | None] | None = None,
        limiter: RateLimitGate | None = None,
        httpx_transport: httpx.AsyncBaseTransport | None = None,
        hooks: Iterable[object] | TransportHooks | None = None,
        clock: Clock | None = None,
        policy: RetryPolicy | None = None,
        tracker: IdempotencyTracker | None = None,
        breaker: CircuitBreaker | None = None,
        tls_context: ssl.SSLContext | None = None,
    ) -> None:
        self._config = config
        self._credentials = credentials
        self._limiter = limiter
        self._clock: Clock = clock if clock is not None else SystemClock()
        self._hooks = HookRunner(TransportHooks.collect(hooks))
        self._executor = RequestExecutor(
            config,
            policy=policy,
            tracker=tracker,
            breaker=breaker,
            clock=self._clock,
            bot_id_getter=bot_id_getter,
            secrets_getter=self._secrets,
        )
        self._client = httpx.AsyncClient(
            transport=httpx_transport,
            **build_client_kwargs(
                config,
                injected_transport=httpx_transport is not None,
                tls_context=tls_context,
            ),
        )
        disable_cookies(self._client)
        self._sem = asyncio.Semaphore(config.http.max_concurrency)
        self._counters = TransportCounters()
        self._idle = asyncio.Event()
        self._idle.set()
        self._closing = False
        self._closed = False

    # ------------------------------------------------------------------ properties
    @property
    def config(self) -> ClientConfig:
        return self._config

    @property
    def executor(self) -> RequestExecutor:
        """The sans-IO engine (retry policy, breaker and idempotency tracker live on it)."""
        return self._executor

    @property
    def closed(self) -> bool:
        return self._closing or self._closed

    def __repr__(self) -> str:
        return f"AsyncTransport(base_url={self._config.http.base_url!r}, closed={self.closed})"

    # ------------------------------------------------------------------ credentials
    def replace_credentials(self, credentials: CredentialProvider) -> None:
        """Swap the credential provider; takes effect from the next attempt (in-flight attempts keep the old)."""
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
    async def request(self, spec: RequestSpec) -> ApiResponse:
        """Perform one logical API call (rate limit -> hooks -> HTTP -> classify -> retry) and return it parsed.

        Raises:
            ValidationError: the spec/body is invalid (nothing was sent).
            ClosedClientError: the transport is closed.
            LocalRateLimitError: the client-side limiter refused or timed out.
            APIError: the server answered with an Anarchy error (class chosen by the stable ``anarchy:error`` cause).
            NetworkError / RequestTimeoutError / ProtocolError: transport-level failure.
            DeliveryUncertainError: a state-changing request may or may not have been applied.
            CircuitOpenError: the optional circuit breaker is open.
            asyncio.CancelledError: the caller cancelled (resources are released; the outcome of a state-changing
                request is then unknown - use an idempotency key to find out).
        """
        self._ensure_open()
        state = self._executor.start(spec)
        self._counters.request_started()
        self._idle.clear()
        try:
            return await self._run(state)
        except Exception:
            self._counters.error()
            raise
        finally:
            self._executor.release(state)
            if self._counters.request_finished() == 0:
                self._idle.set()

    async def aclose(self, *, grace: float = 0.0) -> None:
        """Stop accepting requests, optionally wait up to ``grace`` seconds for in-flight ones, then close.

        Idempotent. In-flight requests that outlive the grace period fail with :class:`ClosedClientError`
        (never retried).
        """
        if self._closed:
            return
        self._closing = True
        if grace > 0 and self._counters.in_flight:
            with contextlib.suppress(TimeoutError):
                await wait_within(self._idle.wait(), grace)
        self._closed = True
        await self._client.aclose()

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        await self.aclose()

    def pool_stats(self) -> PoolStats:
        """Counters plus (where httpx exposes it) connection-pool occupancy."""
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

    async def _run(self, state: RequestState) -> ApiResponse:
        while True:
            if self._closing:
                closed = ClosedClientError(
                    "The transport was closed while the request was in progress."
                )
                raise self._executor.abort_error(state, closed)

            plan = self._executor.begin_attempt(state)
            try:
                if self._limiter is not None:
                    await self._limiter.acquire(state.spec.endpoint, thread_id=state.spec.thread_id)
                await self._hooks.arun_request(plan.info)
            except Exception as exc:
                self._executor.release(state)
                wrapped = self._executor.abort_error(state, exc)
                if wrapped is exc:
                    raise
                raise wrapped from exc

            self._counters.attempt()
            action = await self._attempt(state, plan)

            if action.response_info is not None:
                await self._hooks.arun_soft("on_response", action.response_info)
            if action.error_info is not None:
                await self._hooks.arun_soft("on_error", action.error_info)

            if action.kind == "done":
                assert action.response is not None  # noqa: S101 - invariant of the executor
                return action.response
            if action.kind == "raise":
                assert action.error is not None  # noqa: S101
                raise action.error

            self._counters.retry()
            if action.retry_info is not None:
                await self._hooks.arun_soft("on_retry", action.retry_info)
            await self._clock.sleep(action.delay)

    async def _attempt(self, state: RequestState, plan: AttemptPlan) -> Action:
        t0 = self._clock.monotonic()
        scope: asyncio.Timeout | None = None
        try:
            token = self._credentials.get_token()
            headers = {**plan.headers, "Authorization": authorization_header(token)}
            scope = asyncio.timeout(plan.remaining)
            async with scope, self._sem:
                raw = await self._exchange(plan, headers)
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
            if scope is not None and scope.expired():
                return self._executor.on_total_timeout(state, duration)
            return self._executor.on_exception(state, exc, duration)
        duration = self._clock.monotonic() - t0
        await self._note_limiter(state, raw)
        return self._executor.on_response(state, raw, duration)

    async def _note_limiter(self, state: RequestState, raw: RawResponse) -> None:
        """Tell the limiter what the server answered (a ``429`` cooldown must reach *every* backend).

        ``anote_response`` is preferred: it also awaits the cooldown into async-only shared stores
        (Redis). A limiter without it gets the synchronous ``note_response``."""
        limiter = self._limiter
        if limiter is None:
            return
        status, rule, retry_after = self._executor.limiter_facts(raw, self._clock.time())
        endpoint, thread_id = state.spec.endpoint, state.spec.thread_id
        try:
            anote = getattr(limiter, "anote_response", None)
            if anote is not None and inspect.iscoroutinefunction(anote):
                await anote(
                    endpoint, status=status, rule=rule, retry_after=retry_after, thread_id=thread_id
                )
            else:
                limiter.note_response(
                    endpoint, status=status, rule=rule, retry_after=retry_after, thread_id=thread_id
                )
        except Exception:
            _log.warning("rate limiter failed to record a response", exc_info=True)

    async def _exchange(self, plan: AttemptPlan, headers: dict[str, str]) -> RawResponse:
        request = self._client.build_request(
            plan.method,
            plan.url,
            params=dict(plan.query) or None,
            content=plan.content,
            headers=headers,
            timeout=plan.timeout,
        )
        response = await self._client.send(request, stream=True, follow_redirects=False)
        try:
            limit = self._config.http.max_response_bytes
            declared = _declared_length(response)
            if declared is not None and declared > limit:
                return RawResponse(response.status_code, response.headers, b"", overflow=True)
            chunks: list[bytes] = []
            total = 0
            async for chunk in response.aiter_bytes():
                total += len(chunk)
                if total > limit:
                    return RawResponse(response.status_code, response.headers, b"", overflow=True)
                chunks.append(chunk)
            return RawResponse(response.status_code, response.headers, b"".join(chunks))
        finally:
            await response.aclose()


def _declared_length(response: httpx.Response) -> int | None:
    value = response.headers.get("content-length")
    if value is None:
        return None
    try:
        length = int(value)
    except ValueError:
        return None
    return length if length >= 0 else None
