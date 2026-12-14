"""Plain recorder helpers + the rate-limit stats delta exporter."""

from __future__ import annotations

from types import MappingProxyType, SimpleNamespace

from AnarchyBots.observability import metrics as mdef
from AnarchyBots.observability.labels import OTHER
from AnarchyBots.observability.metrics import InMemoryMetrics, NullMetrics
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
from AnarchyBots.rate_limits.stats import RateLimitStats, RuleStats


class TestEventHelpers:
    def test_event_processed_counts_and_times(self) -> None:
        m = InMemoryMetrics()
        record_event_processed(m, "message", 0.25)
        record_event_processed(m, "message", 0.75, "error")
        record_event_processed(m, "room.future", 0.1, "exploded")
        assert m.counter(mdef.EVENTS_PROCESSED, ("message", "ok")) == 1
        assert m.counter(mdef.EVENTS_PROCESSED, ("message", "error")) == 1
        assert m.counter(mdef.EVENTS_PROCESSED, (OTHER, OTHER)) == 1
        hist = m.histogram(mdef.EVENT_DURATION, ("message",))
        assert hist is not None
        assert hist.count == 2
        assert hist.sum == 1.0

    def test_handler_failure_queue_depth_missed(self) -> None:
        m = InMemoryMetrics()
        record_handler_failure(m, "interaction")
        record_handler_failure(m, "unheard.of")
        record_queue_depth(m, 12)
        record_missed_events(m)
        record_missed_events(m)
        assert m.counter(mdef.HANDLER_FAILURES, ("interaction",)) == 1
        assert m.counter(mdef.HANDLER_FAILURES, (OTHER,)) == 1
        assert m.gauge(mdef.EVENT_QUEUE_DEPTH) == 12
        assert m.counter(mdef.EVENTS_MISSED) == 2

    def test_live_transition_and_rooms_gauge(self) -> None:
        m = InMemoryMetrics()
        record_live_transition(m, "waiting_ready", "READY", rooms_active=1)
        record_live_transition(m, "READY", "mystery")
        assert m.counter(mdef.LIVE_TRANSITIONS, ("WAITING_READY", "READY")) == 1
        assert m.counter(mdef.LIVE_TRANSITIONS, ("READY", OTHER)) == 1
        assert m.gauge(mdef.LIVE_ROOMS) == 1

    def test_rate_limit_and_pool_helpers(self) -> None:
        m = InMemoryMetrics()
        record_rate_limit_wait(m, "bot-send", 2.0)
        record_rate_limit_rejection(m, "bot-send", "wait_timeout")
        record_rate_limit_rejection(m, "bot-send", "anything-else")
        record_pool_stats(m, active=3, idle=4)
        hist = m.histogram(mdef.RATE_LIMIT_WAIT, ("bot-send",))
        assert hist is not None
        assert hist.sum == 2.0
        assert m.counter(mdef.RATE_LIMIT_REJECTIONS, ("bot-send", "wait_timeout")) == 1
        assert m.counter(mdef.RATE_LIMIT_REJECTIONS, ("bot-send", OTHER)) == 1
        assert (
            m.gauge(mdef.POOL_CONNECTIONS, ("active",)),
            m.gauge(mdef.POOL_CONNECTIONS, ("idle",)),
        ) == (3, 4)

    def test_every_helper_is_inert_with_the_null_recorder(self) -> None:
        null = NullMetrics()
        record_event_processed(null, "message", 1.0)
        record_handler_failure(null, "message")
        record_queue_depth(null, 1)
        record_missed_events(null)
        record_live_transition(null, "A", "B", rooms_active=2)
        record_rate_limit_wait(null, "bot-send", 1.0)
        record_rate_limit_rejection(null, None, "queue_full")
        record_pool_stats(null, active=1, idle=1)
        RateLimitStatsExporter(null).export(SimpleNamespace())  # not even inspected when disabled

    def test_helpers_work_through_a_bound_recorder(self) -> None:
        m = InMemoryMetrics(bot_label=True)
        bound = m.bind(bot_id="abc")
        record_event_processed(bound, "ping", 0.1)
        (labels,) = m.series(mdef.EVENTS_PROCESSED)
        assert labels[:2] == ("ping", "ok")
        assert len(labels) == 3


def _stats(**overrides: object) -> RateLimitStats:
    rules = overrides.pop("rules", {})
    return RateLimitStats(rules=MappingProxyType(dict(rules)), **overrides)  # type: ignore[arg-type]


class TestRateLimitStatsExporter:
    def test_exports_deltas_not_cumulative_totals(self) -> None:
        m = InMemoryMetrics()
        exporter = RateLimitStatsExporter(m)
        exporter.export(
            _stats(waiting_now=2, rules={"bot-send": RuleStats(acquired=5, waited_seconds=1.5)})
        )
        exporter.export(
            _stats(waiting_now=0, rules={"bot-send": RuleStats(acquired=8, waited_seconds=4.0)})
        )
        assert m.counter(mdef.RATE_LIMIT_ACQUIRED, ("bot-send",)) == 8  # 5 then +3, not 5 + 8
        assert m.counter(mdef.RATE_LIMIT_WAITED_TOTAL, ("bot-send",)) == 4.0
        assert m.gauge(mdef.RATE_LIMIT_WAITING) == 0

    def test_unchanged_snapshot_adds_nothing(self) -> None:
        m = InMemoryMetrics()
        exporter = RateLimitStatsExporter(m)
        snap = _stats(rules={"bot-read": RuleStats(acquired=3)})
        exporter.export(snap)
        exporter.export(snap)
        assert m.counter(mdef.RATE_LIMIT_ACQUIRED, ("bot-read",)) == 3
        assert m.series(mdef.RATE_LIMIT_WAITED_TOTAL) == []

    def test_counter_reset_is_treated_as_a_fresh_start(self) -> None:
        m = InMemoryMetrics()
        exporter = RateLimitStatsExporter(m)
        exporter.export(_stats(rules={"bot-send": RuleStats(acquired=10, waited_seconds=3.0)}))
        exporter.export(
            _stats(rules={"bot-send": RuleStats(acquired=2, waited_seconds=0.5)})
        )  # limiter recreated
        assert m.counter(mdef.RATE_LIMIT_ACQUIRED, ("bot-send",)) == 12
        assert m.counter(mdef.RATE_LIMIT_WAITED_TOTAL, ("bot-send",)) == 3.5

    def test_rejections_and_unknown_rule_bucketing(self) -> None:
        m = InMemoryMetrics()
        exporter = RateLimitStatsExporter(m)
        exporter.export(
            _stats(
                rejected_queue_full=2, rejected_timeout=1, rules={"bot-new": RuleStats(acquired=1)}
            )
        )
        exporter.export(
            _stats(
                rejected_queue_full=3, rejected_timeout=1, rules={"bot-new": RuleStats(acquired=1)}
            )
        )
        exporter.export(_stats(rejected_queue_full=1, rejected_timeout=0))  # reset
        assert m.counter(mdef.RATE_LIMIT_REJECTIONS, ("none", "queue_full")) == 4
        assert m.counter(mdef.RATE_LIMIT_REJECTIONS, ("none", "wait_timeout")) == 1
        assert m.counter(mdef.RATE_LIMIT_ACQUIRED, (OTHER,)) == 1

    def test_works_with_a_live_limiter_snapshot(self) -> None:
        from AnarchyBots.config import RateLimitConfig
        from AnarchyBots.rate_limits.limiter import RateLimiter
        from AnarchyBots.testing.clock import FakeClock

        limiter = RateLimiter(RateLimitConfig(), bot_key="bot-under-test", clock=FakeClock())
        limiter.acquire_sync("GET /me")
        limiter.acquire_sync("GET /me")
        m = InMemoryMetrics()
        RateLimitStatsExporter(m).export(limiter.stats())
        assert m.counter(mdef.RATE_LIMIT_ACQUIRED, ("bot-read",)) == 2
        assert m.counter(mdef.RATE_LIMIT_ACQUIRED, ("bot-api-ip",)) == 2
