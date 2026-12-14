"""OpenTelemetry adapters (``pip install "AnarchyBots[observability]"``).

Only the *API* package (``opentelemetry-api``) is required; with no SDK/exporter configured by the
application every call is a no-op inside OpenTelemetry itself. Nothing is created unless you
construct these classes, so telemetry stays off by default. The modules are imported lazily at
construction time.

* :class:`OpenTelemetryMetrics` - a :class:`~AnarchyBots.observability.metrics.MetricsRecorder`
  using an OTel meter;
* :class:`OpenTelemetryTracer` - a :class:`~AnarchyBots.observability.tracing.Tracer` creating
  ``CLIENT`` spans.

Both use the same bounded label / attribute vocabulary as the Prometheus adapter and honour
``max_series``.
"""

from __future__ import annotations

import threading
from typing import TYPE_CHECKING, Any

from AnarchyBots._version import __version__
from AnarchyBots.observability.metrics import ALL_METRICS, MetricKind, MetricSpec, RecorderBase
from AnarchyBots.utils.optional import require

if TYPE_CHECKING:
    from collections.abc import Mapping

    from AnarchyBots.observability.labels import BotLabeler
    from AnarchyBots.observability.tracing import AttributeValue

__all__ = ["OpenTelemetryMetrics", "OpenTelemetryTracer"]

_INSTRUMENTATION_NAME = "AnarchyBots"
_UNITS = {"seconds": "s"}


class OpenTelemetryMetrics(RecorderBase):
    """Recorder backed by an OpenTelemetry :class:`Meter`.

    Args:
        meter_provider: A ``MeterProvider``; default is the globally configured one (a no-op
            provider unless the application installed the OTel SDK). bot_kind_label / bot_label /
            labeler / max_series: see :class:`PrometheusMetrics`.

    Counter names drop the Prometheus-style ``_total`` suffix (OTel exporters add it back where
    needed).
    """

    def __init__(
        self,
        meter_provider: Any | None = None,
        *,
        bot_kind_label: bool = False,
        bot_label: bool = False,
        labeler: BotLabeler | None = None,
        max_series: int = 10_000,
        instrumentation_name: str = _INSTRUMENTATION_NAME,
    ) -> None:
        super().__init__(
            bot_kind_label=bot_kind_label,
            bot_label=bot_label,
            labeler=labeler,
            max_series=max_series,
        )
        api = require("opentelemetry.metrics", extra="observability", package="opentelemetry-api")
        meter = (
            meter_provider.get_meter(instrumentation_name, __version__)
            if meter_provider is not None
            else api.get_meter(instrumentation_name, __version__)
        )
        self._lock = threading.Lock()
        self._attrs: dict[tuple[MetricSpec, tuple[str, ...]], dict[str, str]] = {}
        self._gauge_last: dict[tuple[MetricSpec, tuple[str, ...]], float] = {}
        self._dropped = 0
        self._instruments: dict[MetricSpec, Any] = {}
        self._native_gauge = hasattr(meter, "create_gauge")
        for spec in ALL_METRICS:
            unit = _UNITS.get(spec.unit, spec.unit or "1")
            if spec.kind is MetricKind.COUNTER:
                name = spec.name.removesuffix("_total")
                self._instruments[spec] = meter.create_counter(
                    name, unit=unit, description=spec.description
                )
            elif spec.kind is MetricKind.GAUGE:
                if self._native_gauge:
                    self._instruments[spec] = meter.create_gauge(
                        spec.name, unit=unit, description=spec.description
                    )
                else:  # older API: emulate a gauge with an up/down counter + last-value deltas
                    self._instruments[spec] = meter.create_up_down_counter(
                        spec.name, unit=unit, description=spec.description
                    )
            else:
                try:
                    self._instruments[spec] = meter.create_histogram(
                        spec.name,
                        unit=unit,
                        description=spec.description,
                        explicit_bucket_boundaries_advisory=list(spec.buckets or ()),
                    )
                except TypeError:  # API without the advisory parameter
                    self._instruments[spec] = meter.create_histogram(
                        spec.name, unit=unit, description=spec.description
                    )

    @property
    def dropped_series(self) -> int:
        """New label combinations refused because ``max_series`` was reached."""
        return self._dropped

    def _attributes(self, spec: MetricSpec, labels: tuple[str, ...]) -> dict[str, str] | None:
        key = (spec, labels)
        attrs = self._attrs.get(key)
        if attrs is not None:
            return attrs
        with self._lock:
            attrs = self._attrs.get(key)
            if attrs is not None:
                return attrs
            if len(self._attrs) >= self._max_series:
                self._dropped += 1
                return None
            names = (*spec.labels, *self._extra_names)
            attrs = dict(zip(names, labels, strict=True))
            self._attrs[key] = attrs
            return attrs

    def _inc(self, metric: MetricSpec, labels: tuple[str, ...], value: float) -> None:
        if value < 0:
            raise ValueError("counters can only increase")
        attrs = self._attributes(metric, labels)
        if attrs is not None:
            self._instruments[metric].add(value, attrs)

    def _observe(self, metric: MetricSpec, value: float, labels: tuple[str, ...]) -> None:
        attrs = self._attributes(metric, labels)
        if attrs is not None:
            self._instruments[metric].record(value, attrs)

    def _set(self, metric: MetricSpec, value: float, labels: tuple[str, ...]) -> None:
        attrs = self._attributes(metric, labels)
        if attrs is None:
            return
        if self._native_gauge:
            self._instruments[metric].set(value, attrs)
            return
        key = (metric, labels)
        with self._lock:
            delta = value - self._gauge_last.get(key, 0.0)
            self._gauge_last[key] = value
        self._instruments[metric].add(delta, attrs)

    def __repr__(self) -> str:
        return f"OpenTelemetryMetrics(series={len(self._attrs)}, dropped={self._dropped})"


class _OTelSpan:
    """Adapter from an OpenTelemetry span to :class:`~AnarchyBots.observability.tracing.Span`."""

    __slots__ = ("_error_status", "_span", "_status")

    def __init__(self, span: Any, status_cls: Any, error_code: Any) -> None:
        self._span = span
        self._status = status_cls
        self._error_status = error_code

    def set_attribute(self, key: str, value: AttributeValue) -> None:
        self._span.set_attribute(key, value)

    def record_error(self, error_type: str) -> None:
        self._span.set_attribute("error.type", error_type)
        self._span.set_status(self._status(self._error_status, error_type))

    def end(self) -> None:
        self._span.end()


class OpenTelemetryTracer:
    """Tracer creating one ``CLIENT`` span per HTTP attempt (name = route template, no ids, no
    URLs).

    The span is *not* made the current span: the SDK links it to whatever span is current when the
    attempt starts (so an application span wrapping ``await bot.send_message(...)`` becomes the
    parent) but never leaks context between tasks.
    """

    def __init__(
        self,
        tracer_provider: Any | None = None,
        *,
        instrumentation_name: str = _INSTRUMENTATION_NAME,
    ) -> None:
        api = require("opentelemetry.trace", extra="observability", package="opentelemetry-api")
        self._tracer = (
            tracer_provider.get_tracer(instrumentation_name, __version__)
            if tracer_provider is not None
            else api.get_tracer(instrumentation_name, __version__)
        )
        self._kind = api.SpanKind.CLIENT
        self._status_cls = api.Status
        self._error_code = api.StatusCode.ERROR

    @property
    def enabled(self) -> bool:
        return True

    def start_span(
        self, name: str, attributes: Mapping[str, AttributeValue] | None = None
    ) -> _OTelSpan:
        span = self._tracer.start_span(name, kind=self._kind, attributes=dict(attributes or {}))
        return _OTelSpan(span, self._status_cls, self._error_code)

    def __repr__(self) -> str:
        return "OpenTelemetryTracer()"
