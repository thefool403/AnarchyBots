"""Sans-IO request executor shared by :class:`AsyncTransport` and :class:`Transport`.

The executor performs **no I/O and never sleeps**. A driver (async or sync) runs this loop::

    state = executor.start(spec)                      # validate, serialise once, register idempotency key
    while True:
        plan = executor.begin_attempt(state)          # deadline / circuit-breaker / key-lifetime checks
        ... rate limiter, request hooks, HTTP exchange ...
        action = executor.on_response(state, raw, duration)   # or executor.on_exception(state, exc, duration)
        ... response / error hooks ...
        if action.kind == "done":  return action.response
        if action.kind == "raise": raise action.error
        sleep(action.delay)                           # kind == "retry"

Everything that decides *what an outcome means* lives here exactly once: envelope validation, API error
mapping, httpx failure classification, retry/uncertainty decisions, circuit-breaker accounting and redaction.
"""

from __future__ import annotations

import sys
import uuid
from dataclasses import dataclass
from types import MappingProxyType
from typing import TYPE_CHECKING, Any, Final, Literal, cast

import httpx

from AnarchyBots._version import __version__
from AnarchyBots.constants import (
    ENVELOPE_ERROR,
    ENVELOPE_STATUSCODE,
    ERROR_TABLE,
    HEADER_IDEMPOTENCY_KEY,
    HEADER_IDEMPOTENT_REPLAYED,
    HEADER_RATE_LIMIT_RULE,
    HEADER_RETRY_AFTER,
    Limits,
)
from AnarchyBots.exceptions import (
    AnarchyError,
    APIError,
    CircuitOpenError,
    DeliveryUncertainError,
    NetworkError,
    ProtocolError,
    RequestTimeoutError,
    ValidationError,
    error_from_response,
)
from AnarchyBots.retry.breaker import CircuitBreaker
from AnarchyBots.retry.idempotency import IdempotencyTracker, request_digest
from AnarchyBots.retry.policy import Outcome, RetryDecision, RetryPolicy, RetryReason
from AnarchyBots.transport.errors import Failure, classify_exception
from AnarchyBots.transport.hooks import (
    ErrorInfo,
    RequestInfo,
    ResponseInfo,
    RetryInfo,
    make_lazy_headers,
)
from AnarchyBots.transport.parsing import is_json_content_type, parse_retry_after, split_envelope
from AnarchyBots.transport.spec import ApiResponse, RawResponse, RequestSpec
from AnarchyBots.utils.clock import Clock, SystemClock
from AnarchyBots.utils.ids import new_idempotency_key
from AnarchyBots.utils.json import dumps_compact, loads_limited
from AnarchyBots.utils.redact import (
    REDACTED,
    preview,
    redact_headers,
    redact_mapping,
    redact_text,
)
from AnarchyBots.utils.sentinel import UNSET

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping, Sequence

    from AnarchyBots.config import ClientConfig

__all__ = ["Action", "AttemptPlan", "RequestExecutor", "RequestState"]

_JSON: Final = "application/json"
_PREVIEW_BYTES: Final = 256
_MIN_TIMEOUT: Final = 0.001
_MAX_CHAIN: Final = 8


def default_user_agent() -> str:
    py = f"python/{sys.version_info.major}.{sys.version_info.minor}"
    return f"AnarchyBots/{__version__} (unofficial; {py})"


@dataclass(frozen=True, slots=True)
class AttemptPlan:
    """Everything a driver needs to perform one HTTP exchange (no ``Authorization``: the driver adds it)."""

    attempt: int
    method: str
    url: str
    query: Mapping[str, str]
    headers: Mapping[str, str]
    content: bytes | None
    timeout: httpx.Timeout
    remaining: float | None
    info: RequestInfo


@dataclass(slots=True)
class RequestState:
    """Mutable bookkeeping of one logical request (one per ``request()`` call; never shared)."""

    spec: RequestSpec
    request_id: str
    started: float
    url: str
    content: bytes | None
    headers: dict[str, str]
    digest: bytes | None
    idempotency_key: str | None
    attempts: int = 0
    last_ambiguous: bool = False
    last_error: BaseException | None = None
    breaker_held: bool = False
    current_info: RequestInfo | None = None


@dataclass(frozen=True, slots=True)
class Action:
    """What the driver must do next."""

    kind: Literal["done", "retry", "raise"]
    response: ApiResponse | None = None
    error: BaseException | None = None
    delay: float = 0.0
    reason: str = ""
    response_info: ResponseInfo | None = None
    error_info: ErrorInfo | None = None
    retry_info: RetryInfo | None = None
    http_status: int | None = None
    rule: str | None = None
    retry_after: float | None = None
    cause: str | None = None


class RequestExecutor:
    """Pure decision engine for the transport. One instance per transport (i.e. per bot)."""

    def __init__(
        self,
        config: ClientConfig,
        *,
        policy: RetryPolicy | None = None,
        tracker: IdempotencyTracker | None = None,
        breaker: CircuitBreaker | None = None,
        clock: Clock | None = None,
        bot_id_getter: Callable[[], str | None] | None = None,
        secrets_getter: Callable[[], Sequence[str]] | None = None,
    ) -> None:
        self.config = config
        self.clock: Clock = clock if clock is not None else SystemClock()
        self.policy = policy if policy is not None else RetryPolicy.from_config(config.retry)
        self.tracker = tracker if tracker is not None else IdempotencyTracker(clock=self.clock)
        if breaker is None and config.retry.circuit_breaker is not None:
            breaker = CircuitBreaker.from_config(config.retry.circuit_breaker, clock=self.clock)
        self.breaker = breaker
        self._bot_id_getter = bot_id_getter
        self._secrets_getter = secrets_getter
        self._default_headers: dict[str, str] = {
            "Accept": _JSON,
            # API answers are small JSON documents: no compression means no decompression-bomb surface.
            "Accept-Encoding": "identity",
            "User-Agent": config.http.user_agent or default_user_agent(),
            **dict(config.http.extra_headers),
        }

    # ------------------------------------------------------------------ helpers
    def _bot_id(self) -> str | None:
        return self._bot_id_getter() if self._bot_id_getter is not None else None

    def _secrets(self) -> tuple[str, ...]:
        return tuple(self._secrets_getter()) if self._secrets_getter is not None else ()

    def _redact(self, text: str) -> str:
        return redact_text(text, self._secrets())

    def _scrub_api_error(self, err: APIError) -> APIError:
        """Remove the *exact* bot token / proxy URL from an error built from server-supplied text.

        ``error_from_response`` only knows secret *shapes* (``anb_...``, ``Bot <long token>``); a server
        (or an intermediary) that echoes the credential in another form - say inside
        ``anarchy:field`` - would otherwise leak it. The transport knows the literal secrets, so it
        removes them from every text the error exposes. Attributes are updated in place."""
        secrets = self._secrets()
        if not secrets:
            return err
        err.message = redact_text(err.message, secrets)
        err.args = (err.message,)
        if err.safe_message is not None:
            err.safe_message = redact_text(err.safe_message, secrets)
        if err.field is not None:
            err.field = redact_text(err.field, secrets)
        if err.rule is not None:
            err.rule = redact_text(err.rule, secrets)
        if err.body is not None:
            err.body = redact_mapping(err.body, secrets=secrets)
        return err

    def _ctx(self, state: RequestState, *, attempt: int | None = None) -> dict[str, Any]:
        return {
            "method": state.spec.method,
            "endpoint": state.spec.endpoint,
            "attempt": state.attempts if attempt is None else attempt,
            "request_id": state.request_id,
            "bot_id": self._bot_id(),
        }

    # ------------------------------------------------------------------ 1. start
    def start(self, spec: RequestSpec) -> RequestState:
        """Serialise the body **once** (so every retry is byte-identical) and register the idempotency key."""
        content: bytes | None
        headers = dict(self._default_headers)
        if spec.json is not UNSET:
            content = dumps_compact(spec.json)
            headers["Content-Type"] = _JSON
        elif spec.content is not None:
            content = spec.content
            headers["Content-Type"] = spec.content_type or "application/octet-stream"
        else:
            content = None
        if content is not None and len(content) > Limits.REQUEST_MAX_BYTES:
            raise ValidationError(
                f"request body is {len(content)} bytes, above the {Limits.REQUEST_MAX_BYTES}-byte limit",
                field="body",
                limit=Limits.REQUEST_MAX_BYTES,
                bot_id=self._bot_id(),
            )
        headers.update(spec.headers)

        key: str | None = None
        digest: bytes | None = None
        if spec.safety == "keyed":
            key = spec.idempotency_key or new_idempotency_key()
            headers[HEADER_IDEMPOTENCY_KEY] = key
            query_part = "&".join(f"{k}={v}" for k, v in sorted(spec.query.items()))
            digest = request_digest(spec.method, f"{spec.path}?{query_part}", content)
            self.tracker.register(spec.thread_id, key, digest)

        return RequestState(
            spec=spec,
            request_id=uuid.uuid4().hex[:16],
            started=self.clock.monotonic(),
            url=f"{self.config.http.api_base_url}{spec.path}",
            content=content,
            headers=headers,
            digest=digest,
            idempotency_key=key,
        )

    # ------------------------------------------------------------------ 2. begin attempt
    def remaining(self, state: RequestState) -> float | None:
        """Seconds left before ``http.total_timeout`` (``None`` = unlimited)."""
        total = self.config.http.total_timeout
        if total is None:
            return None
        return total - (self.clock.monotonic() - state.started)

    def begin_attempt(self, state: RequestState) -> AttemptPlan:
        """Run pre-flight checks for the next attempt and describe it.

        Raises:
            RequestTimeoutError: the overall ``total_timeout`` elapsed (``phase="total"``).
            CircuitOpenError: the optional breaker rejected the call.
            DeliveryUncertainError: one of the above happened *after* an ambiguous attempt of a state-changing
                request, so the earlier attempt may have been applied.
        """
        spec = state.spec
        remaining = self.remaining(state)
        if remaining is not None and remaining <= 0:
            raise self._abort(
                state,
                RequestTimeoutError(
                    f"total timeout of {self.config.http.total_timeout:g}s elapsed for {spec.endpoint}",
                    phase="total",
                    **self._ctx(state),
                ),
            )
        if self.breaker is not None:
            try:
                self.breaker.before_call(
                    method=spec.method, endpoint=spec.endpoint, bot_id=self._bot_id()
                )
            except CircuitOpenError as exc:
                err = self._abort(state, exc)
                # keeps the failure that opened the breaker (or the wrapped original) as __cause__
                raise err from err.__cause__
            state.breaker_held = True
        if state.idempotency_key is not None and state.digest is not None:
            if (
                state.attempts > 0
                and not self.policy.allow_retry_beyond_dedup
                and self.tracker.age(spec.thread_id, state.idempotency_key) is None
            ):
                # The key outlived the server's 10-minute deduplication window while we were waiting:
                # another attempt could double-post.
                self.release(state)
                raise self._uncertain(
                    state,
                    RequestTimeoutError(
                        "the idempotency key outlived the server's 10-minute deduplication window",
                        phase="total",
                        **self._ctx(state),
                    ),
                )
            self.tracker.register(spec.thread_id, state.idempotency_key, state.digest)

        state.attempts += 1
        timeout = self._timeout(spec, remaining)
        redacted = {**state.headers, "Authorization": REDACTED}
        info = RequestInfo(
            request_id=state.request_id,
            method=spec.method,
            endpoint=spec.endpoint,
            url=state.url,
            attempt=state.attempts,
            safety=spec.safety,
            headers=make_lazy_headers(redacted, redact_headers),
            body_size=0 if state.content is None else len(state.content),
            bot_id=self._bot_id(),
            idempotency_key=state.idempotency_key,
        )
        state.current_info = info
        return AttemptPlan(
            attempt=state.attempts,
            method=spec.method,
            url=state.url,
            query=spec.query,
            headers=state.headers,
            content=state.content,
            timeout=timeout,
            remaining=remaining,
            info=info,
        )

    def _timeout(self, spec: RequestSpec, remaining: float | None) -> httpx.Timeout:
        http = self.config.http
        read = (
            http.long_poll_read_timeout(spec.long_poll_wait)
            if spec.long_poll_wait is not None
            else http.read_timeout
        )
        values = {
            "connect": http.connect_timeout,
            "read": read,
            "write": http.write_timeout,
            "pool": http.pool_timeout,
        }
        if remaining is not None:
            cap = max(remaining, _MIN_TIMEOUT)
            values = {k: min(v, cap) for k, v in values.items()}
        return httpx.Timeout(**values)

    def release(self, state: RequestState) -> None:
        """Free a half-open breaker probe slot if the attempt ended without an outcome (e.g. cancelled)."""
        if state.breaker_held and self.breaker is not None:
            self.breaker.abandon()
        state.breaker_held = False

    def abort_error(self, state: RequestState, error: BaseException) -> BaseException:
        """Return ``error`` or, if an earlier ambiguous attempt of a state-changing request may have been
        applied, a :class:`DeliveryUncertainError` chained to it. Used for failures *between* attempts
        (rate-limiter, hooks, closed client, breaker, deadline)."""
        return self._abort(state, error)

    def _abort(self, state: RequestState, error: BaseException) -> BaseException:
        """Wrap a pre-flight failure as *uncertain* if an earlier ambiguous attempt may have been applied."""
        if state.attempts > 0 and state.last_ambiguous and state.spec.safety in ("keyed", "unsafe"):
            return self._uncertain(state, error)
        return error

    def _uncertain(self, state: RequestState, original: BaseException) -> DeliveryUncertainError:
        spec = state.spec
        key = state.idempotency_key
        if key is None:
            advice = "Check the resource before repeating the operation."
        elif self.tracker.age(spec.thread_id, key) is None:
            advice = (
                "The idempotency key has expired (the server remembers it for 10 minutes): "
                "check the chat before sending again."
            )
        else:
            advice = "Retry with the SAME idempotency key within 10 minutes to find out safely."
        err = DeliveryUncertainError(
            f"The outcome of {spec.endpoint} is unknown: the request may have been applied "
            f"({type(original).__name__} after {max(state.attempts, 1)} attempt(s)). {advice}",
            idempotency_key=key,
            **self._ctx(state, attempt=max(state.attempts, 1)),
        )
        err.__cause__ = original
        return err

    @staticmethod
    def limiter_facts(raw: RawResponse, now: float) -> tuple[int, str | None, float | None]:
        """``(status, X-RateLimit-Rule, Retry-After seconds)`` of an answer, for the rate limiter."""
        return (
            raw.status,
            raw.headers.get(HEADER_RATE_LIMIT_RULE),
            parse_retry_after(raw.headers.get(HEADER_RETRY_AFTER), now=now),
        )

    # ------------------------------------------------------------------ 3a. exception path
    def on_exception(self, state: RequestState, exc: BaseException, duration: float) -> Action:
        """Classify a low-level failure (httpx / socket / ssl) and decide what to do."""
        self._scrub_exception_chain(exc)
        failure = classify_exception(exc)
        outcome = Outcome(
            kind=failure.kind,
            request_sent=failure.request_sent,
            tls=failure.tls,
        )
        error = self._error_from_failure(state, failure, exc)
        return self._fail(state, outcome=outcome, error=error, duration=duration, raw=None)

    def on_total_timeout(self, state: RequestState, duration: float) -> Action:
        """The overall ``total_timeout`` fired while an attempt was in flight (never retried)."""
        spec = state.spec
        error: AnarchyError = RequestTimeoutError(
            f"total timeout of {self.config.http.total_timeout}s elapsed for {spec.endpoint}",
            phase="total",
            **self._ctx(state),
        )
        if self.breaker is not None:
            self.breaker.record_failure(error)
        state.breaker_held = False
        state.last_error = error
        final: BaseException = error
        if spec.safety in ("keyed", "unsafe"):
            state.last_ambiguous = True
            final = self._uncertain(state, error)
        info = self._error_info(
            state,
            final,
            duration,
            will_retry=False,
            reason="total_timeout",
            cause=None,
            status=None,
        )
        return Action(kind="raise", error=final, reason="total_timeout", error_info=info)

    def _scrub_exception_chain(self, exc: BaseException) -> None:
        """Redact secrets from the text of a (third-party) exception and its chain, in place.

        The raw exception is chained as ``__cause__`` for debugging; this guarantees that a secret echoed by a
        proxy, an injected transport or a library message can never surface through a traceback.
        """
        current: BaseException | None = exc
        for _ in range(_MAX_CHAIN):
            if current is None:
                return
            if current.args:
                cleaned = tuple(
                    self._redact(arg) if isinstance(arg, str) else arg for arg in current.args
                )
                if cleaned != current.args:
                    current.args = cleaned
            current = current.__cause__ or current.__context__

    def _error_from_failure(
        self, state: RequestState, failure: Failure, exc: BaseException
    ) -> AnarchyError:
        ctx = self._ctx(state)
        detail = self._redact(str(exc)).strip()
        text = f"{failure.summary} ({state.spec.endpoint})"
        if detail and detail != failure.summary:
            text = f"{text}: {detail[:200]}"
        err: AnarchyError
        if failure.kind == "timeout":
            err = RequestTimeoutError(text, phase=failure.phase, **ctx)
        elif failure.kind == "network":
            err = NetworkError(text, reason=failure.reason, **ctx)
        else:
            err = ProtocolError(text, **ctx)
        err.__cause__ = exc
        return err

    # ------------------------------------------------------------------ 3b. response path
    def on_response(self, state: RequestState, raw: RawResponse, duration: float) -> Action:
        """Validate an HTTP answer and decide: done, retry or raise."""
        spec = state.spec
        status = raw.status
        headers = raw.headers
        retry_after = parse_retry_after(headers.get(HEADER_RETRY_AFTER), now=self.clock.time())
        rule = headers.get(HEADER_RATE_LIMIT_RULE)
        replayed = (headers.get(HEADER_IDEMPOTENT_REPLAYED) or "").strip().lower() == "true"
        max_bytes = self.config.http.max_response_bytes

        if raw.overflow:
            proto_err = ProtocolError(
                f"response body from {spec.endpoint} exceeds the {max_bytes}-byte limit",
                http_status=status,
                **self._ctx(state),
            )
            return self._fail(
                state,
                outcome=Outcome("protocol", status=status),
                error=proto_err,
                duration=duration,
                raw=raw,
                retry_after=retry_after,
                rule=rule,
            )
        if 300 <= status < 400 or status < 200:
            proto_err = ProtocolError(
                f"unexpected HTTP {status} from {spec.endpoint}: redirects are never followed and the bot "
                "token is never forwarded to another location",
                http_status=status,
                **self._ctx(state),
            )
            return self._fail(
                state,
                outcome=Outcome("protocol", status=status),
                error=proto_err,
                duration=duration,
                raw=raw,
                retry_after=retry_after,
                rule=rule,
            )

        obj, problem = self._decode_body(raw, lenient=status >= 400)

        if 200 <= status < 300:
            return self._on_success_status(
                state,
                raw,
                obj,
                problem,
                duration,
                retry_after=retry_after,
                rule=rule,
                replayed=replayed,
            )

        # ---- 4xx / 5xx ----
        ctx = self._ctx(state)
        err: AnarchyError
        norm_headers = self._normalised_headers(headers, retry_after)
        if obj is not None:
            err = self._scrub_api_error(
                error_from_response(http_status=status, body=obj, headers=norm_headers, **ctx)
            )
            outcome = Outcome(
                "response", status=status, cause=_cause_of(err), retry_after=retry_after
            )
        elif status in (401, 429):
            # 1:1 documented status -> cause (invalid_token / rate_limited): keep the typed error.
            err = error_from_response(http_status=status, body=None, headers=norm_headers, **ctx)
            outcome = Outcome("response", status=status, cause=None, retry_after=retry_after)
        else:
            err = ProtocolError(
                f"HTTP {status} from {spec.endpoint} without a valid Anarchy JSON error body ({problem})",
                http_status=status,
                body_preview=self._body_preview(raw),
                **ctx,
            )
            outcome = Outcome("response", status=status, cause=None, retry_after=retry_after)
        return self._fail(
            state,
            outcome=outcome,
            error=err,
            duration=duration,
            raw=raw,
            retry_after=retry_after,
            rule=rule,
        )

    def _on_success_status(
        self,
        state: RequestState,
        raw: RawResponse,
        obj: dict[str, Any] | None,
        problem: str | None,
        duration: float,
        *,
        retry_after: float | None,
        rule: str | None,
        replayed: bool,
    ) -> Action:
        spec = state.spec
        status = raw.status
        ctx = self._ctx(state)

        if obj is None:
            if problem == "empty" and spec.allow_empty:
                obj = {}
            else:
                err = ProtocolError(
                    f"invalid {status} response from {spec.endpoint}: {_PROBLEMS.get(problem or '', problem)}",
                    http_status=status,
                    body_preview=self._body_preview(raw) if problem != "empty" else None,
                    **ctx,
                )
                return self._fail(
                    state,
                    outcome=Outcome("protocol", status=status),
                    error=err,
                    duration=duration,
                    raw=raw,
                    retry_after=retry_after,
                    rule=rule,
                )

        data, statuscode, timestamp, dur = split_envelope(obj)
        api_failed = (statuscode is not None and statuscode != 0) or isinstance(
            obj.get(ENVELOPE_ERROR), str
        )
        if api_failed:
            # An API-level error inside an HTTP 2xx: branch on the stable cause, not on the status.
            api_err = self._scrub_api_error(
                error_from_response(
                    http_status=status,
                    body=obj,
                    headers=self._normalised_headers(raw.headers, retry_after),
                    **ctx,
                )
            )
            cause = _cause_of(api_err)
            table_entry = ERROR_TABLE.get(cause) if cause else None
            effective = table_entry[0] if table_entry else status
            outcome = Outcome("response", status=effective, cause=cause, retry_after=retry_after)
            return self._fail(
                state,
                outcome=outcome,
                error=api_err,
                duration=duration,
                raw=raw,
                retry_after=retry_after,
                rule=rule,
            )
        if spec.expect_envelope and statuscode is None and not (spec.allow_empty and not obj):
            err = ProtocolError(
                f"response from {spec.endpoint} lacks the '{ENVELOPE_STATUSCODE}' envelope",
                http_status=status,
                body_preview=self._body_preview(raw),
                **ctx,
            )
            return self._fail(
                state,
                outcome=Outcome("protocol", status=status),
                error=err,
                duration=duration,
                raw=raw,
                retry_after=retry_after,
                rule=rule,
            )

        # ---- success ----
        if self.breaker is not None:
            self.breaker.record_success()
        state.breaker_held = False
        response = ApiResponse(
            http_status=status,
            headers=raw.headers,
            data=data,
            statuscode=statuscode,
            timestamp=timestamp,
            duration=dur,
            replayed=replayed,
            request_id=state.request_id,
            attempts=state.attempts,
            raw=obj,
        )
        info = ResponseInfo(
            request=self._request_info(state),
            http_status=status,
            headers=make_lazy_headers(dict(raw.headers), redact_headers),
            duration=duration,
            replayed=replayed,
            retry_after=retry_after,
            rule=rule,
            cause=None,
            will_retry=False,
        )
        return Action(
            kind="done",
            response=response,
            response_info=info,
            http_status=status,
            rule=rule,
            retry_after=retry_after,
        )

    # ------------------------------------------------------------------ shared failure handling
    def _fail(
        self,
        state: RequestState,
        *,
        outcome: Outcome,
        error: AnarchyError,
        duration: float,
        raw: RawResponse | None,
        retry_after: float | None = None,
        rule: str | None = None,
    ) -> Action:
        spec = state.spec
        state.last_error = error
        self._settle_breaker(state, outcome, error)

        elapsed = self.clock.monotonic() - state.started
        key_age = None
        if spec.safety == "keyed" and state.idempotency_key is not None:
            age = self.tracker.age(spec.thread_id, state.idempotency_key)
            # No entry means the key expired (or was evicted): fail closed, treat it as fully aged.
            key_age = age if age is not None else max(elapsed, self.tracker.ttl)
        decision = self.policy.decide(
            safety=spec.safety,
            attempts_made=state.attempts,
            elapsed=elapsed,
            outcome=outcome,
            key_age=key_age,
        )
        decision = self._apply_total_deadline(decision, elapsed, spec, outcome)
        state.last_ambiguous = spec.safety in ("keyed", "unsafe") and self.policy.is_ambiguous(
            outcome
        )

        status = outcome.status
        cause = outcome.cause
        if decision.retry:
            retry_info = RetryInfo(
                request=self._request_info(state),
                next_attempt=state.attempts + 1,
                delay=decision.delay,
                reason=decision.reason,
                error_type=type(error).__name__,
                http_status=status,
                cause=cause,
            )
            return Action(
                kind="retry",
                delay=decision.delay,
                reason=decision.reason,
                error=error,
                response_info=self._response_info(
                    state,
                    raw,
                    duration,
                    outcome,
                    will_retry=True,
                    delay=decision.delay,
                    rule=rule,
                    retry_after=retry_after,
                ),
                error_info=self._error_info(
                    state,
                    error,
                    duration,
                    will_retry=True,
                    reason=decision.reason,
                    cause=cause,
                    status=status,
                    delay=decision.delay,
                ),
                retry_info=retry_info,
                http_status=status,
                rule=rule,
                retry_after=retry_after,
                cause=cause,
            )

        final: BaseException = error
        if decision.delivery_uncertain:
            final = self._uncertain(state, error)
        return Action(
            kind="raise",
            error=final,
            reason=decision.reason,
            response_info=self._response_info(
                state,
                raw,
                duration,
                outcome,
                will_retry=False,
                delay=None,
                rule=rule,
                retry_after=retry_after,
            ),
            error_info=self._error_info(
                state,
                final,
                duration,
                will_retry=False,
                reason=decision.reason,
                cause=cause,
                status=status,
            ),
            http_status=status,
            rule=rule,
            retry_after=retry_after,
            cause=cause,
        )

    def _apply_total_deadline(
        self, decision: RetryDecision, elapsed: float, spec: RequestSpec, outcome: Outcome
    ) -> RetryDecision:
        total = self.config.http.total_timeout
        if decision.retry and total is not None and elapsed + decision.delay >= total:
            uncertain = spec.safety in ("keyed", "unsafe") and self.policy.is_ambiguous(outcome)
            return RetryDecision(False, 0.0, RetryReason.MAX_ELAPSED, delivery_uncertain=uncertain)
        return decision

    @staticmethod
    def _counts_as_outage(outcome: Outcome) -> bool:
        if outcome.kind in ("network", "timeout"):
            return not outcome.tls
        status = outcome.status or 0
        if outcome.kind == "protocol":
            return status == 0 or status >= 500 or 200 <= status < 300
        return status >= 500

    def _settle_breaker(self, state: RequestState, outcome: Outcome, error: BaseException) -> None:
        """Feed the circuit breaker: outages count, any real answer heals, local problems say nothing."""
        state.breaker_held = False
        if self.breaker is None:
            return
        if self._counts_as_outage(outcome):
            self.breaker.record_failure(error)
        elif outcome.kind == "response" or (
            outcome.kind == "protocol" and outcome.status is not None
        ):
            self.breaker.record_success()  # the service answered (429 / 4xx / redirect): not an outage
        else:
            self.breaker.abandon()  # TLS / local protocol problems tell nothing about service health

    # ------------------------------------------------------------------ hook views
    def _request_info(self, state: RequestState) -> RequestInfo:
        assert state.current_info is not None  # noqa: S101 - set by begin_attempt, internal invariant
        return state.current_info

    def _response_info(
        self,
        state: RequestState,
        raw: RawResponse | None,
        duration: float,
        outcome: Outcome,
        *,
        will_retry: bool,
        delay: float | None,
        rule: str | None,
        retry_after: float | None,
    ) -> ResponseInfo | None:
        if raw is None:
            return None
        return ResponseInfo(
            request=self._request_info(state),
            http_status=raw.status,
            headers=make_lazy_headers(dict(raw.headers), redact_headers),
            duration=duration,
            replayed=(raw.headers.get(HEADER_IDEMPOTENT_REPLAYED) or "").strip().lower() == "true",
            retry_after=retry_after,
            rule=rule,
            cause=outcome.cause,
            will_retry=will_retry,
            retry_delay=delay,
        )

    def _error_info(
        self,
        state: RequestState,
        error: BaseException,
        duration: float,
        *,
        will_retry: bool,
        reason: str,
        cause: str | None,
        status: int | None,
        delay: float | None = None,
    ) -> ErrorInfo:
        return ErrorInfo(
            request=self._request_info(state),
            error=error,
            error_type=type(error).__name__,
            message=self._redact(str(error)),
            duration=duration,
            will_retry=will_retry,
            reason=reason,
            retry_delay=delay,
            cause=cause,
            http_status=status,
        )

    # ------------------------------------------------------------------ small parsers
    def _decode_body(
        self, raw: RawResponse, *, lenient: bool
    ) -> tuple[dict[str, Any] | None, str | None]:
        """Return ``(object, problem)``; exactly one is ``None``."""
        if not raw.body.strip():
            return None, "empty"
        if not lenient and not is_json_content_type(raw.headers.get("content-type")):
            return None, "content_type"
        try:
            parsed = loads_limited(raw.body, max_bytes=self.config.http.max_response_bytes)
        except ProtocolError:
            return None, "malformed"
        if not isinstance(parsed, dict):
            return None, "structure"
        return cast("dict[str, Any]", parsed), None

    def _body_preview(self, raw: RawResponse) -> str | None:
        if not raw.body:
            return None
        text = raw.body[:_PREVIEW_BYTES].decode("utf-8", "replace")
        return preview(self._redact(text), _PREVIEW_BYTES)

    @staticmethod
    def _normalised_headers(headers: httpx.Headers, retry_after: float | None) -> dict[str, str]:
        """Headers for :func:`error_from_response` with ``Retry-After`` rewritten to plain seconds."""
        out = {k: v for k, v in headers.items() if k.lower() != HEADER_RETRY_AFTER.lower()}
        if retry_after is not None:
            out[HEADER_RETRY_AFTER] = repr(retry_after)
        return out


_PROBLEMS: Final[Mapping[str, str]] = MappingProxyType(
    {
        "empty": "empty body",
        "content_type": "content-type is not application/json",
        "malformed": "malformed JSON",
        "structure": "JSON body is not an object",
    }
)


def _cause_of(error: AnarchyError) -> str | None:
    return error.cause if isinstance(error, APIError) else None
