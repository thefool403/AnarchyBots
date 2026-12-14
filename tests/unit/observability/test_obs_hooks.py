"""ObservabilityHooks: metrics, spans and logs from the transport's redacted hook views."""

from __future__ import annotations

import logging
from typing import Any

import pytest

from AnarchyBots.exceptions import InvalidTokenError, NotInChatError, ProtocolError, RateLimitError
from AnarchyBots.observability import metrics as mdef
from AnarchyBots.observability.hooks import ObservabilityHooks
from AnarchyBots.observability.labels import OTHER
from AnarchyBots.observability.logging import InstanceLogger, get_logger
from AnarchyBots.observability.metrics import InMemoryMetrics, NullMetrics
from AnarchyBots.observability.tracing import NULL_SPAN, RecordingTracer
from AnarchyBots.transport.hooks import TransportHooks
from AnarchyBots.transport.stats import PoolStats

from .conftest import SEND, TOKEN, Builders, fields_of

BOT = "6f1c2b9e-3d4a-4e5f-8a7b-1c2d3e4f5a6b"
SEND_LABELS = (SEND, "POST")


def make(**kwargs: Any) -> tuple[ObservabilityHooks, InMemoryMetrics, RecordingTracer]:
    metrics = InMemoryMetrics()
    tracer = RecordingTracer()
    return ObservabilityHooks(metrics=metrics, tracer=tracer, **kwargs), metrics, tracer


class TestSuccessfulAttempt:
    def test_metrics_span_and_in_flight(self, build: Builders) -> None:
        hooks, m, tracer = make()
        req = build.request()
        hooks.on_request(req)
        assert hooks.in_flight == 1
        assert m.gauge(mdef.HTTP_IN_FLIGHT) == 1
        hooks.on_response(build.response(req, http_status=200, duration=0.042))
        assert hooks.in_flight == 0
        assert m.gauge(mdef.HTTP_IN_FLIGHT) == 0
        assert m.counter(mdef.HTTP_REQUESTS, (*SEND_LABELS, "2xx")) == 1
        hist = m.histogram(mdef.HTTP_REQUEST_DURATION, SEND_LABELS)
        assert hist is not None
        assert hist.count == 1
        assert hist.sum == pytest.approx(0.042)
        (span,) = tracer.spans
        assert span.name == SEND
        assert span.ended
        assert span.end_count == 1
        assert span.error_type is None
        assert span.attributes["http.response.status_code"] == 200
        assert span.attributes["anarchy.attempt"] == 1
        assert span.attributes["anarchy.safety"] == "keyed"

    def test_replayed_flag_is_recorded_on_the_span(self, build: Builders) -> None:
        hooks, _, tracer = make()
        req = build.request()
        hooks.on_request(req)
        hooks.on_response(build.response(req, replayed=True))
        assert tracer.spans[0].attributes["anarchy.replayed"] is True


class TestApiErrorAttempt:
    def test_response_then_error_counts_the_attempt_once(self, build: Builders) -> None:
        hooks, m, tracer = make()
        req = build.request()
        hooks.on_request(req)
        hooks.on_response(build.response(req, http_status=403, cause="not_in_chat"))
        hooks.on_error(
            build.error(
                req,
                error=NotInChatError("no"),
                http_status=403,
                cause="not_in_chat",
                reason="non_retryable",
            )
        )
        assert m.counter(mdef.HTTP_REQUESTS, (*SEND_LABELS, "4xx")) == 1  # not double counted
        assert m.counter(mdef.HTTP_REQUESTS, (*SEND_LABELS, "none")) == 0
        assert m.counter(mdef.API_ERRORS, (SEND, "not_in_chat")) == 1
        assert m.series(mdef.HTTP_FAILURES) == []
        (span,) = tracer.spans
        assert span.end_count == 1
        assert span.error_type == "not_in_chat"
        assert span.attributes["anarchy.error_cause"] == "not_in_chat"

    def test_unknown_future_cause_is_bucketed(self, build: Builders) -> None:
        hooks, m, _ = make()
        req = build.request()
        for i in range(50):
            hooks.on_error(build.error(req, http_status=400, cause=f"brand_new_cause_{i}"))
        assert m.series(mdef.API_ERRORS) == [(SEND, OTHER)]
        assert m.counter(mdef.API_ERRORS, (SEND, OTHER)) == 50

    def test_429_counts_the_reported_rule(self, build: Builders) -> None:
        hooks, m, _ = make()
        req = build.request()
        hooks.on_request(req)
        hooks.on_response(
            build.response(
                req,
                http_status=429,
                rule="bot-send",
                retry_after=2.0,
                cause="rate_limited",
                will_retry=True,
            )
        )
        hooks.on_error(
            build.error(
                req,
                error=RateLimitError("slow"),
                http_status=429,
                cause="rate_limited",
                will_retry=True,
                reason="rate_limited",
            )
        )
        hooks.on_retry(build.retry(req))
        assert m.counter(mdef.RATE_LIMIT_429, ("bot-send",)) == 1
        assert m.counter(mdef.HTTP_RETRIES, (SEND, "rate_limited")) == 1
        assert m.counter(mdef.API_ERRORS, (SEND, "rate_limited")) == 1

    def test_unknown_rule_and_reason_are_bucketed(self, build: Builders) -> None:
        hooks, m, _ = make()
        req = build.request()
        hooks.on_response(build.response(req, http_status=429, rule="bot-future-rule"))
        hooks.on_retry(build.retry(req, reason="because-reasons"))
        assert m.counter(mdef.RATE_LIMIT_429, (OTHER,)) == 1
        assert m.counter(mdef.HTTP_RETRIES, (SEND, OTHER)) == 1

    def test_response_without_cause_and_protocol_error(self, build: Builders) -> None:
        hooks, m, _ = make()
        req = build.request()
        hooks.on_request(req)
        hooks.on_response(build.response(req, http_status=200))
        hooks.on_error(
            build.error(
                req, error=ProtocolError("bad json"), http_status=200, reason="protocol_error"
            )
        )
        assert m.counter(mdef.HTTP_REQUESTS, (*SEND_LABELS, "2xx")) == 1
        assert m.counter(mdef.HTTP_FAILURES, (SEND, "ProtocolError")) == 1
        assert m.series(mdef.API_ERRORS) == []


class TestTransportFailure:
    def test_network_error_without_a_response_counts_the_attempt_itself(
        self, build: Builders
    ) -> None:
        hooks, m, tracer = make()
        req = build.request()
        hooks.on_request(req)
        hooks.on_error(build.error(req, duration=0.3, will_retry=True))
        assert m.counter(mdef.HTTP_REQUESTS, (*SEND_LABELS, "none")) == 1
        hist = m.histogram(mdef.HTTP_REQUEST_DURATION, SEND_LABELS)
        assert hist is not None
        assert hist.sum == pytest.approx(0.3)
        assert m.counter(mdef.HTTP_FAILURES, (SEND, "NetworkError")) == 1
        assert hooks.in_flight == 0
        assert m.gauge(mdef.HTTP_IN_FLIGHT) == 0
        span = tracer.spans[0]
        assert span.error_type == "NetworkError"
        assert span.attributes["anarchy.will_retry"] is True

    def test_error_class_names_are_closed_over_the_sdk_hierarchy(self, build: Builders) -> None:
        hooks, m, _ = make()
        req = build.request()
        hooks.on_error(
            build.error(req, error=InvalidTokenError("x"), error_type="InvalidTokenError")
        )
        hooks.on_error(build.error(req, error=RuntimeError("x"), error_type="SomeThirdPartyError"))
        assert m.counter(mdef.HTTP_FAILURES, (SEND, "InvalidTokenError")) == 1
        assert m.counter(mdef.HTTP_FAILURES, (SEND, OTHER)) == 1


class TestCardinality:
    def test_rendered_paths_ids_and_urls_never_reach_labels(self, build: Builders) -> None:
        hooks, m, tracer = make()
        for i in range(500):
            req = build.request(
                request_id=f"req-{i}",
                endpoint=f"POST /threads/{40000 + i}/messages",  # a (buggy) rendered path
                url=f"https://api.anarchyapps.org/bot-api/v1/threads/{40000 + i}/messages",
            )
            hooks.on_request(req)
            hooks.on_response(build.response(req, http_status=200 + (i % 5) * 100))
        endpoints = {labels[0] for labels in m.series(mdef.HTTP_REQUESTS)}
        assert endpoints == {OTHER}
        assert m.series_count < 40
        assert all(
            "4000" not in str(s.attributes) and "bot-api" not in str(s.attributes)
            for s in tracer.spans
        )

    def test_bot_label_is_hashed_and_bounded(self, build: Builders) -> None:
        metrics = InMemoryMetrics(bot_label=True, bot_kind_label=True)
        hooks = ObservabilityHooks(metrics=metrics, bot_kind="community")
        req = build.request(bot_id=BOT)
        hooks.on_request(req)  # adopts the bot id carried by the first request view
        hooks.on_response(build.response(req))
        ((labels,),) = [metrics.series(mdef.HTTP_REQUESTS)]
        assert labels[3:] == ("community", labels[4])
        assert BOT not in "".join(labels)
        assert len(labels[4]) == 8


class TestBotIdentity:
    def test_set_bot_rebinds_and_updates_the_logger(self, build: Builders) -> None:
        metrics = InMemoryMetrics(bot_label=True)
        log = InstanceLogger(level="DEBUG")
        hooks = ObservabilityHooks(metrics=metrics, logger=log)
        hooks.set_bot(BOT, "developer")
        assert log.bot_id == BOT
        hooks.on_response(build.response(build.request(bot_id=None)))
        (labels,) = metrics.series(mdef.HTTP_REQUESTS)
        assert labels[-1] != "none"
        hooks.set_bot(None)
        hooks.on_response(build.response(build.request(bot_id=None, request_id="r2")))
        assert any(s[-1] == "none" for s in metrics.series(mdef.HTTP_REQUESTS))

    def test_explicit_bot_id_is_not_overridden_by_requests(self, build: Builders) -> None:
        hooks = ObservabilityHooks(bot_id="mine", logger=InstanceLogger(level="DEBUG"))
        hooks.on_request(build.request(bot_id="theirs"))
        assert hooks.logger.bot_id == "mine"


class TestTrackingBounds:
    def test_abandoned_attempts_are_evicted_and_their_spans_ended(self, build: Builders) -> None:
        hooks, m, tracer = make(max_tracked_attempts=2)
        for i in range(5):  # attempts that never complete (e.g. cancelled tasks)
            hooks.on_request(build.request(request_id=f"r{i}"))
        assert hooks.in_flight == 2
        assert hooks.evicted == 3
        abandoned = [s for s in tracer.spans if s.error_type == "abandoned"]
        assert len(abandoned) == 3
        assert all(s.end_count == 1 for s in abandoned)
        assert m.gauge(mdef.HTTP_IN_FLIGHT) == 2

    def test_completion_of_an_unknown_attempt_is_harmless(self, build: Builders) -> None:
        hooks, m, tracer = make()
        hooks.on_response(build.response(build.request(request_id="never-started")))
        assert m.counter(mdef.HTTP_REQUESTS, (*SEND_LABELS, "2xx")) == 1
        assert tracer.spans == []
        assert m.gauge(mdef.HTTP_IN_FLIGHT) is None

    def test_duplicate_completion_ends_the_span_once(self, build: Builders) -> None:
        hooks, _, tracer = make()
        req = build.request()
        hooks.on_request(req)
        hooks.on_response(build.response(req))
        hooks.on_error(build.error(req, http_status=500, cause="internal"))
        hooks.on_response(build.response(req))
        assert tracer.spans[0].end_count == 1

    def test_null_tracer_tracks_but_creates_no_spans(self, build: Builders) -> None:
        hooks = ObservabilityHooks(metrics=InMemoryMetrics())
        req = build.request()
        hooks.on_request(req)
        assert hooks.in_flight == 1
        assert hooks._open[(req.request_id, req.attempt)] is NULL_SPAN
        hooks.on_response(build.response(req))
        assert hooks.in_flight == 0

    def test_invalid_arguments(self) -> None:
        with pytest.raises(ValueError):
            ObservabilityHooks(max_tracked_attempts=0)
        with pytest.raises(ValueError):
            ObservabilityHooks(slow_request_threshold=0)


class TestFaultContainment:
    class Exploding(InMemoryMetrics):
        def _inc(self, *a: Any, **k: Any) -> None:
            raise RuntimeError("recorder is broken")

    def test_a_broken_recorder_never_breaks_traffic_and_is_reported_once(
        self, build: Builders, caplog: pytest.LogCaptureFixture
    ) -> None:
        hooks = ObservabilityHooks(metrics=self.Exploding())
        req = build.request()
        with caplog.at_level(logging.WARNING, logger="AnarchyBots.observability"):
            hooks.on_request(req)
            for _ in range(3):
                hooks.on_response(build.response(req))
            hooks.on_error(build.error(req))
            hooks.on_retry(build.retry(req))
        assert hooks.faults == 5
        assert (
            len([r for r in caplog.records if "contained" in r.getMessage()]) == 1
        )  # first only (then 1/1000)
        assert "RuntimeError" in caplog.records[0].getMessage()
        assert "recorder is broken" not in caplog.records[0].getMessage()

    def test_on_request_never_raises_even_if_the_tracer_does(self, build: Builders) -> None:
        class BadTracer:
            enabled = True

            def start_span(self, *a: Any, **k: Any) -> Any:
                raise RuntimeError("tracer down")

        hooks = ObservabilityHooks(tracer=BadTracer())
        hooks.on_request(build.request())  # a raising request hook would veto the API call
        assert hooks.faults == 1

    def test_fault_log_is_throttled(
        self, build: Builders, caplog: pytest.LogCaptureFixture
    ) -> None:
        hooks = ObservabilityHooks(metrics=self.Exploding())
        with caplog.at_level(logging.WARNING, logger="AnarchyBots.observability"):
            for _ in range(2001):
                hooks.on_response(build.response(build.request()))
        assert hooks.faults == 2001
        assert len(caplog.records) == 3  # #1, #1000, #2000


class TestDisabledTelemetry:
    def test_default_is_a_noop_but_still_tracks_nothing_visible(self, build: Builders) -> None:
        hooks = ObservabilityHooks()
        assert isinstance(hooks.metrics, NullMetrics)
        req = build.request()
        hooks.on_request(req)
        hooks.on_response(build.response(req))
        hooks.on_error(build.error(req))
        hooks.on_retry(build.retry(req))
        hooks.on_rate_limit_wait("bot-send", 1.0)
        hooks.on_rate_limit_rejected("bot-send", "queue_full")
        hooks.observe_pool({"active": 1})
        assert hooks.faults == 0
        assert hooks.in_flight == 0
        assert "ObservabilityHooks" in repr(hooks)

    def test_plugs_into_transport_hooks_collect(self) -> None:
        collected = TransportHooks.collect([ObservabilityHooks()])
        assert len(collected.on_request) == len(collected.on_response) == 1
        assert len(collected.on_error) == len(collected.on_retry) == 1
        assert not collected.has_async


class TestLogging:
    def _hooks(self, level: str = "DEBUG") -> ObservabilityHooks:
        return ObservabilityHooks(
            logger=InstanceLogger(get_logger("transport"), level=level), slow_request_threshold=1.0
        )

    def test_debug_records_per_attempt(
        self, build: Builders, caplog: pytest.LogCaptureFixture
    ) -> None:
        hooks = self._hooks()
        req = build.request(request_id="abc")
        with caplog.at_level(logging.DEBUG, logger="AnarchyBots"):
            hooks.on_request(req)
            hooks.on_response(build.response(req, duration=0.0123))
        request_rec, response_rec = caplog.records
        assert request_rec.getMessage().startswith("http.request ")
        assert fields_of(response_rec)["status"] == 200
        assert fields_of(response_rec)["duration_ms"] == 12.3
        assert fields_of(request_rec)["request_id"] == "abc"

    def test_quiet_at_default_level(
        self, build: Builders, caplog: pytest.LogCaptureFixture
    ) -> None:
        hooks = self._hooks("WARNING")
        req = build.request()
        with caplog.at_level(logging.DEBUG, logger="AnarchyBots"):
            hooks.on_request(req)
            hooks.on_response(build.response(req))
            hooks.on_retry(build.retry(req))
        assert caplog.records == []

    def test_429_slow_and_failure_levels(
        self, build: Builders, caplog: pytest.LogCaptureFixture
    ) -> None:
        hooks = self._hooks("INFO")
        req = build.request()
        with caplog.at_level(logging.DEBUG, logger="AnarchyBots"):
            hooks.on_response(
                build.response(
                    req, http_status=429, rule="bot-send", retry_after=3.0, will_retry=True
                )
            )
            hooks.on_response(build.response(req, duration=2.5))
            hooks.on_error(build.error(req, will_retry=True))
            hooks.on_error(build.error(req, will_retry=False, cause="not_in_chat", http_status=403))
            hooks.on_retry(build.retry(req))
        got = [(r.levelname, r.getMessage().split()[0]) for r in caplog.records]
        assert got == [
            ("WARNING", "http.rate_limited"),
            ("WARNING", "http.slow"),
            ("INFO", "http.attempt_failed"),
            ("WARNING", "http.failed"),
            ("INFO", "http.retry"),
        ]
        assert fields_of(caplog.records[0])["rule"] == "bot-send"

    def test_logs_never_contain_urls_ids_or_secrets(
        self, build: Builders, caplog: pytest.LogCaptureFixture
    ) -> None:
        hooks = ObservabilityHooks(
            logger=InstanceLogger(get_logger("transport"), level="DEBUG", secrets=[TOKEN])
        )
        req = build.request()
        with caplog.at_level(logging.DEBUG, logger="AnarchyBots"):
            hooks.on_request(req)
            hooks.on_response(build.response(req))
            hooks.on_error(
                build.error(
                    req, message=f"upstream rejected Authorization: Bot {TOKEN}", will_retry=False
                )
            )
        text = "\n".join(r.getMessage() for r in caplog.records)
        assert "48213" not in text
        assert "bot-api" not in text
        assert "https://" not in text
        assert TOKEN not in text

    def test_accepts_a_plain_stdlib_logger(
        self, build: Builders, caplog: pytest.LogCaptureFixture
    ) -> None:
        hooks = ObservabilityHooks(logger=logging.getLogger("AnarchyBots.custom"))
        with caplog.at_level(logging.WARNING, logger="AnarchyBots"):
            hooks.on_error(build.error(build.request(), will_retry=False))
        assert caplog.records
        assert caplog.records[0].name == "AnarchyBots.custom"


class TestExtraSignals:
    def test_rate_limit_wait_and_rejection(self, caplog: pytest.LogCaptureFixture) -> None:
        metrics = InMemoryMetrics()
        hooks = ObservabilityHooks(
            metrics=metrics, logger=InstanceLogger(get_logger("rl"), level="DEBUG")
        )
        with caplog.at_level(logging.DEBUG, logger="AnarchyBots"):
            hooks.on_rate_limit_wait("bot-send", 1.5)
            hooks.on_rate_limit_rejected("bot-thread", "queue_full")
            hooks.on_rate_limit_rejected(None, "weird")
        hist = metrics.histogram(mdef.RATE_LIMIT_WAIT, ("bot-send",))
        assert hist is not None
        assert hist.sum == 1.5
        assert metrics.counter(mdef.RATE_LIMIT_REJECTIONS, ("bot-thread", "queue_full")) == 1
        assert metrics.counter(mdef.RATE_LIMIT_REJECTIONS, ("none", OTHER)) == 1
        assert [r.getMessage().split()[0] for r in caplog.records] == [
            "ratelimit.wait", "ratelimit.rejected", "ratelimit.rejected",
        ]  # fmt: skip

    def test_observe_pool_accepts_pool_stats_mappings_and_junk(self) -> None:
        metrics = InMemoryMetrics()
        hooks = ObservabilityHooks(metrics=metrics)
        stats = PoolStats(
            in_flight=1, max_concurrency=64, max_connections=100, max_keepalive_connections=20,
            requests_total=5, attempts_total=5, retries_total=0, errors_total=0, closed=False,
            connections_open=3, connections_active=2, connections_idle=1,
        )  # fmt: skip
        hooks.observe_pool(stats)
        assert metrics.gauge(mdef.POOL_CONNECTIONS, ("active",)) == 2
        assert metrics.gauge(mdef.POOL_CONNECTIONS, ("idle",)) == 1
        hooks.observe_pool({"active": 7})
        assert metrics.gauge(mdef.POOL_CONNECTIONS, ("active",)) == 7
        assert metrics.gauge(mdef.POOL_CONNECTIONS, ("idle",)) == 1  # untouched
        hooks.observe_pool({"active": True, "idle": "many"})  # not numbers: ignored
        hooks.observe_pool(object())
        hooks.observe_pool(
            PoolStats(1, 1, 1, 1, 0, 0, 0, 0, False)
        )  # MockTransport: connections unknown (None)
        assert hooks.faults == 0
        assert metrics.gauge(mdef.POOL_CONNECTIONS, ("active",)) == 7
