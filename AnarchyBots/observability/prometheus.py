"""Prometheus adapter (``pip install "AnarchyBots[observability]"``).

``prometheus_client`` is imported lazily when :class:`PrometheusMetrics` is constructed, so
importing the SDK (or this package) never requires it. Each recorder owns a private
:class:`~prometheus_client.CollectorRegistry` unless you pass one in - the SDK **never** touches the
global default registry, so two clients (or a test-suite creating many recorders) cannot collide on
metric names.
"""

from __future__ import annotations

import threading
from typing import TYPE_CHECKING, Any

from AnarchyBots.observability.metrics import ALL_METRICS, MetricKind, MetricSpec, RecorderBase
from AnarchyBots.utils.optional import require

if TYPE_CHECKING:
    from AnarchyBots.observability.labels import BotLabeler

__all__ = ["PrometheusMetrics"]


class PrometheusMetrics(RecorderBase):
    """:class:`~AnarchyBots.observability.metrics.MetricsRecorder` backed by ``prometheus_client``.

    Args:
        registry: Registry to register the SDK metrics in. Default: a fresh private registry.
            bot_kind_label / bot_label: Opt-in extra labels (``bot_kind`` and a hashed, bounded
            ``bot`` id).
        labeler: Custom :class:`BotLabeler` (cap / salt) for the ``bot`` label.
        max_series: Hard cap on distinct label combinations (further new series are dropped and
            counted in :attr:`dropped_series`) - a last line of defence against a cardinality
            explosion.

    Expose the metrics with :meth:`generate_latest` (e.g. from your own ``/metrics`` route) or hand
    :attr:`registry` to ``prometheus_client.start_http_server(port, registry=...)``.
    """

    def __init__(
        self,
        registry: Any | None = None,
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
        prom = require("prometheus_client", extra="observability", package="prometheus-client")
        self._prom = prom
        self._registry: Any = registry if registry is not None else prom.CollectorRegistry()
        self._lock = threading.Lock()
        self._children: dict[tuple[MetricSpec, tuple[str, ...]], Any] = {}
        self._dropped = 0
        self._instruments: dict[MetricSpec, Any] = {}
        for spec in ALL_METRICS:
            names = (*spec.labels, *self._extra_names)
            if spec.kind is MetricKind.COUNTER:
                inst = prom.Counter(spec.name, spec.description, names, registry=self._registry)
            elif spec.kind is MetricKind.GAUGE:
                inst = prom.Gauge(spec.name, spec.description, names, registry=self._registry)
            else:
                inst = prom.Histogram(
                    spec.name,
                    spec.description,
                    names,
                    buckets=spec.buckets or prom.Histogram.DEFAULT_BUCKETS,
                    registry=self._registry,
                )
            self._instruments[spec] = inst

    @property
    def registry(self) -> Any:
        """The :class:`prometheus_client.CollectorRegistry` holding this recorder's metrics."""
        return self._registry

    @property
    def dropped_series(self) -> int:
        """New label combinations refused because ``max_series`` was reached."""
        return self._dropped

    def generate_latest(self) -> bytes:
        """Prometheus text exposition of this recorder's registry."""
        data: bytes = self._prom.generate_latest(self._registry)
        return data

    @property
    def content_type(self) -> str:
        """``Content-Type`` header value for :meth:`generate_latest`."""
        return str(self._prom.CONTENT_TYPE_LATEST)

    # -- recording --------------------------------------------------------------------------------
    def _child(self, spec: MetricSpec, labels: tuple[str, ...]) -> Any | None:
        key = (spec, labels)
        child = self._children.get(key)
        if child is not None:
            return child
        with self._lock:
            child = self._children.get(key)
            if child is not None:
                return child
            if len(self._children) >= self._max_series:
                self._dropped += 1
                return None
            inst = self._instruments[spec]
            child = inst.labels(*labels) if labels else inst
            self._children[key] = child
            return child

    def _inc(self, metric: MetricSpec, labels: tuple[str, ...], value: float) -> None:
        if value < 0:
            raise ValueError("counters can only increase")
        child = self._child(metric, labels)
        if child is not None:
            child.inc(value)

    def _observe(self, metric: MetricSpec, value: float, labels: tuple[str, ...]) -> None:
        child = self._child(metric, labels)
        if child is not None:
            child.observe(value)

    def _set(self, metric: MetricSpec, value: float, labels: tuple[str, ...]) -> None:
        child = self._child(metric, labels)
        if child is not None:
            child.set(value)

    def __repr__(self) -> str:
        return f"PrometheusMetrics(series={len(self._children)}, dropped={self._dropped})"
