"""Prometheus + OpenTelemetry adapters (lazy, per-recorder registries, bounded)."""

from __future__ import annotations

import subprocess
import sys
from typing import Any

import pytest

from AnarchyBots.exceptions import MissingDependencyError
from AnarchyBots.observability import metrics as mdef
from AnarchyBots.observability.otel import OpenTelemetryMetrics, OpenTelemetryTracer
from AnarchyBots.observability.prometheus import PrometheusMetrics

prom = pytest.importorskip("prometheus_client")
otel_sdk_metrics = pytest.importorskip("opentelemetry.sdk.metrics")
otel_sdk_trace = pytest.importorskip("opentelemetry.sdk.trace")

BOT = "6f1c2b9e-3d4a-4e5f-8a7b-1c2d3e4f5a6b"


class TestLazyImports:
    def test_importing_the_sdk_never_imports_optional_telemetry_libs(self) -> None:
        code = (
            "import sys, AnarchyBots.observability as o;"
            "bad=[m for m in ('prometheus_client','opentelemetry') if m in sys.modules];"
            "print(','.join(bad)); sys.exit(1 if bad else 0)"
        )
        proc = subprocess.run(  # noqa: S603 - fixed argv, no shell, our own interpreter
            [sys.executable, "-I", "-c", code], capture_output=True, text=True, check=False
        )
        assert proc.returncode == 0, proc.stdout + proc.stderr

    def test_prometheus_missing_gives_an_actionable_error(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setitem(sys.modules, "prometheus_client", None)
        with pytest.raises(MissingDependencyError) as info:
            PrometheusMetrics()
        assert "observability" in str(info.value)
        assert "pip install" in str(info.value)

    @pytest.mark.parametrize("module", ["opentelemetry.metrics", "opentelemetry.trace"])
    def test_otel_missing_gives_an_actionable_error(
        self, monkeypatch: pytest.MonkeyPatch, module: str
    ) -> None:
        monkeypatch.setitem(sys.modules, module, None)
        factory = OpenTelemetryMetrics if module.endswith("metrics") else OpenTelemetryTracer
        with pytest.raises(MissingDependencyError, match="observability"):
            factory()


class TestPrometheus:
    def test_uses_a_private_registry_and_leaves_the_global_one_alone(self) -> None:
        before = set(prom.REGISTRY._names_to_collectors)
        a, b = PrometheusMetrics(), PrometheusMetrics()  # two recorders must not collide
        a.inc(mdef.EVENTS_MISSED)
        assert a.registry is not b.registry
        assert set(prom.REGISTRY._names_to_collectors) == before
        assert b"anarchy_events_missed_total 0.0" in b.generate_latest()
        assert b"anarchy_events_missed_total 1.0" in a.generate_latest()

    def test_all_kinds_and_labels_are_exposed(self) -> None:
        m = PrometheusMetrics()
        m.inc(mdef.HTTP_REQUESTS, ("GET /me", "GET", "2xx"), 2)
        m.observe(mdef.HTTP_REQUEST_DURATION, 0.03, ("GET /me", "GET"))
        m.set(mdef.EVENT_QUEUE_DEPTH, 7)
        text = m.generate_latest().decode()
        assert (
            'anarchy_http_requests_total{endpoint="GET /me",method="GET",status_class="2xx"} 2.0'
            in text
        )
        bucket = (
            "anarchy_http_request_duration_seconds_bucket"
            '{endpoint="GET /me",le="0.05",method="GET"}'
        )
        assert f"{bucket} 1.0" in text
        assert "anarchy_event_queue_depth 7.0" in text
        assert m.content_type.startswith("text/plain")

    def test_every_spec_is_registered(self) -> None:
        text = PrometheusMetrics().generate_latest().decode()
        for spec in mdef.ALL_METRICS:
            assert f"# HELP {spec.name.removesuffix('_total')}" in text, spec.name

    def test_caller_supplied_registry(self) -> None:
        registry = prom.CollectorRegistry()
        m = PrometheusMetrics(registry)
        assert m.registry is registry
        m.set(mdef.LIVE_ROOMS, 2)
        assert registry.get_sample_value("anarchy_live_rooms_active") == 2.0

    def test_bound_bot_labels(self) -> None:
        m = PrometheusMetrics(bot_kind_label=True, bot_label=True)
        m.bind(bot_id=BOT, bot_kind="community").inc(mdef.EVENTS_MISSED)
        text = m.generate_latest().decode()
        assert 'bot_kind="community"' in text
        assert BOT not in text
        assert 'bot="' in text

    def test_series_cap(self) -> None:
        m = PrometheusMetrics(max_series=2)
        for i in range(10):
            m.inc(mdef.HTTP_RETRIES, ("GET /me", f"r{i}"))
        assert m.dropped_series == 8
        assert "series=2" in repr(m)

    def test_counters_cannot_decrease(self) -> None:
        with pytest.raises(ValueError, match="only increase"):
            PrometheusMetrics().inc(mdef.EVENTS_MISSED, (), -1)


class TestOpenTelemetryMetrics:
    def _provider(self) -> tuple[Any, Any]:
        from opentelemetry.sdk.metrics import MeterProvider
        from opentelemetry.sdk.metrics.export import InMemoryMetricReader

        reader = InMemoryMetricReader()
        return MeterProvider(metric_readers=[reader]), reader

    def _points(self, reader: Any) -> dict[str, list[Any]]:
        out: dict[str, list[Any]] = {}
        data = reader.get_metrics_data()
        for rm in data.resource_metrics:
            for sm in rm.scope_metrics:
                for metric in sm.metrics:
                    out[metric.name] = list(metric.data.data_points)
        return out

    def test_counter_histogram_gauge(self) -> None:
        provider, reader = self._provider()
        m = OpenTelemetryMetrics(provider)
        m.inc(mdef.HTTP_REQUESTS, ("GET /me", "GET", "2xx"), 3)
        m.observe(mdef.HTTP_REQUEST_DURATION, 0.2, ("GET /me", "GET"))
        m.set(mdef.EVENT_QUEUE_DEPTH, 5)
        m.set(mdef.EVENT_QUEUE_DEPTH, 9)
        points = self._points(reader)
        (counter,) = points["anarchy_http_requests"]  # "_total" is dropped for OTel counters
        assert counter.value == 3
        assert dict(counter.attributes) == {
            "endpoint": "GET /me",
            "method": "GET",
            "status_class": "2xx",
        }
        (hist,) = points["anarchy_http_request_duration_seconds"]
        assert hist.count == 1
        assert hist.sum == pytest.approx(0.2)
        assert points["anarchy_event_queue_depth"][0].value == 9

    def test_extra_labels_become_attributes_and_cache_is_bounded(self) -> None:
        provider, reader = self._provider()
        m = OpenTelemetryMetrics(provider, bot_label=True, bot_kind_label=True, max_series=3)
        bound = m.bind(bot_id=BOT, bot_kind="developer")
        for i in range(10):
            bound.inc(mdef.HTTP_RETRIES, ("GET /me", f"r{i}"))
        assert m.dropped_series == 7
        (point, *_) = self._points(reader)["anarchy_http_retries"]
        assert dict(point.attributes)["bot_kind"] == "developer"
        assert BOT not in str(dict(point.attributes))
        assert "series=3" in repr(m)

    def test_without_a_provider_the_global_noop_api_is_used(self) -> None:
        m = (
            OpenTelemetryMetrics()
        )  # no SDK installed globally in the tests => no-op, must not raise
        m.inc(mdef.EVENTS_MISSED)
        m.observe(mdef.EVENT_DURATION, 0.1, ("message",))
        m.set(mdef.LIVE_ROOMS, 1)

    def test_counters_cannot_decrease(self) -> None:
        with pytest.raises(ValueError, match="only increase"):
            OpenTelemetryMetrics(self._provider()[0]).inc(mdef.EVENTS_MISSED, (), -1)

    def test_gauge_emulation_on_older_apis(self) -> None:
        provider, reader = self._provider()
        real_meter = provider.get_meter("x")

        class OldMeter:
            """Meter without ``create_gauge`` (OTel API < 1.23)."""

            def __getattr__(self, name: str) -> Any:
                if name == "create_gauge":
                    raise AttributeError(name)
                return getattr(real_meter, name)

            def __dir__(self) -> list[str]:
                return [n for n in dir(real_meter) if n != "create_gauge"]

        class OldProvider:
            def get_meter(self, *_: Any, **__: Any) -> OldMeter:
                return OldMeter()

        m = OpenTelemetryMetrics(OldProvider())
        assert m._native_gauge is False
        m.set(mdef.EVENT_QUEUE_DEPTH, 5)
        m.set(mdef.EVENT_QUEUE_DEPTH, 2)
        assert self._points(reader)["anarchy_event_queue_depth"][0].value == 2


class TestOpenTelemetryTracer:
    def _tracer(self) -> tuple[OpenTelemetryTracer, Any]:
        from opentelemetry.sdk.trace import TracerProvider
        from opentelemetry.sdk.trace.export import SimpleSpanProcessor
        from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

        exporter = InMemorySpanExporter()
        provider = TracerProvider()
        provider.add_span_processor(SimpleSpanProcessor(exporter))
        return OpenTelemetryTracer(provider), exporter

    def test_success_span(self) -> None:
        tracer, exporter = self._tracer()
        assert tracer.enabled
        assert repr(tracer) == "OpenTelemetryTracer()"
        span = tracer.start_span("GET /me", {"anarchy.attempt": 1})
        span.set_attribute("http.response.status_code", 200)
        span.end()
        (done,) = exporter.get_finished_spans()
        assert done.name == "GET /me"
        assert done.kind.name == "CLIENT"
        assert dict(done.attributes) == {"anarchy.attempt": 1, "http.response.status_code": 200}
        assert done.status.status_code.name == "UNSET"

    def test_error_span(self) -> None:
        tracer, exporter = self._tracer()
        span = tracer.start_span("POST /media")
        span.record_error("NetworkError")
        span.end()
        (done,) = exporter.get_finished_spans()
        assert done.status.status_code.name == "ERROR"
        assert done.attributes["error.type"] == "NetworkError"

    def test_default_provider_is_a_noop(self) -> None:
        span = OpenTelemetryTracer().start_span("x", None)
        span.set_attribute("a", True)
        span.record_error("E")
        span.end()
