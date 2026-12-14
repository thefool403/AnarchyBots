"""In-memory and store-backed de-duplication."""

# ruff: noqa: PT018

from __future__ import annotations

import threading
from typing import Any

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from AnarchyBots.events import Deduplicator, EventDeduplicator, StoreDeduplicator
from AnarchyBots.storage import MemoryStorage
from AnarchyBots.testing.clock import FakeClock

BOT_A = "6f1c2b9e-3d4a-4e5f-8a7b-1c2d3e4f5a6b"
BOT_B = "11111111-2222-4333-8444-555555555555"


def test_first_sighting_is_not_a_duplicate_second_is() -> None:
    d = EventDeduplicator()
    assert d.check_and_mark("e1") is False
    assert d.check_and_mark("e1") is True
    assert d.check_and_mark("e2") is False
    assert len(d) == 2
    assert "e1" in d
    assert "nope" not in d
    assert 5 not in d


async def test_async_protocol_view_and_forget() -> None:
    d = EventDeduplicator()
    assert isinstance(d, Deduplicator)
    assert await d.is_duplicate("e1") is False
    assert await d.is_duplicate("e1") is True
    await d.forget("e1")
    assert await d.is_duplicate("e1") is False  # forgotten -> processed again
    d.forget_sync("never-seen")  # no-op


@pytest.mark.parametrize("bad", ["", "x" * 257])
def test_unusable_ids_are_never_marked(bad: str) -> None:
    d = EventDeduplicator()
    assert d.check_and_mark(bad) is False
    assert d.check_and_mark(bad) is False  # still not a duplicate: id-less events must not collapse
    assert len(d) == 0


def test_entries_expire_after_the_ttl() -> None:
    clock = FakeClock()
    d = EventDeduplicator(capacity=10, ttl=100.0, clock=clock)
    assert d.check_and_mark("e1") is False
    clock.advance(99.9)
    assert d.check_and_mark("e1") is True
    clock.advance(0.2)
    assert len(d) == 0
    assert d.check_and_mark("e1") is False  # expired: seen as new


def test_ttl_counts_from_first_sighting_not_from_the_last_duplicate() -> None:
    clock = FakeClock()
    d = EventDeduplicator(capacity=10, ttl=100.0, clock=clock)
    d.check_and_mark("e1")
    clock.advance(60)
    assert d.check_and_mark("e1") is True  # a duplicate must not extend the memory
    clock.advance(60)
    assert d.check_and_mark("e1") is False


def test_capacity_evicts_the_oldest_entries() -> None:
    d = EventDeduplicator(capacity=3, ttl=1000.0, clock=FakeClock())
    for i in range(5):
        assert d.check_and_mark(f"e{i}") is False
    assert len(d) == 3
    assert d.evictions == 2
    assert d.check_and_mark("e4") is True and d.check_and_mark("e2") is True
    assert d.check_and_mark("e0") is False  # evicted -> looks new again (documented trade-off)


def test_clear_and_validation() -> None:
    d = EventDeduplicator()
    d.check_and_mark("e1")
    d.clear()
    assert len(d) == 0
    with pytest.raises(ValueError, match="capacity"):
        EventDeduplicator(capacity=0)
    with pytest.raises(ValueError, match="ttl"):
        EventDeduplicator(ttl=0)
    assert d.capacity == 10_000


def test_concurrent_checks_yield_exactly_one_first_sighting_per_id() -> None:
    d = EventDeduplicator(capacity=10_000)
    ids = [f"e{i}" for i in range(200)]
    firsts: list[str] = []
    lock = threading.Lock()
    barrier = threading.Barrier(8)

    def worker() -> None:
        barrier.wait()
        local = [i for i in ids if not d.check_and_mark(i)]
        with lock:
            firsts.extend(local)

    threads = [threading.Thread(target=worker) for _ in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert sorted(firsts) == sorted(ids)  # every id was "new" for exactly one thread


@settings(max_examples=100, deadline=None)
@given(
    st.lists(st.text(alphabet="abcde", min_size=1, max_size=2), max_size=60),
    st.integers(min_value=1, max_value=8),
)
def test_dedup_invariants(ids: list[str], capacity: int) -> None:
    d = EventDeduplicator(capacity=capacity, ttl=1e9, clock=FakeClock())
    seen_recent: list[str] = []
    for event_id in ids:
        was_duplicate = d.check_and_mark(event_id)
        # a duplicate can only be reported for an id that is genuinely remembered
        if was_duplicate:
            assert event_id in seen_recent
        elif event_id in seen_recent:
            seen_recent.remove(event_id)  # it was evicted earlier: counts as new again
        if not was_duplicate:
            seen_recent.append(event_id)
            seen_recent = seen_recent[-capacity:]
        assert len(d) <= capacity
        assert event_id in d


# ---------------------------------------------------------------------- store-backed
async def test_store_deduplicator_uses_the_durable_store_per_bot() -> None:
    storage = MemoryStorage()
    a = StoreDeduplicator(storage.dedup, BOT_A)
    b = StoreDeduplicator(storage.dedup, BOT_B)
    assert isinstance(a, Deduplicator)
    assert await a.is_duplicate("e1") is False
    assert await a.is_duplicate("e1") is True
    assert await b.is_duplicate("e1") is False  # a different bot never sees bot A's marks
    await a.forget("e1")
    assert await a.is_duplicate("e1") is False
    await a.forget("")  # no-op
    assert await a.is_duplicate("") is False
    assert await a.is_duplicate("x" * 300) is False


async def test_store_deduplicator_survives_a_new_instance() -> None:
    storage = MemoryStorage()
    assert await StoreDeduplicator(storage.dedup, BOT_A).is_duplicate("e1") is False
    assert await StoreDeduplicator(storage.dedup, BOT_A, ttl=30.0).is_duplicate("e1") is True


def test_module_exports_are_importable() -> None:
    import AnarchyBots.events.dedup as mod

    for name in mod.__all__:
        assert hasattr(mod, name)
    assert mod.DEFAULT_DEDUP_CAPACITY == 10_000
    assert mod.DEFAULT_DEDUP_TTL == 86_400.0


def _unused(_: Any) -> None:  # pragma: no cover
    return None
