"""Logging, metrics and tracing for the SDK - all **opt-in**, never global.

* Logging: stdlib only, never configures global logging (:mod:`AnarchyBots.observability.logging`).
* Metrics: :class:`MetricsRecorder` protocol; :class:`NullMetrics` is the default (telemetry off);
  :class:`InMemoryMetrics` for tests; :class:`PrometheusMetrics` / :class:`OpenTelemetryMetrics`
  need the ``observability`` extra and are imported lazily at construction time.
* Tracing: :class:`Tracer` protocol, :class:`NullTracer` default, :class:`OpenTelemetryTracer`
  optional.
* :class:`ObservabilityHooks` plugs all of it into the transport hook interface.

Label values are always drawn from small fixed vocabularies
(:mod:`AnarchyBots.observability.labels`): route templates, status classes, known error causes, rule
names, event types - never user, message or thread ids.
"""

from __future__ import annotations

from AnarchyBots.observability.hooks import ObservabilityHooks
from AnarchyBots.observability.labels import BotLabeler
from AnarchyBots.observability.logging import (
    LOGGER_ROOT,
    InstanceLogger,
    JsonFormatter,
    LoggerLike,
    RedactingFilter,
    StructuredMessage,
    configure_library_logging,
    ensure_null_handler,
    get_logger,
    log_kv,
    logger_from_config,
    parse_level,
)
from AnarchyBots.observability.metrics import (
    ALL_METRICS,
    METRICS_BY_NAME,
    HistogramSnapshot,
    InMemoryMetrics,
    MetricKind,
    MetricSpec,
    MetricsRecorder,
    NullMetrics,
    RecorderBase,
)
from AnarchyBots.observability.otel import OpenTelemetryMetrics, OpenTelemetryTracer
from AnarchyBots.observability.prometheus import PrometheusMetrics
from AnarchyBots.observability.recorders import (
    RateLimitStatsExporter,
    record_event_processed,
    record_handler_failure,
    record_live_transition,
    record_missed_events,
    record_pool_stats,
    record_queue_depth,
    record_rate_limit_rejection,
    record_rate_limit_wait,
)
from AnarchyBots.observability.redaction import (
    is_content_key,
    is_sensitive_key,
    mask_content,
    redact_log_record,
    redact_value,
)
from AnarchyBots.observability.tracing import (
    NULL_SPAN,
    NullSpan,
    NullTracer,
    RecordedSpan,
    RecordingTracer,
    Span,
    Tracer,
)

__all__ = [
    "ALL_METRICS",
    "LOGGER_ROOT",
    "METRICS_BY_NAME",
    "NULL_SPAN",
    "BotLabeler",
    "HistogramSnapshot",
    "InMemoryMetrics",
    "InstanceLogger",
    "JsonFormatter",
    "LoggerLike",
    "MetricKind",
    "MetricSpec",
    "MetricsRecorder",
    "NullMetrics",
    "NullSpan",
    "NullTracer",
    "ObservabilityHooks",
    "OpenTelemetryMetrics",
    "OpenTelemetryTracer",
    "PrometheusMetrics",
    "RateLimitStatsExporter",
    "RecordedSpan",
    "RecorderBase",
    "RecordingTracer",
    "RedactingFilter",
    "Span",
    "StructuredMessage",
    "Tracer",
    "configure_library_logging",
    "ensure_null_handler",
    "get_logger",
    "is_content_key",
    "is_sensitive_key",
    "log_kv",
    "logger_from_config",
    "mask_content",
    "parse_level",
    "record_event_processed",
    "record_handler_failure",
    "record_live_transition",
    "record_missed_events",
    "record_pool_stats",
    "record_queue_depth",
    "record_rate_limit_rejection",
    "record_rate_limit_wait",
    "redact_log_record",
    "redact_value",
]
