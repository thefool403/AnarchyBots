"""IdempotencyTracker: key reuse rules, lifetime and bounds."""

from __future__ import annotations

import threading

import pytest

from AnarchyBots.exceptions import ValidationError
from AnarchyBots.retry import IdempotencyTracker, request_digest
from AnarchyBots.testing.clock import FakeClock

D1 = request_digest("POST", "/threads/1/messages?", b'{"content":"a"}')
D2 = request_digest("POST", "/threads/1/messages?", b'{"content":"b"}')


def test_digest_binds_method_path_and_exact_body():
    base = request_digest("POST", "/p", b"x")
    assert base == request_digest("POST", "/p", b"x")
    assert base != request_digest("PUT", "/p", b"x")
    assert base != request_digest("POST", "/q", b"x")
    assert base != request_digest("POST", "/p", b"y")
    assert request_digest("GET", "/p", None) == request_digest("GET", "/p", b"")


def test_new_key_has_age_zero_and_reuse_reports_age():
    clock = FakeClock()
    t = IdempotencyTracker(clock=clock)
    assert t.register("1", "k", D1) == 0.0
    clock.advance(12.5)
    assert t.register("1", "k", D1) == pytest.approx(12.5)
    assert t.age("1", "k") == pytest.approx(12.5)
    assert len(t) == 1


def test_same_key_with_a_different_payload_is_rejected_inside_the_window():
    t = IdempotencyTracker(clock=FakeClock())
    t.register("1", "k", D1)
    with pytest.raises(ValidationError, match="different request") as info:
        t.register("1", "k", D2)
    assert info.value.field == "idempotency_key"


def test_keys_are_scoped_per_chat():
    t = IdempotencyTracker(clock=FakeClock())
    t.register("1", "k", D1)
    assert t.register("2", "k", D2) == 0.0  # upstream scopes keys per chat
    assert t.register(None, "k", D2) == 0.0
    assert len(t) == 3


def test_key_expires_after_ttl_and_can_then_be_reused():
    clock = FakeClock()
    t = IdempotencyTracker(clock=clock)
    t.register("1", "k", D1)
    clock.advance(599.0)
    assert t.age("1", "k") == pytest.approx(599.0)
    clock.advance(1.0)
    assert t.age("1", "k") is None
    assert t.register("1", "k", D2) == 0.0  # the server forgot it too: a fresh send
    assert t.ttl == 600.0


def test_capacity_evicts_the_oldest_first():
    clock = FakeClock()
    t = IdempotencyTracker(max_entries=3, clock=clock)
    for i in range(5):
        t.register("1", f"k{i}", D1)
        clock.advance(1.0)
    assert len(t) == 3
    assert t.age("1", "k0") is None
    assert t.age("1", "k1") is None
    assert t.age("1", "k4") is not None


def test_forget_and_clear():
    t = IdempotencyTracker(clock=FakeClock())
    t.register("1", "a", D1)
    t.register("1", "b", D1)
    t.forget("1", "a")
    t.forget("1", "missing")
    assert len(t) == 1
    t.clear()
    assert len(t) == 0


def test_instances_do_not_share_state():
    a = IdempotencyTracker(clock=FakeClock())
    b = IdempotencyTracker(clock=FakeClock())
    a.register("1", "k", D1)
    assert len(b) == 0
    assert b.register("1", "k", D2) == 0.0


def test_concurrent_registration_is_consistent():
    t = IdempotencyTracker()
    errors: list[BaseException] = []

    def worker() -> None:
        try:
            for i in range(200):
                t.register("1", f"k{i % 20}", D1)
        except BaseException as exc:
            errors.append(exc)

    threads = [threading.Thread(target=worker) for _ in range(8)]
    for th in threads:
        th.start()
    for th in threads:
        th.join(10)
    assert not errors
    assert len(t) == 20


@pytest.mark.parametrize("kwargs", [{"ttl": 0}, {"ttl": -1}, {"max_entries": 0}])
def test_invalid_arguments(kwargs):
    with pytest.raises(ValueError, match="ttl"):
        IdempotencyTracker(**kwargs)
