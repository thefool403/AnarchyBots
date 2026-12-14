"""Metric definitions and recorders (telemetry is **disabled by default**).

Design rules:

* The SDK talks only to the :class:`MetricsRecorder` protocol; Prometheus / OpenTelemetry are
  adapters.
* The default recorder is :class:`NullMetrics` - it does nothing and reports ``enabled == False`` so
  hot paths can skip even building label tuples.
* The metric *schema* (names, kinds, label names) is fixed in this module. Label **values** are
  bounded by :mod:`AnarchyBots.observability.labels`; recorders additionally cap the number of
  distinct series (``max_series``) so a bug can never become a cardinality explosion.
* Per-bot state lives on recorder *instances*; there is no global registry.
"""

from __future__ import annotations

import bisect
import threading
from dataclasses import dataclass
from enum import Enum
from typing import TYPE_CHECKING, Final, Protocol, runtime_checkable

from AnarchyBots.observability.labels import NO_BOT, NONE, BotLabeler, bot_kind_label

if TYPE_CHECKING:
    from collections.abc import Mapping

__all__ = [
    "ALL_METRICS",
    "API_ERRORS",
    "EVENTS_MISSED",
    "EVENTS_PROCESSED",
    "EVENT_DURATION",
    "EVENT_QUEUE_DEPTH",
    "HANDLER_FAILURES",
    "HTTP_FAILURES",
    "HTTP_IN_FLIGHT",
    "HTTP_REQUESTS",
    "HTTP_REQUEST_DURATION",
    "HTTP_RETRIES",
    "LIVE_ROOMS",
    "LIVE_TRANSITIONS",
    "METRICS_BY_NAME",
    "POOL_CONNECTIONS",
    "RATE_LIMIT_429",
    "RATE_LIMIT_ACQUIRED",
    "RATE_LIMIT_REJECTIONS",
    "RATE_LIMIT_WAIT",
    "RATE_LIMIT_WAITED_TOTAL",
    "RATE_LIMIT_WAITING",
    "HistogramSnapshot",
    "InMemoryMetrics",
    "MetricKind",
    "MetricSpec",
    "MetricsRecorder",
    "NullMetrics",
    "RecorderBase",
]


class MetricKind(Enum):
    """Instrument type of a metric."""

    COUNTER = "counter"
    HISTOGRAM = "histogram"
    GAUGE = "gauge"


@dataclass(frozen=True, slots=True, eq=False)
class MetricSpec:
    """Static description of one metric.

    ``eq=False`` makes specs hash/compare by identity, which keeps recorder dictionary lookups on
    the hot path as cheap as possible (specs are module-level singletons).
    """

    name: str
    kind: MetricKind
    description: str
    labels: tuple[str, ...] = ()
    buckets: tuple[float, ...] | None = None
    unit: str = ""

    def __repr__(self) -> str:
        return f"MetricSpec({self.name!r})"


# ---------------------------------------------------------------------------------------------
# buckets
_LATENCY_BUCKETS: Final = (
    0.005,
    0.01,
    0.025,
    0.05,
    0.1,
    0.25,
    0.5,
    1.0,
    2.5,
    5.0,
    10.0,
    30.0,
    60.0,
)
_WAIT_BUCKETS: Final = (0.001, 0.01, 0.1, 0.5, 1.0, 2.5, 5.0, 10.0, 30.0, 60.0, 120.0)
_HANDLER_BUCKETS: Final = (0.001, 0.005, 0.025, 0.1, 0.5, 1.0, 2.5, 10.0, 30.0, 60.0)

# ------------------------------------------------------------------------------------------
# transport
HTTP_REQUESTS: Final = MetricSpec(
    "anarchy_http_requests_total",
    MetricKind.COUNTER,
    "HTTP request attempts sent to the Anarchy API (every retry is one attempt).",
    ("endpoint", "method", "status_class"),
)
HTTP_REQUEST_DURATION: Final = MetricSpec(
    "anarchy_http_request_duration_seconds",
    MetricKind.HISTOGRAM,
    "Latency of one HTTP attempt (connection, send and response headers/body).",
    ("endpoint", "method"),
    _LATENCY_BUCKETS,
    "seconds",
)
HTTP_IN_FLIGHT: Final = MetricSpec(
    "anarchy_http_requests_in_flight",
    MetricKind.GAUGE,
    "HTTP attempts currently in flight.",
)
API_ERRORS: Final = MetricSpec(
    "anarchy_api_errors_total",
    MetricKind.COUNTER,
    "Errors reported by the API, by stable anarchy:error cause (unknown causes -> 'other').",
    ("endpoint", "cause"),
)
HTTP_RETRIES: Final = MetricSpec(
    "anarchy_http_retries_total",
    MetricKind.COUNTER,
    "Retries scheduled by the retry engine, by reason.",
    ("endpoint", "reason"),
)
POOL_CONNECTIONS: Final = MetricSpec(
    "anarchy_http_pool_connections",
    MetricKind.GAUGE,
    "HTTP connection-pool connections by state (active / idle) where the transport can report it.",
    ("state",),
)

# ----------------------------------------------------------------------------------------- rate
# limits
RATE_LIMIT_WAIT: Final = MetricSpec(
    "anarchy_rate_limit_wait_seconds",
    MetricKind.HISTOGRAM,
    "Time spent waiting for client-side rate-limit quota.",
    ("rule",),
    _WAIT_BUCKETS,
    "seconds",
)
RATE_LIMIT_REJECTIONS: Final = MetricSpec(
    "anarchy_rate_limit_rejections_total",
    MetricKind.COUNTER,
    "Requests refused by the client-side limiter (queue full / max wait exceeded).",
    ("rule", "reason"),
)
RATE_LIMIT_429: Final = MetricSpec(
    "anarchy_rate_limit_server_429_total",
    MetricKind.COUNTER,
    "HTTP 429 responses received from the server, by reported rule.",
    ("rule",),
)

RATE_LIMIT_ACQUIRED: Final = MetricSpec(
    "anarchy_rate_limit_acquired_total",
    MetricKind.COUNTER,
    "Quota charges made by the client-side limiter (every attempt, retries included), by rule.",
    ("rule",),
)
RATE_LIMIT_WAITED_TOTAL: Final = MetricSpec(
    "anarchy_rate_limit_waited_seconds_total",
    MetricKind.COUNTER,
    "Total seconds callers spent waiting for client-side quota, by rule.",
    ("rule",),
    unit="seconds",
)
RATE_LIMIT_WAITING: Final = MetricSpec(
    "anarchy_rate_limit_waiting",
    MetricKind.GAUGE,
    "Callers currently queued for client-side quota.",
)
HTTP_FAILURES: Final = MetricSpec(
    "anarchy_http_failures_total",
    MetricKind.COUNTER,
    "Attempts that failed without a usable API answer, by SDK error class.",
    ("endpoint", "error_type"),
)

# ----------------------------------------------------------------------------------------------
# events
EVENTS_PROCESSED: Final = MetricSpec(
    "anarchy_events_processed_total",
    MetricKind.COUNTER,
    "Events handled by the dispatcher, by event type (unknown -> 'other') and outcome.",
    ("event_type", "outcome"),
)
EVENT_DURATION: Final = MetricSpec(
    "anarchy_event_processing_duration_seconds",
    MetricKind.HISTOGRAM,
    "Time from dispatch start to handler completion.",
    ("event_type",),
    _HANDLER_BUCKETS,
    "seconds",
)
EVENT_QUEUE_DEPTH: Final = MetricSpec(
    "anarchy_event_queue_depth",
    MetricKind.GAUGE,
    "Events waiting in the bounded dispatcher queue.",
)
HANDLER_FAILURES: Final = MetricSpec(
    "anarchy_event_handler_failures_total",
    MetricKind.COUNTER,
    "Exceptions raised by event handlers.",
    ("event_type",),
)
EVENTS_MISSED: Final = MetricSpec(
    "anarchy_events_missed_total",
    MetricKind.COUNTER,
    "Polling pages reported with missed=true (events were lost upstream).",
)

# ------------------------------------------------------------------------------------------- live
# rooms
LIVE_TRANSITIONS: Final = MetricSpec(
    "anarchy_live_state_transitions_total",
    MetricKind.COUNTER,
    "Live-room state-machine transitions.",
    ("from_state", "to_state"),
)
LIVE_ROOMS: Final = MetricSpec(
    "anarchy_live_rooms_active",
    MetricKind.GAUGE,
    "Live rooms the bot is currently connected to.",
)

ALL_METRICS: Final[tuple[MetricSpec, ...]] = (
    HTTP_REQUESTS,
    HTTP_REQUEST_DURATION,
    HTTP_IN_FLIGHT,
    API_ERRORS,
    HTTP_RETRIES,
    POOL_CONNECTIONS,
    RATE_LIMIT_WAIT,
    RATE_LIMIT_REJECTIONS,
    RATE_LIMIT_429,
    RATE_LIMIT_ACQUIRED,
    RATE_LIMIT_WAITED_TOTAL,
    RATE_LIMIT_WAITING,
    HTTP_FAILURES,
    EVENTS_PROCESSED,
    EVENT_DURATION,
    EVENT_QUEUE_DEPTH,
    HANDLER_FAILURES,
    EVENTS_MISSED,
    LIVE_TRANSITIONS,
    LIVE_ROOMS,
)
"""Every metric the SDK can emit (the full, closed schema)."""

METRICS_BY_NAME: Final[Mapping[str, MetricSpec]] = {spec.name: spec for spec in ALL_METRICS}


# -------------------------------------------------------------------------------------------
# protocol
@runtime_checkable
class MetricsRecorder(Protocol):
    """Sink for SDK metrics. Implementations must be thread-safe and must never raise on valid
    input.

    ``labels`` is a tuple of label *values* in the order of ``spec.labels``, optionally followed by
    the recorder's :attr:`extra_label_names` values (``bot_kind`` / ``bot``) - see :meth:`bind`.
    """

    @property
    def enabled(self) -> bool:
        """``False`` for the null recorder: callers should skip building labels altogether."""
        ...

    @property
    def extra_label_names(self) -> tuple[str, ...]:
        """Optional trailing label names this recorder adds to every metric (``bot_kind``,
        ``bot``)."""
        ...

    def inc(self, metric: MetricSpec, labels: tuple[str, ...] = (), value: float = 1.0) -> None:
        """Add ``value`` (>= 0) to a counter."""
        ...

    def observe(self, metric: MetricSpec, value: float, labels: tuple[str, ...] = ()) -> None:
        """Record one observation in a histogram."""
        ...

    def set(self, metric: MetricSpec, value: float, labels: tuple[str, ...] = ()) -> None:
        """Set a gauge."""
        ...

    def bind(self, *, bot_id: str | None = None, bot_kind: str | None = None) -> MetricsRecorder:
        """Return a view that appends this bot's ``bot_kind`` / ``bot`` label values
        automatically."""
        ...


class NullMetrics:
    """Do-nothing recorder: the default. Telemetry is off unless the application opts in."""

    __slots__ = ()

    @property
    def enabled(self) -> bool:
        return False

    @property
    def extra_label_names(self) -> tuple[str, ...]:
        return ()

    def inc(self, metric: MetricSpec, labels: tuple[str, ...] = (), value: float = 1.0) -> None:
        return None

    def observe(self, metric: MetricSpec, value: float, labels: tuple[str, ...] = ()) -> None:
        return None

    def set(self, metric: MetricSpec, value: float, labels: tuple[str, ...] = ()) -> None:
        return None

    def bind(self, *, bot_id: str | None = None, bot_kind: str | None = None) -> NullMetrics:
        return self

    def __repr__(self) -> str:
        return "NullMetrics()"


# ----------------------------------------------------------------------------------------- base
# class
class RecorderBase:
    """Shared label plumbing for concrete recorders (in-memory, Prometheus, OpenTelemetry).

    Subclasses implement :meth:`_inc`, :meth:`_observe`, :meth:`_set`, which always receive a label
    tuple that already has the full length ``len(spec.labels) + len(extra_label_names)``.
    """

    def __init__(
        self,
        *,
        bot_kind_label: bool = False,
        bot_label: bool = False,
        labeler: BotLabeler | None = None,
        max_series: int = 10_000,
    ) -> None:
        if max_series < 1:
            raise ValueError("max_series must be >= 1")
        names: list[str] = []
        pad: list[str] = []
        if bot_kind_label:
            names.append("bot_kind")
            pad.append(NONE)
        if bot_label:
            names.append("bot")
            pad.append(NO_BOT)
        self._extra_names: tuple[str, ...] = tuple(names)
        self._pad: tuple[str, ...] = tuple(pad)
        self._bot_kind_enabled = bot_kind_label
        self._bot_enabled = bot_label
        self._labeler = labeler if labeler is not None else BotLabeler()
        self._max_series = max_series

    @property
    def enabled(self) -> bool:
        return True

    @property
    def extra_label_names(self) -> tuple[str, ...]:
        return self._extra_names

    @property
    def max_series(self) -> int:
        """Upper bound on distinct label combinations kept by this recorder."""
        return self._max_series

    # -- label handling ---------------------------------------------------------------------------
    def _full(self, spec: MetricSpec, labels: tuple[str, ...]) -> tuple[str, ...]:
        n = len(spec.labels)
        got = len(labels)
        if got == n + len(self._pad):
            return labels
        if got == n:
            return labels + self._pad
        msg = (
            f"{spec.name}: expected {n} label value(s) {spec.labels} "
            f"(+{len(self._pad)} bound label(s) {self._extra_names}), got {got}"
        )
        raise ValueError(msg)

    def bind(self, *, bot_id: str | None = None, bot_kind: str | None = None) -> MetricsRecorder:
        """Return a recorder view that appends the (bounded, hashed) ``bot_kind`` / ``bot``
        values."""
        if not self._pad:
            return self
        suffix: list[str] = []
        if self._bot_kind_enabled:
            suffix.append(bot_kind_label(bot_kind))
        if self._bot_enabled:
            suffix.append(self._labeler.label(bot_id))
        return _BoundRecorder(self, tuple(suffix))

    # -- public recording API (pads missing extras) -----------------------------------------------
    def inc(self, metric: MetricSpec, labels: tuple[str, ...] = (), value: float = 1.0) -> None:
        self._inc(metric, self._full(metric, labels), value)

    def observe(self, metric: MetricSpec, value: float, labels: tuple[str, ...] = ()) -> None:
        self._observe(metric, value, self._full(metric, labels))

    def set(self, metric: MetricSpec, value: float, labels: tuple[str, ...] = ()) -> None:
        self._set(metric, value, self._full(metric, labels))

    # -- to be implemented ------------------------------------------------------------------------
    def _inc(self, metric: MetricSpec, labels: tuple[str, ...], value: float) -> None:
        raise NotImplementedError

    def _observe(self, metric: MetricSpec, value: float, labels: tuple[str, ...]) -> None:
        raise NotImplementedError

    def _set(self, metric: MetricSpec, value: float, labels: tuple[str, ...]) -> None:
        raise NotImplementedError


class _BoundRecorder:
    """A recorder bound to one bot: appends the precomputed ``bot_kind``/``bot`` label values."""

    __slots__ = ("_inner", "_suffix")

    def __init__(self, inner: RecorderBase, suffix: tuple[str, ...]) -> None:
        self._inner = inner
        self._suffix = suffix

    @property
    def enabled(self) -> bool:
        return True

    @property
    def extra_label_names(self) -> tuple[str, ...]:
        return self._inner.extra_label_names

    def inc(self, metric: MetricSpec, labels: tuple[str, ...] = (), value: float = 1.0) -> None:
        self._inner.inc(metric, labels + self._suffix, value)

    def observe(self, metric: MetricSpec, value: float, labels: tuple[str, ...] = ()) -> None:
        self._inner.observe(metric, value, labels + self._suffix)

    def set(self, metric: MetricSpec, value: float, labels: tuple[str, ...] = ()) -> None:
        self._inner.set(metric, value, labels + self._suffix)

    def bind(self, *, bot_id: str | None = None, bot_kind: str | None = None) -> MetricsRecorder:
        return self._inner.bind(bot_id=bot_id, bot_kind=bot_kind)

    def __repr__(self) -> str:
        return f"_BoundRecorder(extra={self._suffix!r})"


# ------------------------------------------------------------------------------------- in-memory
# impl
@dataclass(frozen=True, slots=True)
class HistogramSnapshot:
    """Immutable view of one in-memory histogram series."""

    count: int
    sum: float
    min: float
    max: float
    buckets: tuple[tuple[float, int], ...]
    """Cumulative ``(upper_bound, count)`` pairs, ending with ``(inf, count)``."""


class _Hist:
    __slots__ = ("bucket_counts", "count", "max", "min", "sum")

    def __init__(self, n_buckets: int) -> None:
        self.bucket_counts = [0] * (n_buckets + 1)
        self.count = 0
        self.sum = 0.0
        self.min = float("inf")
        self.max = float("-inf")


class InMemoryMetrics(RecorderBase):
    """Thread-safe recorder that keeps everything in dictionaries - for tests and benchmarks.

    Memory is bounded: at most ``max_series`` distinct ``(metric, labels)`` series are stored;
    further new series are counted in :attr:`dropped_series` and otherwise ignored.
    """

    def __init__(
        self,
        *,
        bot_kind_label: bool = False,
        bot_label: bool = False,
        labeler: BotLabeler | None = None,
        max_series: int = 10_000,
    ) -> None:
        super().__init__(
            bot_kind_label=bot_kind_label,
            bot_label=bot_label,
            labeler=labeler,
            max_series=max_series,
        )
        self._lock = threading.Lock()
        self._counters: dict[tuple[MetricSpec, tuple[str, ...]], float] = {}
        self._gauges: dict[tuple[MetricSpec, tuple[str, ...]], float] = {}
        self._hists: dict[tuple[MetricSpec, tuple[str, ...]], _Hist] = {}
        self._dropped = 0

    # -- recording --------------------------------------------------------------------------------
    def _room_for(self, exists: bool) -> bool:
        if exists:
            return True
        if len(self._counters) + len(self._gauges) + len(self._hists) >= self._max_series:
            self._dropped += 1
            return False
        return True

    def _inc(self, metric: MetricSpec, labels: tuple[str, ...], value: float) -> None:
        if value < 0:
            raise ValueError("counters can only increase")
        key = (metric, labels)
        with self._lock:
            if self._room_for(key in self._counters):
                self._counters[key] = self._counters.get(key, 0.0) + value

    def _observe(self, metric: MetricSpec, value: float, labels: tuple[str, ...]) -> None:
        key = (metric, labels)
        bounds = metric.buckets or ()
        with self._lock:
            if not self._room_for(key in self._hists):
                return
            hist = self._hists.get(key)
            if hist is None:
                hist = self._hists[key] = _Hist(len(bounds))
            hist.count += 1
            hist.sum += value
            hist.min = min(hist.min, value)
            hist.max = max(hist.max, value)
            hist.bucket_counts[bisect.bisect_left(bounds, value)] += 1

    def _set(self, metric: MetricSpec, value: float, labels: tuple[str, ...]) -> None:
        key = (metric, labels)
        with self._lock:
            if self._room_for(key in self._gauges):
                self._gauges[key] = value

    # -- reading ----------------------------------------------------------------------------------
    def counter(self, metric: MetricSpec, labels: tuple[str, ...] = ()) -> float:
        """Current value of a counter series (``0.0`` if never incremented)."""
        with self._lock:
            return self._counters.get((metric, self._full(metric, labels)), 0.0)

    def gauge(self, metric: MetricSpec, labels: tuple[str, ...] = ()) -> float | None:
        """Current value of a gauge series (``None`` if never set)."""
        with self._lock:
            return self._gauges.get((metric, self._full(metric, labels)))

    def histogram(
        self, metric: MetricSpec, labels: tuple[str, ...] = ()
    ) -> HistogramSnapshot | None:
        """Snapshot of a histogram series (``None`` if nothing was observed)."""
        with self._lock:
            hist = self._hists.get((metric, self._full(metric, labels)))
            if hist is None:
                return None
            bounds = (*(metric.buckets or ()), float("inf"))
            running = 0
            cumulative: list[tuple[float, int]] = []
            for bound, n in zip(bounds, hist.bucket_counts, strict=True):
                running += n
                cumulative.append((bound, running))
            return HistogramSnapshot(hist.count, hist.sum, hist.min, hist.max, tuple(cumulative))

    def series(self, metric: MetricSpec) -> list[tuple[str, ...]]:
        """All label tuples currently stored for ``metric`` (any kind)."""
        with self._lock:
            return sorted(
                {
                    k[1]
                    for store in (self._counters, self._gauges, self._hists)
                    for k in store
                    if k[0] is metric
                }
            )

    @property
    def series_count(self) -> int:
        """Total number of distinct series stored (bounded by ``max_series``)."""
        with self._lock:
            return len(self._counters) + len(self._gauges) + len(self._hists)

    @property
    def dropped_series(self) -> int:
        """How many *new* series were refused because ``max_series`` was reached."""
        return self._dropped

    def reset(self) -> None:
        """Forget everything."""
        with self._lock:
            self._counters.clear()
            self._gauges.clear()
            self._hists.clear()
            self._dropped = 0

    def __repr__(self) -> str:
        return f"InMemoryMetrics(series={self.series_count}, dropped={self._dropped})"
