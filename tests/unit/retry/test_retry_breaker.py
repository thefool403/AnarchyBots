"""CircuitBreaker: transitions, probes, transparency of the failure that opened it."""

from __future__ import annotations

import threading

import pytest

from AnarchyBots.config import CircuitBreakerConfig
from AnarchyBots.exceptions import CircuitOpenError, NetworkError
from AnarchyBots.retry import CircuitBreaker
from AnarchyBots.testing.clock import FakeClock


def breaker(**kw):
    clock = FakeClock()
    return CircuitBreaker(clock=clock, **kw), clock


def fail(b: CircuitBreaker, n: int = 1) -> None:
    for _ in range(n):
        b.before_call()
        b.record_failure(NetworkError("down"))


def test_starts_closed_and_admits_everything():
    b, _ = breaker()
    for _ in range(100):
        b.before_call()
    assert b.state == "closed"


def test_opens_after_threshold_consecutive_failures_and_rejects_with_cause():
    b, _ = breaker(failure_threshold=3)
    fail(b, 3)
    assert b.state == "open"
    with pytest.raises(CircuitOpenError) as info:
        b.before_call(method="GET", endpoint="GET /me", bot_id="bot-1")
    err = info.value
    assert isinstance(err.__cause__, NetworkError)  # the persistent failure is never hidden
    assert err.endpoint == "GET /me"
    assert err.bot_id == "bot-1"
    assert err.retry_in == pytest.approx(30.0)
    assert b.snapshot().rejected == 1


def test_a_success_resets_the_consecutive_count():
    b, _ = breaker(failure_threshold=3)
    fail(b, 2)
    b.before_call()
    b.record_success()
    fail(b, 2)
    assert b.state == "closed"


def test_half_open_after_recovery_timeout_then_closes_on_probe_success():
    b, clock = breaker(failure_threshold=1, recovery_timeout=10.0)
    fail(b)
    clock.advance(9.9)
    assert b.state == "open"
    clock.advance(0.2)
    assert b.state == "half_open"
    b.before_call()  # the probe
    b.record_success()
    assert b.state == "closed"
    assert b.snapshot().consecutive_failures == 0


def test_probe_failure_reopens_with_a_fresh_timer():
    b, clock = breaker(failure_threshold=1, recovery_timeout=10.0)
    fail(b)
    clock.advance(11.0)
    b.before_call()
    b.record_failure(NetworkError("still down"))
    assert b.state == "open"
    with pytest.raises(CircuitOpenError) as info:
        b.before_call()
    assert info.value.retry_in == pytest.approx(10.0)
    assert b.snapshot().times_opened == 2


def test_half_open_limits_concurrent_probes():
    b, clock = breaker(failure_threshold=1, recovery_timeout=5.0, half_open_max_calls=2)
    fail(b)
    clock.advance(6.0)
    b.before_call()
    b.before_call()
    with pytest.raises(CircuitOpenError):
        b.before_call()


def test_abandon_releases_a_probe_slot():
    b, clock = breaker(failure_threshold=1, recovery_timeout=5.0)
    fail(b)
    clock.advance(6.0)
    b.before_call()
    with pytest.raises(CircuitOpenError):
        b.before_call()
    b.abandon()
    b.before_call()
    b.abandon()
    b.abandon()  # extra abandons are harmless
    b.abandon()


def test_abandon_is_a_noop_when_closed():
    b, _ = breaker()
    b.abandon()
    assert b.state == "closed"


def test_reset_forces_closed():
    b, _ = breaker(failure_threshold=1)
    fail(b)
    b.reset()
    assert b.state == "closed"
    b.before_call()


def test_from_config():
    clock = FakeClock()
    b = CircuitBreaker.from_config(
        CircuitBreakerConfig(failure_threshold=2, recovery_timeout=7.0, half_open_max_calls=3),
        clock=clock,
    )
    fail(b, 2)
    clock.advance(7.0)
    for _ in range(3):
        b.before_call()
    with pytest.raises(CircuitOpenError):
        b.before_call()


def test_failure_reference_does_not_keep_the_traceback_alive():
    b, _ = breaker(failure_threshold=1)
    try:
        raise NetworkError("boom")
    except NetworkError as exc:
        b.before_call()
        b.record_failure(exc)
    with pytest.raises(CircuitOpenError) as info:
        b.before_call()
    assert info.value.__cause__.__traceback__ is None


def test_thread_safety_of_counters():
    b, _ = breaker(failure_threshold=10_000)
    barrier = threading.Barrier(8)

    def worker() -> None:
        barrier.wait()
        for _ in range(500):
            b.before_call()
            b.record_failure(None)

    threads = [threading.Thread(target=worker) for _ in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(10)
    assert b.snapshot().consecutive_failures == 4000


@pytest.mark.parametrize(
    "kwargs", [{"failure_threshold": 0}, {"half_open_max_calls": 0}, {"recovery_timeout": 0}]
)
def test_invalid_arguments(kwargs):
    with pytest.raises(ValueError, match="failure_threshold"):
        CircuitBreaker(**kwargs)


def test_open_error_without_a_recorded_exception_has_no_cause():
    b, _ = breaker(failure_threshold=1)
    b.before_call()
    b.record_failure(None)
    with pytest.raises(CircuitOpenError) as info:
        b.before_call()
    assert info.value.__cause__ is None


def test_failures_recorded_while_already_open_do_not_reopen_or_recount():
    b, _ = breaker(failure_threshold=1)
    fail(b)
    before = b.snapshot().times_opened
    b.record_failure(NetworkError("late failure from an in-flight request"))
    assert b.snapshot().times_opened == before
    assert b.state == "open"


def test_default_clock_is_the_system_clock():
    b = CircuitBreaker(failure_threshold=1, recovery_timeout=0.01)
    fail(b)
    import time

    time.sleep(0.03)
    assert b.state == "half_open"
