"""Adapter that plugs metrics, tracing and logging into the transport hook interface.

Usage::

    from AnarchyBots.observability import InMemoryMetrics, ObservabilityHooks

    metrics = InMemoryMetrics()  # or PrometheusMetrics() / OpenTelemetryMetrics()
    hooks = ObservabilityHooks(metrics=metrics, logger=logger)
    bot = AsyncAnarchyClient(token=TOKEN, hooks=[hooks])

:class:`ObservabilityHooks` implements the four duck-typed hook methods of
:mod:`AnarchyBots.transport.hooks` (``on_request`` / ``on_response`` / ``on_error`` / ``on_retry``).
It only ever sees the *redacted, frozen views* the transport hands to hooks (no token, no
``Authorization`` header, no bodies, no URL is recorded) and it is built so that it can **never**
break traffic: an ``on_request`` hook that raises would veto the call, therefore every method here
catches its own failures, counts them in :attr:`faults` and logs the first one (and then one in a
thousand) instead of propagating.

Create **one instance per client** (they are cheap) and share the recorder between clients; with the
opt-in ``bot`` label the recorder tells bots apart by a bounded, hashed id.

What is recorded (see :mod:`AnarchyBots.observability.metrics` for the schema):

* every attempt: ``anarchy_http_requests_total{endpoint,method,status_class}`` and latency;
* API errors by stable cause, transport failures by SDK error class, HTTP 429 by reported rule;
* retries by reason, in-flight attempts;
* optional spans (one per attempt) and structured log records (DEBUG per attempt, INFO per retry,
  WARNING for terminal failures / 429 / slow requests).
"""

from __future__ import annotations

import logging
import threading
from collections.abc import Mapping
from typing import TYPE_CHECKING, Any, Final, cast

from AnarchyBots.observability.labels import (
    cause_label,
    endpoint_label,
    error_type_label,
    method_label,
    retry_reason_label,
    rule_label,
    status_class,
)
from AnarchyBots.observability.logging import InstanceLogger, get_logger
from AnarchyBots.observability.metrics import (
    API_ERRORS,
    HTTP_FAILURES,
    HTTP_IN_FLIGHT,
    HTTP_REQUEST_DURATION,
    HTTP_REQUESTS,
    HTTP_RETRIES,
    POOL_CONNECTIONS,
    RATE_LIMIT_429,
    MetricsRecorder,
    NullMetrics,
)
from AnarchyBots.observability.recorders import record_rate_limit_rejection, record_rate_limit_wait
from AnarchyBots.observability.tracing import NULL_SPAN, NullTracer, Span, Tracer

if TYPE_CHECKING:
    from AnarchyBots.transport.hooks import ErrorInfo, RequestInfo, ResponseInfo, RetryInfo

__all__ = ["ObservabilityHooks"]

_ATTEMPT_KEY = tuple[str, int]
_FAULT_LOG_EVERY: Final = 1000


class ObservabilityHooks:
    """Transport hook object producing metrics, spans and structured logs. See the module docstring.

    Args:
        metrics: Recorder (default :class:`NullMetrics`: telemetry off).
        tracer: Tracer (default :class:`NullTracer`: tracing off).
        logger: :class:`InstanceLogger` or stdlib logger (default: the ``AnarchyBots.transport``
            logger at ``WARNING``). Per-attempt DEBUG records are only produced if the logger
            enables DEBUG.
        bot_id: Verified bot id. May be supplied later with :meth:`set_bot`; if never supplied the
            id carried by the first request view is adopted.
        bot_kind: ``"developer"`` / ``"community"`` (only used for the opt-in ``bot_kind`` label).
        slow_request_threshold: Seconds above which an attempt is logged at WARNING (``None``
            disables).
        max_tracked_attempts: Upper bound on attempts tracked between ``on_request`` and completion;
            the oldest are evicted (and their spans ended as ``abandoned``) so a hook that never
            gets its completion call (e.g. a cancelled task) cannot leak memory.
    """

    def __init__(
        self,
        *,
        metrics: MetricsRecorder | None = None,
        tracer: Tracer | None = None,
        logger: InstanceLogger | logging.Logger | None = None,
        bot_id: str | None = None,
        bot_kind: str | None = None,
        slow_request_threshold: float | None = None,
        max_tracked_attempts: int = 4096,
    ) -> None:
        if max_tracked_attempts < 1:
            raise ValueError("max_tracked_attempts must be >= 1")
        if slow_request_threshold is not None and slow_request_threshold <= 0:
            raise ValueError("slow_request_threshold must be > 0")
        self._base_metrics: MetricsRecorder = metrics if metrics is not None else NullMetrics()
        self._tracer: Tracer = tracer if tracer is not None else NullTracer()
        if isinstance(logger, InstanceLogger):
            self._log = logger
        else:
            self._log = InstanceLogger(logger if logger is not None else get_logger("transport"))
        self._bot_id = bot_id
        self._bot_kind = bot_kind
        if bot_id is not None and self._log.bot_id is None:
            self._log.set_bot_id(bot_id)
        self._m: MetricsRecorder = self._base_metrics.bind(bot_id=bot_id, bot_kind=bot_kind)
        self._metrics_on = self._m.enabled
        self._tracer_on = self._tracer.enabled
        self._slow = slow_request_threshold
        self._max_tracked = max_tracked_attempts
        self._lock = threading.Lock()
        self._open: dict[_ATTEMPT_KEY, Span] = {}
        self._faults = 0
        self._evicted = 0

    # ------------------------------------------------------------------------------------------
    # state
    @property
    def metrics(self) -> MetricsRecorder:
        """The recorder bound to this hook's bot - pass it to
        :mod:`AnarchyBots.observability.recorders`."""
        return self._m

    @property
    def logger(self) -> InstanceLogger:
        return self._log

    @property
    def faults(self) -> int:
        """How many times a hook body failed internally (and was contained)."""
        return self._faults

    @property
    def evicted(self) -> int:
        """Attempts dropped from tracking because ``max_tracked_attempts`` was exceeded."""
        return self._evicted

    @property
    def in_flight(self) -> int:
        """Attempts between ``on_request`` and their completion call."""
        return len(self._open)

    def set_bot(self, bot_id: str | None, bot_kind: str | None = None) -> None:
        """(Re)bind to the verified bot identity (known after the first successful ``GET /me``)."""
        self._bot_id = bot_id
        if bot_kind is not None:
            self._bot_kind = bot_kind
        self._m = self._base_metrics.bind(bot_id=self._bot_id, bot_kind=self._bot_kind)
        self._metrics_on = self._m.enabled
        self._log.set_bot_id(bot_id)

    # -------------------------------------------------------------------------------- hook
    # interface
    def on_request(self, info: RequestInfo) -> None:
        """Before every attempt. Never raises (a raising request hook would abort the call)."""
        try:
            if self._bot_id is None and info.bot_id is not None:
                self.set_bot(info.bot_id)
            span: Span = NULL_SPAN
            if self._tracer_on:
                ep = endpoint_label(info.endpoint)
                span = self._tracer.start_span(
                    ep,
                    {
                        "http.request.method": method_label(info.method),
                        "anarchy.endpoint": ep,
                        "anarchy.attempt": info.attempt,
                        "anarchy.safety": info.safety,
                    },
                )
            if self._metrics_on or self._tracer_on:  # nothing to correlate when telemetry is off
                count = self._track((info.request_id, info.attempt), span)
                if self._metrics_on:
                    self._m.set(HTTP_IN_FLIGHT, float(count))
            if self._log.enabled(logging.DEBUG):
                self._log.debug(
                    "http.request",
                    endpoint=info.endpoint,
                    attempt=info.attempt,
                    request_id=info.request_id,
                    safety=info.safety,
                    body_bytes=info.body_size,
                )
        except Exception as exc:
            self._fault("on_request", exc)

    def on_response(self, info: ResponseInfo) -> None:
        """After every HTTP answer (including error statuses)."""
        try:
            req = info.request
            span, remaining = self._finish((req.request_id, req.attempt))
            status = info.http_status
            if span is not None:
                span.set_attribute("http.response.status_code", status)
                if info.cause is not None:
                    span.set_attribute("anarchy.error_cause", cause_label(info.cause))
                if info.rule is not None:
                    span.set_attribute("anarchy.rule", rule_label(info.rule))
                if info.replayed:
                    span.set_attribute("anarchy.replayed", True)
                if status >= 400:
                    span.record_error(
                        cause_label(info.cause) if info.cause else status_class(status)
                    )
                span.end()
            if self._metrics_on:
                ep = endpoint_label(req.endpoint)
                method = method_label(req.method)
                self._m.inc(HTTP_REQUESTS, (ep, method, status_class(status)))
                self._m.observe(HTTP_REQUEST_DURATION, info.duration, (ep, method))
                if status == 429:
                    self._m.inc(RATE_LIMIT_429, (rule_label(info.rule),))
                if remaining is not None:
                    self._m.set(HTTP_IN_FLIGHT, float(remaining))
            self._log_response(info)
        except Exception as exc:
            self._fault("on_response", exc)

    def on_error(self, info: ErrorInfo) -> None:
        """After every failed attempt (network / timeout / protocol / API error)."""
        try:
            req = info.request
            span, remaining = self._finish((req.request_id, req.attempt))
            if span is not None:
                if info.http_status is not None:
                    span.set_attribute("http.response.status_code", info.http_status)
                if info.cause is not None:
                    span.set_attribute("anarchy.error_cause", cause_label(info.cause))
                span.set_attribute("anarchy.will_retry", info.will_retry)
                span.record_error(error_type_label(info.error_type))
                span.end()
            if self._metrics_on:
                ep = endpoint_label(req.endpoint)
                method = method_label(req.method)
                if info.http_status is None:
                    # no HTTP answer was seen, so on_response never counted this attempt
                    self._m.inc(HTTP_REQUESTS, (ep, method, status_class(None)))
                    self._m.observe(HTTP_REQUEST_DURATION, info.duration, (ep, method))
                if info.cause is not None:
                    self._m.inc(API_ERRORS, (ep, cause_label(info.cause)))
                else:
                    self._m.inc(HTTP_FAILURES, (ep, error_type_label(info.error_type)))
                if remaining is not None:
                    self._m.set(HTTP_IN_FLIGHT, float(remaining))
            self._log_error(info)
        except Exception as exc:
            self._fault("on_error", exc)

    def on_retry(self, info: RetryInfo) -> None:
        """Right before the transport sleeps ahead of another attempt."""
        try:
            if self._metrics_on:
                self._m.inc(
                    HTTP_RETRIES,
                    (endpoint_label(info.request.endpoint), retry_reason_label(info.reason)),
                )
            if self._log.enabled(logging.INFO):
                self._log.info(
                    "http.retry",
                    endpoint=info.request.endpoint,
                    next_attempt=info.next_attempt,
                    delay_s=round(info.delay, 3),
                    reason=info.reason,
                    status=info.http_status,
                    cause=info.cause,
                )
        except Exception as exc:
            self._fault("on_retry", exc)

    # ------------------------------------------------------------------- extra signals (called by
    # others)
    def on_rate_limit_wait(self, rule: str | None, waited: float) -> None:
        """A caller waited ``waited`` seconds for client-side quota (limiter integration point)."""
        try:
            record_rate_limit_wait(self._m, rule, waited)
            if self._log.enabled(logging.DEBUG):
                self._log.debug("ratelimit.wait", rule=rule, waited_s=round(waited, 3))
        except Exception as exc:
            self._fault("on_rate_limit_wait", exc)

    def on_rate_limit_rejected(self, rule: str | None, reason: str) -> None:
        """The client-side limiter refused a request (``queue_full`` / ``wait_timeout``)."""
        try:
            record_rate_limit_rejection(self._m, rule, reason)
            if self._log.enabled(logging.WARNING):
                self._log.warning("ratelimit.rejected", rule=rule, reason=reason)
        except Exception as exc:
            self._fault("on_rate_limit_rejected", exc)

    def observe_pool(self, stats: Any) -> None:
        """Publish connection-pool occupancy from a transport ``pool_stats()`` result.

        Accepts a mapping or object exposing ``active`` / ``idle`` connection counts (also
        ``active_connections`` / ``idle_connections`` and ``connections_active`` /
        ``connections_idle`` as on :class:`AnarchyBots.transport.stats.PoolStats`); missing values
        are skipped.
        """
        try:
            if not self._metrics_on:
                return
            for state, names in (
                ("active", ("active", "active_connections", "connections_active")),
                ("idle", ("idle", "idle_connections", "connections_idle")),
            ):
                value = _first(stats, names)
                if isinstance(value, (int, float)) and not isinstance(value, bool):
                    self._m.set(POOL_CONNECTIONS, float(value), (state,))
        except Exception as exc:
            self._fault("observe_pool", exc)

    # ------------------------------------------------------------------------------------------
    # internals
    def _track(self, key: _ATTEMPT_KEY, span: Span) -> int:
        evicted: Span | None = None
        with self._lock:
            self._open[key] = span
            if len(self._open) > self._max_tracked:
                oldest = next(iter(self._open))
                evicted = self._open.pop(oldest)
                self._evicted += 1
            count = len(self._open)
        if evicted is not None and evicted is not NULL_SPAN:
            evicted.record_error("abandoned")
            evicted.end()
        return count

    def _finish(self, key: _ATTEMPT_KEY) -> tuple[Span | None, int | None]:
        """Pop an attempt. Returns ``(real_span_or_None,
        remaining_in_flight_or_None_if_unknown_key)``."""
        if not (self._metrics_on or self._tracer_on):
            return None, None  # nothing was tracked
        with self._lock:
            span = self._open.pop(key, None)
            remaining = len(self._open)
        if span is None:
            return None, None
        return (None if span is NULL_SPAN else span), remaining

    def _log_response(self, info: ResponseInfo) -> None:
        status = info.http_status
        log = self._log
        if status == 429 and log.enabled(logging.WARNING):
            log.warning(
                "http.rate_limited",
                endpoint=info.request.endpoint,
                rule=info.rule,
                retry_after_s=info.retry_after,
                attempt=info.request.attempt,
                will_retry=info.will_retry,
            )
            return
        if self._slow is not None and info.duration >= self._slow and log.enabled(logging.WARNING):
            log.warning(
                "http.slow",
                endpoint=info.request.endpoint,
                status=status,
                duration_s=round(info.duration, 3),
                attempt=info.request.attempt,
            )
            return
        if log.enabled(logging.DEBUG):
            log.debug(
                "http.response",
                endpoint=info.request.endpoint,
                status=status,
                duration_ms=round(info.duration * 1000, 2),
                attempt=info.request.attempt,
                request_id=info.request.request_id,
                replayed=info.replayed,
                cause=info.cause,
            )

    def _log_error(self, info: ErrorInfo) -> None:
        log = self._log
        level = logging.INFO if info.will_retry else logging.WARNING
        if not log.enabled(level):
            return
        log.log(
            level,
            "http.attempt_failed" if info.will_retry else "http.failed",
            endpoint=info.request.endpoint,
            error_type=info.error_type,
            cause=info.cause,
            status=info.http_status,
            attempt=info.request.attempt,
            will_retry=info.will_retry,
            reason=info.reason,
            request_id=info.request.request_id,
            detail=info.message,
        )

    def _fault(self, where: str, exc: Exception) -> None:
        self._faults += 1
        if self._faults == 1 or self._faults % _FAULT_LOG_EVERY == 0:
            logging.getLogger("AnarchyBots.observability").warning(
                "observability hook %s failed (%s) - contained, traffic unaffected; faults=%d",
                where,
                type(exc).__name__,
                self._faults,
            )

    def __repr__(self) -> str:
        return (
            f"ObservabilityHooks(metrics={self._base_metrics!r}, tracer={self._tracer!r}, "
            f"in_flight={len(self._open)}, faults={self._faults})"
        )


def _first(stats: object, names: tuple[str, ...]) -> object:
    if isinstance(stats, Mapping):
        mapping = cast("Mapping[str, object]", stats)
        for name in names:
            if name in mapping:
                return mapping[name]
        return None
    for name in names:
        if hasattr(stats, name):
            return getattr(stats, name)
    return None
