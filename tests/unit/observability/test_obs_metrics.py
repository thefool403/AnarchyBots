"""Metric schema, NullMetrics and InMemoryMetrics (the reference recorder)."""

from __future__ import annotations

import re
import threading

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from AnarchyBots.observability import metrics as mdef
from AnarchyBots.observability.labels import NO_BOT, NONE, BotLabeler
from AnarchyBots.observability.metrics import (
    ALL_METRICS,
    METRICS_BY_NAME,
    InMemoryMetrics,
    MetricKind,
    MetricsRecorder,
    NullMetrics,
)
from AnarchyBots.observability.recorders import record_event_processed, record_live_transition

#: Every label name the SDK may ever emit. User/message/thread ids are not here, by design.
ALLOWED_LABEL_NAMES = {
    "endpoint", "method", "status_class", "cause", "reason", "rule", "state",
    "event_type", "outcome", "from_state", "to_state", "error_type",
}  # fmt: skip
FORBIDDEN_FRAGMENTS = ("user", "uid", "message_id", "thread", "nickname", "content", "ip", "token")


class TestSchema:
    def test_names_are_unique_prometheus_valid_and_namespaced(self) -> None:
        names = [m.name for m in ALL_METRICS]
        assert len(names) == len(set(names)) == len(METRICS_BY_NAME)
        for spec in ALL_METRICS:
            assert re.fullmatch(r"[a-z][a-z0-9_]*", spec.name), spec.name
            assert spec.name.startswith("anarchy_")
            assert spec.description.endswith(".")

    def test_counters_end_in_total_histograms_in_seconds(self) -> None:
        for spec in ALL_METRICS:
            if spec.kind is MetricKind.COUNTER:
                assert spec.name.endswith("_total"), spec.name
            if spec.kind is MetricKind.HISTOGRAM:
                assert spec.name.endswith("_seconds"), spec.name
                assert spec.buckets, spec.name
                assert list(spec.buckets) == sorted(set(spec.buckets))  # type: ignore[arg-type]
            else:
                assert spec.buckets is None

    def test_label_names_are_low_cardinality_by_construction(self) -> None:
        for spec in ALL_METRICS:
            assert set(spec.labels) <= ALLOWED_LABEL_NAMES, spec.name
            for label in spec.labels:
                assert not any(f in label for f in FORBIDDEN_FRAGMENTS), (spec.name, label)

    def test_every_documented_signal_has_a_metric(self) -> None:
        expected = {
            "latency": mdef.HTTP_REQUEST_DURATION,
            "status": mdef.HTTP_REQUESTS,
            "api cause": mdef.API_ERRORS,
            "retries": mdef.HTTP_RETRIES,
            "rate-limit waits": mdef.RATE_LIMIT_WAIT,
            "pool": mdef.POOL_CONNECTIONS,
            "event latency": mdef.EVENT_DURATION, "queue depth": mdef.EVENT_QUEUE_DEPTH,
            "handler failures": mdef.HANDLER_FAILURES, "live state": mdef.LIVE_TRANSITIONS,
        }  # fmt: skip
        assert all(spec in ALL_METRICS for spec in expected.values())

    def test_spec_identity_hashing_and_repr(self) -> None:
        assert mdef.HTTP_REQUESTS == mdef.HTTP_REQUESTS
        assert repr(mdef.HTTP_REQUESTS) == "MetricSpec('anarchy_http_requests_total')"
        assert METRICS_BY_NAME["anarchy_http_requests_total"] is mdef.HTTP_REQUESTS


class TestNullMetrics:
    def test_is_disabled_and_inert(self) -> None:
        null = NullMetrics()
        assert null.enabled is False
        assert null.extra_label_names == ()
        assert null.inc(mdef.HTTP_REQUESTS, ("a", "b", "c")) is None
        assert null.observe(mdef.HTTP_REQUEST_DURATION, 1.0) is None
        assert null.set(mdef.EVENT_QUEUE_DEPTH, 1.0) is None
        assert null.bind(bot_id="x", bot_kind="developer") is null
        assert repr(null) == "NullMetrics()"

    def test_conforms_to_the_protocol(self) -> None:
        assert isinstance(NullMetrics(), MetricsRecorder)
        assert isinstance(InMemoryMetrics(), MetricsRecorder)


class TestInMemoryCounters:
    def test_counter_accumulates_per_label_set(self) -> None:
        m = InMemoryMetrics()
        m.inc(mdef.HTTP_REQUESTS, ("GET /me", "GET", "2xx"))
        m.inc(mdef.HTTP_REQUESTS, ("GET /me", "GET", "2xx"), 2)
        m.inc(mdef.HTTP_REQUESTS, ("GET /me", "GET", "5xx"))
        assert m.counter(mdef.HTTP_REQUESTS, ("GET /me", "GET", "2xx")) == 3
        assert m.counter(mdef.HTTP_REQUESTS, ("GET /me", "GET", "5xx")) == 1
        assert m.counter(mdef.HTTP_REQUESTS, ("GET /me", "GET", "4xx")) == 0
        assert m.series(mdef.HTTP_REQUESTS) == [
            ("GET /me", "GET", "2xx"),
            ("GET /me", "GET", "5xx"),
        ]

    def test_counters_cannot_decrease(self) -> None:
        with pytest.raises(ValueError, match="only increase"):
            InMemoryMetrics().inc(mdef.EVENTS_MISSED, (), -1)

    def test_unlabelled_metric(self) -> None:
        m = InMemoryMetrics()
        m.inc(mdef.EVENTS_MISSED)
        m.inc(mdef.EVENTS_MISSED)
        assert m.counter(mdef.EVENTS_MISSED) == 2

    @pytest.mark.parametrize("labels", [(), ("only-one",), ("a", "b", "c", "d")])
    def test_wrong_label_arity_is_a_programming_error(self, labels: tuple[str, ...]) -> None:
        with pytest.raises(ValueError, match="expected 3 label value"):
            InMemoryMetrics().inc(mdef.HTTP_REQUESTS, labels)


class TestInMemoryGaugesAndHistograms:
    def test_gauge_keeps_last_value(self) -> None:
        m = InMemoryMetrics()
        assert m.gauge(mdef.EVENT_QUEUE_DEPTH) is None
        m.set(mdef.EVENT_QUEUE_DEPTH, 4)
        m.set(mdef.EVENT_QUEUE_DEPTH, 2)
        assert m.gauge(mdef.EVENT_QUEUE_DEPTH) == 2

    def test_histogram_uses_prometheus_le_semantics(self) -> None:
        m = InMemoryMetrics()
        labels = ("GET /me", "GET")
        for value in (0.005, 0.006, 0.2, 100.0):  # 0.005 sits exactly on the first bound (le)
            m.observe(mdef.HTTP_REQUEST_DURATION, value, labels)
        snap = m.histogram(mdef.HTTP_REQUEST_DURATION, labels)
        assert snap is not None
        assert snap.count == 4
        assert snap.sum == pytest.approx(100.211)
        assert (snap.min, snap.max) == (0.005, 100.0)
        cumulative = dict(snap.buckets)
        assert cumulative[0.005] == 1
        assert cumulative[0.01] == 2
        assert cumulative[0.25] == 3
        assert cumulative[float("inf")] == 4
        counts = [c for _, c in snap.buckets]
        assert counts == sorted(counts)  # cumulative => monotone
        assert m.histogram(mdef.HTTP_REQUEST_DURATION, ("x", "GET")) is None

    def test_reset(self) -> None:
        m = InMemoryMetrics()
        m.inc(mdef.EVENTS_MISSED)
        m.set(mdef.EVENT_QUEUE_DEPTH, 1)
        m.observe(mdef.EVENT_DURATION, 0.1, ("message",))
        assert m.series_count == 3
        m.reset()
        assert m.series_count == 0
        assert m.dropped_series == 0
        assert "InMemoryMetrics" in repr(m)


class TestBoundSeries:
    def test_max_series_drops_new_series_and_counts_them(self) -> None:
        m = InMemoryMetrics(max_series=3)
        for i in range(10):
            m.inc(mdef.HTTP_RETRIES, ("GET /me", f"r{i}"))
        assert m.series_count == 3
        assert m.dropped_series == 7
        m.inc(mdef.HTTP_RETRIES, ("GET /me", "r0"))  # existing series still update
        assert m.counter(mdef.HTTP_RETRIES, ("GET /me", "r0")) == 2

    def test_max_series_applies_to_every_kind(self) -> None:
        m = InMemoryMetrics(max_series=2)
        m.inc(mdef.EVENTS_MISSED)
        m.set(mdef.EVENT_QUEUE_DEPTH, 1)
        m.observe(mdef.EVENT_DURATION, 1.0, ("message",))
        m.set(mdef.LIVE_ROOMS, 1)
        assert m.series_count == 2
        assert m.dropped_series == 2

    def test_invalid_max_series(self) -> None:
        with pytest.raises(ValueError):
            InMemoryMetrics(max_series=0)

    @given(st.lists(st.tuples(st.text(max_size=12), st.text(max_size=12)), max_size=200))
    @settings(max_examples=40)
    def test_hostile_label_values_cannot_exceed_the_cap_or_the_normalised_space(
        self, pairs: list[tuple[str, str]]
    ) -> None:
        m = InMemoryMetrics()
        for event_type, outcome in pairs:
            record_event_processed(m, event_type, 0.01, outcome)
        # 13 known types + "other"  x  6 known outcomes + "other"  -> a closed, small space
        assert len(m.series(mdef.EVENTS_PROCESSED)) <= 14 * 7
        assert len(m.series(mdef.EVENT_DURATION)) <= 14

    @given(st.lists(st.tuples(st.text(max_size=10), st.text(max_size=10)), max_size=100))
    @settings(max_examples=30)
    def test_live_transition_space_is_closed(self, pairs: list[tuple[str, str]]) -> None:
        m = InMemoryMetrics()
        for a, b in pairs:
            record_live_transition(m, a, b)
        assert len(m.series(mdef.LIVE_TRANSITIONS)) <= 11 * 11


class TestExtraLabelsAndBinding:
    def test_no_extras_means_bind_returns_the_recorder(self) -> None:
        m = InMemoryMetrics()
        assert m.bind(bot_id="x") is m
        assert m.extra_label_names == ()

    def test_bot_kind_and_bot_labels_are_appended(self) -> None:
        m = InMemoryMetrics(bot_kind_label=True, bot_label=True)
        assert m.extra_label_names == ("bot_kind", "bot")
        bot = "6f1c2b9e-3d4a-4e5f-8a7b-1c2d3e4f5a6b"
        bound = m.bind(bot_id=bot, bot_kind="community")
        bound.inc(mdef.EVENTS_PROCESSED, ("message", "ok"))
        ((labels,),) = [m.series(mdef.EVENTS_PROCESSED)]
        assert labels[:2] == ("message", "ok")
        assert labels[2] == "community"
        assert labels[3] != bot
        assert bot not in "".join(labels)
        assert len(labels[3]) == 8

    def test_unbound_use_pads_with_none(self) -> None:
        m = InMemoryMetrics(bot_kind_label=True, bot_label=True)
        m.inc(mdef.EVENTS_MISSED)
        assert m.series(mdef.EVENTS_MISSED) == [(NONE, NO_BOT)]
        assert m.counter(mdef.EVENTS_MISSED, ()) == 1

    def test_only_one_extra(self) -> None:
        m = InMemoryMetrics(bot_label=True)
        m.bind(bot_id="abc", bot_kind="developer").set(mdef.EVENT_QUEUE_DEPTH, 3)
        (labels,) = m.series(mdef.EVENT_QUEUE_DEPTH)
        assert len(labels) == 1

    def test_bound_recorder_all_three_kinds_and_rebind(self) -> None:
        m = InMemoryMetrics(bot_label=True, bot_kind_label=True)
        bound = m.bind(bot_id="a", bot_kind="developer")
        bound.inc(mdef.EVENTS_MISSED)
        bound.set(mdef.LIVE_ROOMS, 2)
        bound.observe(mdef.EVENT_DURATION, 0.5, ("ping",))
        assert bound.enabled
        assert bound.extra_label_names == ("bot_kind", "bot")
        other = bound.bind(bot_id="b", bot_kind="community")
        other.inc(mdef.EVENTS_MISSED)
        assert len(m.series(mdef.EVENTS_MISSED)) == 2
        assert "_BoundRecorder" in repr(bound)
        assert isinstance(bound, MetricsRecorder)

    def test_bot_label_is_bounded_by_the_labeler(self) -> None:
        m = InMemoryMetrics(bot_label=True, labeler=BotLabeler(max_bots=5))
        for i in range(100):
            m.bind(bot_id=f"bot-{i}").inc(mdef.EVENTS_MISSED)
        assert len(m.series(mdef.EVENTS_MISSED)) == 6  # five hashes + "other"

    def test_explicit_full_labels_are_accepted(self) -> None:
        m = InMemoryMetrics(bot_label=True)
        m.inc(mdef.EVENTS_PROCESSED, ("message", "ok", "custom"))
        assert m.counter(mdef.EVENTS_PROCESSED, ("message", "ok", "custom")) == 1


class TestThreadSafety:
    def test_concurrent_increments_are_not_lost(self) -> None:
        m = InMemoryMetrics()
        threads, per_thread = 8, 2000

        def work() -> None:
            for _ in range(per_thread):
                m.inc(mdef.EVENTS_MISSED)
                m.observe(mdef.EVENT_DURATION, 0.001, ("message",))

        workers = [threading.Thread(target=work) for _ in range(threads)]
        for t in workers:
            t.start()
        for t in workers:
            t.join()
        assert m.counter(mdef.EVENTS_MISSED) == threads * per_thread
        hist = m.histogram(mdef.EVENT_DURATION, ("message",))
        assert hist is not None
        assert hist.count == threads * per_thread


class TestRecorderBase:
    def test_abstract_hooks_raise(self) -> None:
        base = mdef.RecorderBase()
        with pytest.raises(NotImplementedError):
            base.inc(mdef.EVENTS_MISSED)
        with pytest.raises(NotImplementedError):
            base.observe(mdef.EVENT_DURATION, 1.0, ("message",))
        with pytest.raises(NotImplementedError):
            base.set(mdef.LIVE_ROOMS, 1.0)
        assert base.enabled is True
        assert base.max_series == 10_000
