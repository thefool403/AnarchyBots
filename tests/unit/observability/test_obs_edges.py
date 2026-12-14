"""Edge cases: tracing primitives, ``InstanceLogger.emit``, fault containment, old OTel APIs."""

from __future__ import annotations

import logging
import math
from typing import Any

import pytest

from AnarchyBots.observability import metrics as mdef
from AnarchyBots.observability.hooks import ObservabilityHooks
from AnarchyBots.observability.logging import InstanceLogger, _json_safe, get_logger
from AnarchyBots.observability.metrics import InMemoryMetrics
from AnarchyBots.observability.otel import OpenTelemetryMetrics
from AnarchyBots.observability.redaction import redact_log_record
from AnarchyBots.observability.tracing import (
    NULL_SPAN,
    NullSpan,
    NullTracer,
    RecordedSpan,
    RecordingTracer,
    Span,
    Tracer,
)

from .conftest import Builders, fields_of


class TestTracingPrimitives:
    def test_null_span_and_tracer_are_inert_singletons(self) -> None:
        assert NullSpan().set_attribute("a", 1) is None
        assert NullSpan().record_error("E") is None
        assert NullSpan().end() is None
        tracer = NullTracer()
        assert tracer.enabled is False
        assert tracer.start_span("x", {"a": 1}) is NULL_SPAN
        assert repr(tracer) == "NullTracer()"
        assert isinstance(tracer, Tracer)
        assert isinstance(NULL_SPAN, Span)

    def test_recorded_span_methods(self) -> None:
        span = RecordedSpan("n")
        span.set_attribute("k", "v")
        span.record_error("Boom")
        span.end()
        span.end()
        assert (span.attributes, span.error_type, span.ended, span.end_count) == (
            {"k": "v"},
            "Boom",
            True,
            2,
        )

    def test_recording_tracer_is_bounded(self) -> None:
        tracer = RecordingTracer(max_spans=3)
        for i in range(10):
            tracer.start_span(f"s{i}")
        assert [s.name for s in tracer.spans] == ["s7", "s8", "s9"]
        assert tracer.enabled
        assert "spans=3" in repr(tracer)
        with pytest.raises(ValueError):
            RecordingTracer(max_spans=0)


class TestInstanceLoggerEmit:
    def test_emit_is_public_checks_the_level_and_does_not_mutate_input(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        il = InstanceLogger(get_logger("emit"), level="INFO", bot_id="bot-1")
        fields = {"content": "private", "n": 1}
        with caplog.at_level(logging.DEBUG, logger="AnarchyBots"):
            il.emit(logging.DEBUG, "below", fields)  # under the floor: dropped
            il.emit(logging.INFO, "kept", fields)
        (record,) = caplog.records
        assert fields == {"content": "private", "n": 1}
        assert fields_of(record) == {
            "bot_id": "bot-1",
            "content": "<content redacted len=7>",
            "n": 1,
        }
        assert record.funcName == "test_emit_is_public_checks_the_level_and_does_not_mutate_input"

    def test_exception_records_exc_info(self, caplog: pytest.LogCaptureFixture) -> None:
        il = InstanceLogger(get_logger("emit"), level="DEBUG")
        with caplog.at_level(logging.DEBUG, logger="AnarchyBots"):
            try:
                raise RuntimeError("x")
            except RuntimeError:
                il.exception("failed")
        assert caplog.records[0].exc_info is not None
        assert caplog.records[0].levelno == logging.ERROR


class TestJsonSafeFallbacks:
    def test_depth_nan_and_unknown(self) -> None:
        deep: Any = "x"
        for _ in range(40):
            deep = [deep]
        assert "…" in repr(_json_safe(deep))
        assert _json_safe(math.nan) == "nan"
        assert _json_safe({1: {2, 3}})["1"] == [2, 3] or _json_safe({1: {2, 3}})["1"] == [3, 2]

        class Thing:
            def __repr__(self) -> str:
                return "Thing(token=anb_abcdefghijklmnop)"

        assert "anb_abcdefghijklmnop" not in _json_safe(Thing())


class TestRedactionArgs:
    def test_a_single_dict_argument_is_redacted_structurally(self) -> None:
        # logging unwraps ``(dict,)`` into a mapping-style ``args``: key-aware masking must still apply
        rec = logging.LogRecord(
            "n",
            20,
            "p",
            1,
            "payload=%s",
            ({"content": "hello", "token": "abcdefgh", "ok": [1]},),
            None,
        )
        redact_log_record(rec)
        message = rec.getMessage()
        assert "hello" not in message
        assert "abcdefgh" not in message
        assert "<content redacted len=5>" in message
        assert "'ok': [1]" in message

    def test_named_format_arguments_cannot_smuggle_content_or_secrets(self) -> None:
        rec = logging.LogRecord(
            "n",
            20,
            "p",
            1,
            "said %(content)s with %(webhook_secret)s (%(n)d)",
            ({"content": "hello", "webhook_secret": "abcdefgh", "n": 3},),
            None,
        )
        redact_log_record(rec)
        assert rec.getMessage() == "said <content redacted len=5> with *** (3)"

    def test_named_arguments_with_log_content_enabled(self) -> None:
        rec = logging.LogRecord("n", 20, "p", 1, "said %(content)s", ({"content": "hello"},), None)
        redact_log_record(rec, log_content=True)
        assert rec.getMessage() == "said hello"


class TestHookFaultContainment:
    class Exploding(InMemoryMetrics):
        def _set(self, *a: Any, **k: Any) -> None:
            raise RuntimeError("gauge is broken")

        def _observe(self, *a: Any, **k: Any) -> None:
            raise RuntimeError("histogram is broken")

        def _inc(self, *a: Any, **k: Any) -> None:
            raise RuntimeError("counter is broken")

    def test_extra_signals_never_raise(self) -> None:
        hooks = ObservabilityHooks(metrics=self.Exploding())
        hooks.on_rate_limit_wait("bot-send", 1.0)
        hooks.on_rate_limit_rejected("bot-send", "queue_full")
        hooks.observe_pool({"active": 1})
        assert hooks.faults == 3

    def test_error_without_prior_response_sets_status_and_cause_on_the_span(
        self, build: Builders
    ) -> None:
        tracer = RecordingTracer()
        hooks = ObservabilityHooks(tracer=tracer)
        req = build.request()
        hooks.on_request(req)
        hooks.on_error(build.error(req, http_status=403, cause="not_in_chat", will_retry=False))
        (span,) = tracer.spans
        assert span.attributes["http.response.status_code"] == 403
        assert span.attributes["anarchy.error_cause"] == "not_in_chat"
        assert span.attributes["anarchy.will_retry"] is False
        assert span.end_count == 1

    def test_response_span_records_rule_and_error_status_class(self, build: Builders) -> None:
        tracer = RecordingTracer()
        hooks = ObservabilityHooks(tracer=tracer)
        req = build.request()
        hooks.on_request(req)
        hooks.on_response(build.response(req, http_status=502))  # error status without a cause
        assert tracer.spans[0].error_type == "5xx"
        assert hooks.in_flight == 0

    def test_metrics_property_is_bound_to_the_bot(self) -> None:
        metrics = InMemoryMetrics(bot_label=True)
        hooks = ObservabilityHooks(metrics=metrics, bot_id="abc")
        hooks.metrics.inc(mdef.EVENTS_MISSED)
        (labels,) = metrics.series(mdef.EVENTS_MISSED)
        assert labels != ("none",)
        assert len(labels[0]) == 8


class TestOldOpenTelemetryApis:
    def test_histogram_without_the_advisory_parameter(self) -> None:
        class Instrument:
            def add(self, *a: Any, **k: Any) -> None: ...
            def record(self, *a: Any, **k: Any) -> None: ...
            def set(self, *a: Any, **k: Any) -> None: ...

        class OldMeter:
            def create_counter(self, name: str, **kw: Any) -> Instrument:
                return Instrument()

            def create_up_down_counter(self, name: str, **kw: Any) -> Instrument:
                return Instrument()

            def create_histogram(self, name: str, **kw: Any) -> Instrument:
                if "explicit_bucket_boundaries_advisory" in kw:
                    raise TypeError("unexpected keyword")
                return Instrument()

        class Provider:
            def get_meter(self, *a: Any, **k: Any) -> OldMeter:
                return OldMeter()

        metrics = OpenTelemetryMetrics(Provider())
        metrics.observe(mdef.EVENT_DURATION, 0.1, ("message",))
        metrics.set(mdef.EVENT_QUEUE_DEPTH, 3)
        metrics.set(mdef.EVENT_QUEUE_DEPTH, 5)  # emulated gauge: delta of +2

    def test_native_gauge_dropped_when_the_series_cap_is_hit(self) -> None:
        metrics = OpenTelemetryMetrics(max_series=1)
        metrics.set(mdef.EVENT_QUEUE_DEPTH, 1)
        metrics.set(mdef.LIVE_ROOMS, 1)  # second distinct series: refused, counted, no error
        assert metrics.dropped_series == 1
