"""Hypothesis tests: dedup TTL/capacity invariants and queue at-least-once accounting."""

from __future__ import annotations

from hypothesis import given, settings
from hypothesis import strategies as st
from hypothesis.stateful import RuleBasedStateMachine, invariant, rule

from AnarchyBots.storage import MemoryStorage, QueueFullError
from AnarchyBots.storage.memory import MemoryDedupStore
from AnarchyBots.testing.clock import FakeClock

BOT = "6f1c2b9e-3d4a-4e5f-8a7b-1c2d3e4f5a6b"
event_ids = st.sampled_from([f"e{i}" for i in range(12)])


class DedupMachine(RuleBasedStateMachine):
    """Compares MemoryDedupStore with a trivially-correct reference model (no eviction case)."""

    def __init__(self) -> None:
        super().__init__()
        self.clock = FakeClock()
        self.ttl = 10.0
        self.store = MemoryDedupStore(clock=self.clock, ttl=self.ttl, capacity=1000)
        self.model: dict[str, float] = {}  # event id -> expiry

    @rule(event_id=event_ids)
    def seen(self, event_id: str) -> None:
        now = self.clock.monotonic()
        expected_dup = event_id in self.model and self.model[event_id] > now
        got = self.store.seen_sync(BOT, event_id)
        assert got is expected_dup
        if not expected_dup:
            self.model[event_id] = now + self.ttl

    @rule(event_id=event_ids)
    def forget(self, event_id: str) -> None:
        self.store.forget_sync(BOT, event_id)
        self.model.pop(event_id, None)

    @rule(dt=st.floats(min_value=0, max_value=6))
    def tick(self, dt: float) -> None:
        self.clock.advance(dt)

    @invariant()
    def count_matches_model(self) -> None:
        now = self.clock.monotonic()
        live = {k for k, exp in self.model.items() if exp > now}
        assert self.store.count_sync(BOT) == len(live)


TestDedupMachine = DedupMachine.TestCase
TestDedupMachine.settings = settings(max_examples=40, stateful_step_count=40, deadline=None)


@settings(max_examples=60, deadline=None)
@given(
    capacity=st.integers(min_value=1, max_value=20),
    ids=st.lists(st.integers(min_value=0, max_value=60), max_size=120),
)
def test_property_dedup_never_exceeds_capacity_and_keeps_newest(
    capacity: int, ids: list[int]
) -> None:
    store = MemoryDedupStore(clock=FakeClock(), ttl=1000.0, capacity=capacity)
    for i in ids:
        store.seen_sync(BOT, f"e{i}")
        assert store.count_sync(BOT) <= capacity
    # the id handled last (new or duplicate) is always remembered afterwards
    if ids:
        assert store.seen_sync(BOT, f"e{ids[-1]}") is True


@settings(max_examples=60, deadline=None)
@given(ttl=st.floats(min_value=0.001, max_value=100), dt=st.floats(min_value=0, max_value=200))
def test_property_dedup_entry_lives_exactly_until_ttl(ttl: float, dt: float) -> None:
    clock = FakeClock()
    store = MemoryDedupStore(clock=clock, ttl=ttl, capacity=10)
    assert store.seen_sync(BOT, "e") is False
    clock.advance(dt)
    expected_dup = ttl > dt  # expires at mark + ttl (exclusive)
    assert store.seen_sync(BOT, "e") is expected_dup


@settings(max_examples=50, deadline=None)
@given(
    ops=st.lists(
        st.one_of(
            st.tuples(st.just("put"), st.integers(0, 5)),
            st.tuples(st.just("get"), st.integers(1, 4)),
            st.tuples(st.just("ack_last"), st.just(0)),
            st.tuples(st.just("tick"), st.integers(0, 40)),
        ),
        max_size=60,
    )
)
def test_property_queue_never_loses_or_duplicates_acked_items(ops: list[tuple[str, int]]) -> None:
    """Every put item is delivered at least once until acked; acked items never come back."""
    clock = FakeClock()
    storage = MemoryStorage(clock=clock, queue_max_items=8, queue_retention=10_000)
    q = storage.queue
    stored: dict[str, bytes] = {}  # receipt -> payload (what we expect to still be queued)
    last_batch: list[str] = []
    counter = 0
    try:
        for op, arg in ops:
            if op == "put":
                counter += 1
                payload = f'{{"n":{counter}}}'.encode()
                try:
                    receipt = q.put_sync(BOT, payload)
                except QueueFullError:
                    assert len(stored) >= 8
                else:
                    stored[receipt] = payload
            elif op == "get":
                batch = q.get_sync(BOT, limit=arg, visibility_timeout=15)
                last_batch = [i.receipt for i in batch]
                for item in batch:
                    assert stored[item.receipt] == item.payload  # nothing invented
                assert len(set(last_batch)) == len(last_batch)
            elif op == "ack_last":
                removed = q.ack_sync(BOT, last_batch)
                assert removed == sum(1 for r in last_batch if r in stored)
                for r in last_batch:
                    stored.pop(r, None)
                last_batch = []
            else:
                clock.advance(arg)
            assert q.size_sync(BOT) == len(stored)
        # drain: everything still stored must come out, and only that
        clock.advance(1000)
        drained = {i.receipt for i in q.get_sync(BOT, limit=1000, visibility_timeout=15)}
        assert drained == set(stored)
    finally:
        storage.close()
