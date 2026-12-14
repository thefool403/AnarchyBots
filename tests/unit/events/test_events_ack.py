"""Acknowledgement tracking: the highest contiguous safe cursor."""

from __future__ import annotations

import random

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from AnarchyBots.events import AckTracker


def test_empty_tracker() -> None:
    t = AckTracker()
    assert t.safe_cursor is None
    assert t.take_advanced() is None
    assert t.pending_batches == 0
    assert t.pending_events == 0


def test_batch_advances_only_when_every_event_is_done() -> None:
    t = AckTracker()
    h = t.open("10", 3)
    assert t.safe_cursor is None
    h[0].done()
    h[1].done()
    assert t.safe_cursor is None
    assert t.pending_events == 1
    h[2].done()
    assert t.safe_cursor == "10"
    assert t.pending_batches == 0


def test_empty_page_advances_immediately_if_nothing_older_is_pending() -> None:
    t = AckTracker()
    assert t.open("5", 0) == []
    assert t.safe_cursor == "5"


def test_a_newer_batch_never_overtakes_an_older_unfinished_one() -> None:
    t = AckTracker()
    old = t.open("10", 1)
    new = t.open("20", 1)
    new[0].done()
    assert t.safe_cursor is None  # page 20 is done but page 10 is not
    old[0].done()
    assert t.safe_cursor == "20"


def test_empty_page_behind_unfinished_page_waits() -> None:
    t = AckTracker()
    h = t.open("10", 1)
    t.open("11", 0)
    assert t.safe_cursor is None
    h[0].done()
    assert t.safe_cursor == "11"


def test_done_is_idempotent() -> None:
    t = AckTracker()
    h = t.open("10", 2)
    h[0].done()
    h[0].done()
    h[0].done()
    assert t.safe_cursor is None  # one event still pending: double-done must not count twice
    assert h[0].state == "done"
    h[1].done()
    assert t.safe_cursor == "10"


def test_hold_blocks_the_cursor_until_released() -> None:
    t = AckTracker()
    h = t.open("10", 2)
    nxt = t.open("20", 1)
    h[0].done()
    h[1].hold()
    assert h[1].state == "held"
    nxt[0].done()
    assert t.safe_cursor is None
    assert t.pending_events == 1
    h[1].hold()  # idempotent
    h[1].done()  # a later success releases it
    assert t.safe_cursor == "20"


def test_done_is_terminal() -> None:
    t = AckTracker()
    h = t.open("10", 1)
    h[0].done()
    h[0].hold()  # too late: ignored
    assert h[0].state == "done"
    assert t.safe_cursor == "10"


def test_take_advanced_reports_each_move_once() -> None:
    t = AckTracker()
    t.open("1", 0)
    assert t.take_advanced() == "1"
    assert t.take_advanced() is None
    t.open("2", 0)
    t.open("3", 0)
    assert t.take_advanced() == "3"


def test_on_advance_callback() -> None:
    moves: list[str] = []
    t = AckTracker(on_advance=moves.append)
    h = t.open("10", 1)
    assert moves == []
    h[0].done()
    t.open("11", 0)
    assert moves == ["10", "11"]


def test_same_cursor_twice_does_not_notify_again() -> None:
    moves: list[str] = []
    t = AckTracker(on_advance=moves.append)
    t.open("7", 0)
    t.open("7", 0)  # an empty poll that returned the same cursor
    assert moves == ["7"]


def test_negative_count_is_rejected() -> None:
    with pytest.raises(ValueError, match="count"):
        AckTracker().open("1", -1)


@settings(max_examples=150, deadline=None)
@given(
    sizes=st.lists(st.integers(min_value=0, max_value=4), min_size=1, max_size=8),
    seed=st.integers(min_value=0, max_value=10_000),
)
def test_safe_cursor_is_always_the_longest_fully_resolved_prefix(
    sizes: list[int], seed: int
) -> None:
    """Whatever order events finish in, the cursor is the newest page with a complete prefix."""
    tracker = AckTracker()
    pages = [(f"c{i}", tracker.open(f"c{i}", n)) for i, n in enumerate(sizes)]
    flat = [(i, h) for i, (_, handles) in enumerate(pages) for h in handles]
    random.Random(seed).shuffle(flat)
    resolved = [0] * len(sizes)
    for page_index, handle in flat:
        handle.done()
        resolved[page_index] += 1
        expected: str | None = None
        for i, n in enumerate(sizes):
            if resolved[i] == n:
                expected = f"c{i}"
            else:
                break
        assert tracker.safe_cursor == expected
    assert tracker.safe_cursor == f"c{len(sizes) - 1}"
    assert tracker.pending_batches == 0
