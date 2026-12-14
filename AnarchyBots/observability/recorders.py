"""Plain recording helpers other modules call through an injected :class:`MetricsRecorder`.

Each function is a thin, allocation-light wrapper: it returns immediately when the recorder is
disabled (:class:`~AnarchyBots.observability.metrics.NullMetrics`, the default), otherwise it
normalises its inputs to the bounded label vocabulary of :mod:`AnarchyBots.observability.labels` and
records one sample. They import nothing from the ``events`` / ``live`` / ``rate_limits`` packages
(duck typing only), so any module may use them without creating import cycles.
"""

from __future__ import annotations

from typing import Any

from AnarchyBots.observability.labels import (
    event_type_label,
    live_state_label,
    outcome_label,
    rule_label,
)
from AnarchyBots.observability.metrics import (
    EVENT_DURATION,
    EVENT_QUEUE_DEPTH,
    EVENTS_MISSED,
    EVENTS_PROCESSED,
    HANDLER_FAILURES,
    LIVE_ROOMS,
    LIVE_TRANSITIONS,
    POOL_CONNECTIONS,
    RATE_LIMIT_ACQUIRED,
    RATE_LIMIT_REJECTIONS,
    RATE_LIMIT_WAIT,
    RATE_LIMIT_WAITED_TOTAL,
    RATE_LIMIT_WAITING,
    MetricsRecorder,
)

__all__ = [
    "RateLimitStatsExporter",
    "record_event_processed",
    "record_handler_failure",
    "record_live_transition",
    "record_missed_events",
    "record_pool_stats",
    "record_queue_depth",
    "record_rate_limit_rejection",
    "record_rate_limit_wait",
]


# -----------------------------------------------------------------------------------------------
# events
def record_event_processed(
    metrics: MetricsRecorder, event_type: str, duration: float, outcome: str = "ok"
) -> None:
    """One event finished: count it by ``(event_type, outcome)`` and observe its processing latency.

    Unknown (future) event types and outcomes are bucketed as ``"other"`` - never a free-form label.
    """
    if not metrics.enabled:
        return
    et = event_type_label(event_type)
    metrics.inc(EVENTS_PROCESSED, (et, outcome_label(outcome)))
    metrics.observe(EVENT_DURATION, duration, (et,))


def record_handler_failure(metrics: MetricsRecorder, event_type: str) -> None:
    """A handler raised while processing an event of ``event_type``."""
    if not metrics.enabled:
        return
    metrics.inc(HANDLER_FAILURES, (event_type_label(event_type),))


def record_queue_depth(metrics: MetricsRecorder, depth: int) -> None:
    """Current length of the bounded dispatcher queue."""
    if not metrics.enabled:
        return
    metrics.set(EVENT_QUEUE_DEPTH, float(depth))


def record_missed_events(metrics: MetricsRecorder) -> None:
    """A polling page reported ``missed: true``."""
    if not metrics.enabled:
        return
    metrics.inc(EVENTS_MISSED)


# -------------------------------------------------------------------------------------------- live
# rooms
def record_live_transition(
    metrics: MetricsRecorder,
    from_state: str,
    to_state: str,
    *,
    rooms_active: int | None = None,
) -> None:
    """A live-room state machine moved ``from_state`` → ``to_state`` (``rooms_active`` updates the
    gauge)."""
    if not metrics.enabled:
        return
    metrics.inc(LIVE_TRANSITIONS, (live_state_label(from_state), live_state_label(to_state)))
    if rooms_active is not None:
        metrics.set(LIVE_ROOMS, float(rooms_active))


# ------------------------------------------------------------------------------------ rate limiting
# / pool
def record_rate_limit_wait(metrics: MetricsRecorder, rule: str | None, seconds: float) -> None:
    """A caller waited ``seconds`` for client-side quota of ``rule``."""
    if not metrics.enabled:
        return
    metrics.observe(RATE_LIMIT_WAIT, seconds, (rule_label(rule),))


def record_rate_limit_rejection(metrics: MetricsRecorder, rule: str | None, reason: str) -> None:
    """The client-side limiter refused a request. ``reason``: ``"queue_full"`` or
    ``"wait_timeout"``."""
    if not metrics.enabled:
        return
    bucket = reason if reason in ("queue_full", "wait_timeout") else "other"
    metrics.inc(RATE_LIMIT_REJECTIONS, (rule_label(rule), bucket))


def record_pool_stats(metrics: MetricsRecorder, *, active: int, idle: int) -> None:
    """Connection-pool occupancy (where the transport can report it)."""
    if not metrics.enabled:
        return
    metrics.set(POOL_CONNECTIONS, float(active), ("active",))
    metrics.set(POOL_CONNECTIONS, float(idle), ("idle",))


class RateLimitStatsExporter:
    """Turns successive ``RateLimiter.stats()`` snapshots into metrics (cumulative counters →
    deltas).

    It is duck-typed against :class:`~AnarchyBots.rate_limits.stats.RateLimitStats` (attributes
    ``acquired``, ``waiting_now``, ``rejected_queue_full``, ``rejected_timeout`` and ``rules`` with
    per-rule ``acquired`` / ``waited_seconds``), so it works with any limiter that exposes the same
    snapshot shape. Call :meth:`export` periodically (e.g. from a scrape callback or a background
    task); one exporter per limiter — it keeps the previous snapshot to compute deltas.
    """

    __slots__ = ("_metrics", "_prev_queue_full", "_prev_rules", "_prev_timeout")

    def __init__(self, metrics: MetricsRecorder) -> None:
        self._metrics = metrics
        self._prev_rules: dict[str, tuple[int, float]] = {}
        self._prev_queue_full = 0
        self._prev_timeout = 0

    def export(self, stats: Any) -> None:
        """Publish ``stats`` (a limiter snapshot) to the recorder."""
        m = self._metrics
        if not m.enabled:
            return
        m.set(RATE_LIMIT_WAITING, float(stats.waiting_now))
        for name, rule in stats.rules.items():
            label = rule_label(name)
            prev_acq, prev_secs = self._prev_rules.get(name, (0, 0.0))
            acq, secs = int(rule.acquired), float(rule.waited_seconds)
            d_acq = acq - prev_acq if acq >= prev_acq else acq  # counter reset => count from zero
            d_secs = secs - prev_secs if secs >= prev_secs else secs
            if d_acq:
                m.inc(RATE_LIMIT_ACQUIRED, (label,), float(d_acq))
            if d_secs > 0:
                m.inc(RATE_LIMIT_WAITED_TOTAL, (label,), d_secs)
            self._prev_rules[name] = (acq, secs)
        queue_full = int(stats.rejected_queue_full)
        timeout = int(stats.rejected_timeout)
        d_qf = (
            queue_full - self._prev_queue_full
            if queue_full >= self._prev_queue_full
            else queue_full
        )
        d_to = timeout - self._prev_timeout if timeout >= self._prev_timeout else timeout
        if d_qf:
            m.inc(RATE_LIMIT_REJECTIONS, (rule_label(None), "queue_full"), float(d_qf))
        if d_to:
            m.inc(RATE_LIMIT_REJECTIONS, (rule_label(None), "wait_timeout"), float(d_to))
        self._prev_queue_full = queue_full
        self._prev_timeout = timeout
