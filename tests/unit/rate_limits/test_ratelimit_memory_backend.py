"""MemoryBackend: token bucket, sliding window, cool-down, atomic reservations, refunds."""

from __future__ import annotations

import asyncio
import threading

import pytest
from rl_helpers import make_rule, req

from AnarchyBots.rate_limits import MemoryBackend, RateLimitBackend

NOW = 100.0


def waits(
    be: MemoryBackend, rule, n: int, *, key: str = "k", now: float = NOW, **kw
) -> list[float]:  # type: ignore[no-untyped-def]
    return [be.reserve_sync([req(key, rule)], now=now, **kw).wait for _ in range(n)]


def test_implements_protocol() -> None:
    assert isinstance(MemoryBackend(), RateLimitBackend)
    assert MemoryBackend().supports_sync is True


def test_burst_then_one_token_per_interval() -> None:
    be = MemoryBackend()
    assert waits(be, make_rule(burst=3, interval=1.0), 6) == [0, 0, 0, 1, 2, 3]


def test_reservations_queue_in_arrival_order() -> None:
    be = MemoryBackend()
    rule = make_rule(burst=1, interval=2.0)
    r = [be.reserve_sync([req("k", rule)], now=NOW) for _ in range(4)]
    assert [x.wait for x in r] == [0, 2, 4, 6]
    assert all(x.granted for x in r)


def test_tokens_refill_with_time_and_cap_at_burst() -> None:
    be = MemoryBackend()
    rule = make_rule(burst=3, interval=1.0)
    assert waits(be, rule, 3) == [0, 0, 0]
    # two tokens regained after 2 s
    assert waits(be, rule, 3, now=NOW + 2) == [0, 0, 1]
    # a very long idle period never yields more than `burst`
    assert waits(be, rule, 4, now=NOW + 10_000) == [0, 0, 0, 1]


def test_waits_are_relative_to_now_not_absolute() -> None:
    be = MemoryBackend()
    rule = make_rule(burst=1, interval=10.0)
    assert be.reserve_sync([req("k", rule)], now=1_000_000.0).wait == 0
    assert be.reserve_sync([req("k", rule)], now=1_000_004.0).wait == 6.0


def test_window_cap_limits_requests_inside_any_window() -> None:
    be = MemoryBackend()
    rule = make_rule(burst=100, interval=0.001, cap=3, window=10.0)
    assert waits(be, rule, 7) == [0, 0, 0, 10, 10, 10, 20]


def test_window_is_sliding_not_fixed() -> None:
    be = MemoryBackend()
    rule = make_rule(burst=100, interval=0.001, cap=3, window=10.0)
    for t in (0.0, 5.0, 6.0):  # three entries at 0, 5, 6
        assert be.reserve_sync([req("k", rule)], now=t).wait == 0
    # at t=6 the oldest entry (0) leaves the window at t=10
    assert be.reserve_sync([req("k", rule)], now=6.0).wait == 4.0
    # next one needs the entry at 5 to expire (t=15)
    assert be.reserve_sync([req("k", rule)], now=6.0).wait == 9.0


def test_window_cap_and_burst_combine() -> None:
    be = MemoryBackend()
    rule = make_rule(burst=2, interval=1.0, cap=3, window=100.0)
    # burst serves two, the third needs a token (1 s), the fourth is held by the window (100 s)
    assert waits(be, rule, 4) == [0, 0, 1, 100]


def test_cost_greater_than_one() -> None:
    be = MemoryBackend()
    rule = make_rule(burst=3, interval=1.0)
    assert be.reserve_sync([req("k", rule, 2)], now=NOW).wait == 0
    assert be.reserve_sync([req("k", rule, 2)], now=NOW).wait == 1.0
    snap = be.inspect("k")
    assert snap is not None
    assert len(snap["window"]) == 4


@pytest.mark.parametrize("cost", [0, -1, 4])
def test_invalid_cost_rejected(cost: int) -> None:
    be = MemoryBackend()
    with pytest.raises(ValueError, match="cost"):
        be.reserve_sync([req("k", make_rule(burst=3), cost)], now=NOW)


def test_duplicate_keys_rejected() -> None:
    be = MemoryBackend()
    rule = make_rule()
    with pytest.raises(ValueError, match="duplicate"):
        be.reserve_sync([req("k", rule), req("k", rule)], now=NOW)


def test_min_wait_is_a_lower_bound_and_later_requests_queue_behind() -> None:
    be = MemoryBackend()
    rule = make_rule(burst=3)
    assert be.reserve_sync([req("k", rule)], now=NOW, min_wait=7.0).wait == 7.0
    # the next caller cannot overtake the reservation that was made first
    assert be.reserve_sync([req("k", rule)], now=NOW).wait == 7.0


def test_penalty_blocks_then_restarts_nearly_empty() -> None:
    be = MemoryBackend()
    rule = make_rule(burst=3, interval=1.0)
    be.penalize_sync("k", rule, duration=5.0, now=NOW)
    # frozen for 5 s; afterwards only one token, then one per interval (no burst after a 429)
    assert waits(be, rule, 3) == [5, 6, 7]


def test_penalty_on_used_bucket_keeps_longer_future_reservation() -> None:
    be = MemoryBackend()
    rule = make_rule(burst=1, interval=10.0)
    assert waits(be, rule, 3) == [0, 10, 20]  # ts is now 120
    be.penalize_sync("k", rule, duration=5.0, now=NOW)  # shorter than what is already queued
    assert be.reserve_sync([req("k", rule)], now=NOW).wait == 30.0


def test_penalty_never_shortens() -> None:
    be = MemoryBackend()
    rule = make_rule()
    be.penalize_sync("k", rule, duration=50.0, now=NOW)
    be.penalize_sync("k", rule, duration=5.0, now=NOW)
    assert be.reserve_sync([req("k", rule)], now=NOW).wait == 50.0


def test_multi_bucket_reservation_waits_for_the_slowest_bucket_and_charges_all_at_that_time() -> (
    None
):
    be = MemoryBackend()
    a = make_rule("a", burst=1, interval=10.0)
    b = make_rule("b", burst=5, interval=1.0)
    first = be.reserve_sync([req("A", a), req("B", b)], now=NOW)
    second = be.reserve_sync([req("A", a), req("B", b)], now=NOW)
    assert (first.wait, second.wait) == (0.0, 10.0)
    snap_b = be.inspect("B")
    assert snap_b is not None
    assert snap_b["ts"] == NOW + 10
    assert snap_b["tokens"] == 4.0  # 5 -1 (t=100), +10 refill capped at 5, -1 (t=110)
    assert len(second.grants) == 2
    assert {g.key for g in second.grants} == {"A", "B"}
    assert all(g.scheduled_at == NOW + 10 for g in second.grants)


def test_refused_reservation_commits_nothing_in_any_bucket() -> None:
    be = MemoryBackend()
    a = make_rule("a", burst=1, interval=10.0)
    b = make_rule("b", burst=5, interval=1.0)
    be.reserve_sync([req("A", a), req("B", b)], now=NOW)
    before = (be.inspect("A"), be.inspect("B"))
    refused = be.reserve_sync([req("A", a), req("B", b), req("C", b)], now=NOW, max_wait=5.0)
    assert refused.granted is False
    assert refused.wait == 10.0
    assert refused.grants == ()
    assert (be.inspect("A"), be.inspect("B")) == before
    assert be.inspect("C") is None  # a refused request does not even create buckets
    # and the next successful call sees exactly the same queue as if the refusal never happened
    assert be.reserve_sync([req("A", a), req("B", b)], now=NOW).wait == 10.0


def test_max_wait_zero_allows_immediate_and_refuses_waiting() -> None:
    be = MemoryBackend()
    rule = make_rule(burst=1, interval=1.0)
    assert be.reserve_sync([req("k", rule)], now=NOW, max_wait=0.0).granted
    refused = be.reserve_sync([req("k", rule)], now=NOW, max_wait=0.0)
    assert not refused.granted
    assert refused.wait == 1.0


def test_release_gives_the_slot_back() -> None:
    be = MemoryBackend()
    rule = make_rule(burst=1, interval=10.0)
    be.reserve_sync([req("k", rule)], now=NOW)
    second = be.reserve_sync([req("k", rule)], now=NOW)
    assert second.wait == 10.0
    be.release_sync(second.grants)
    # same slot is available again (without the release this would be 20)
    assert be.reserve_sync([req("k", rule)], now=NOW).wait == 10.0


def test_release_is_bounded_by_burst_and_ignores_unknown_buckets() -> None:
    be = MemoryBackend()
    rule = make_rule(burst=2, interval=1.0)
    res = be.reserve_sync([req("k", rule)], now=NOW)
    be.release_sync(res.grants)
    be.release_sync(res.grants)  # second release finds no entry: no double refund
    snap = be.inspect("k")
    assert snap is not None
    assert snap["tokens"] <= 2.0
    assert snap["window"] == ()
    be.release_sync(res.grants[0:0])
    other = be.reserve_sync([req("other", rule)], now=NOW)
    be.release_sync(other.grants)
    be.release_sync(other.grants)
    assert waits(be, rule, 3, key="fresh") == [0, 0, 1]


def test_release_multi_bucket_returns_every_bucket() -> None:
    be = MemoryBackend()
    a = make_rule("a", burst=1, interval=10.0)
    b = make_rule("b", burst=1, interval=10.0)
    r1 = be.reserve_sync([req("A", a), req("B", b)], now=NOW)
    be.release_sync(r1.grants)
    assert be.reserve_sync([req("A", a), req("B", b)], now=NOW).wait == 0.0


def test_unknown_inspect_is_none_and_len_counts_buckets() -> None:
    be = MemoryBackend()
    assert be.inspect("nope") is None
    assert len(be) == 0
    be.reserve_sync([req("k", make_rule())], now=NOW)
    assert len(be) == 1
    assert be.stats_sync() == {"backend": "memory", "buckets": 1}


def test_idle_buckets_are_swept_when_above_the_soft_bound() -> None:
    be = MemoryBackend(max_buckets=5, sweep_interval=1_000.0)
    rule = make_rule(burst=3, interval=1.0, window=5.0)
    for i in range(10):
        be.reserve_sync([req(f"k{i}", rule)], now=0.0)
    assert len(be) == 10
    # everything has refilled by t=10 -> all buckets are indistinguishable from fresh ones
    be.reserve_sync([req("fresh", rule)], now=10.0)
    assert len(be) == 1


def test_buckets_with_live_window_entries_are_not_swept() -> None:
    be = MemoryBackend(max_buckets=0, sweep_interval=1_000.0)
    rule = make_rule(burst=3, interval=1.0, cap=5, window=1_000.0)
    be.reserve_sync([req("counted", rule)], now=0.0)
    be.reserve_sync(
        [req("other", rule)], now=500.0
    )  # tokens long refilled, but the window still counts
    assert be.inspect("counted") is not None


def test_busy_buckets_survive_a_sweep() -> None:
    be = MemoryBackend(max_buckets=0, sweep_interval=1_000.0)
    rule = make_rule(burst=1, interval=100.0)
    for _ in range(3):
        be.reserve_sync([req("busy", rule)], now=0.0)  # queued until t=200
    be.penalize_sync("cooling", rule, duration=500.0, now=0.0)
    be.reserve_sync([req("other", rule)], now=1.0)
    assert be.inspect("busy") is not None
    assert be.inspect("cooling") is not None


def test_periodic_sweep_even_below_the_bound() -> None:
    be = MemoryBackend(max_buckets=1_000, sweep_interval=60.0)
    rule = make_rule(burst=3, interval=1.0, window=5.0)
    be.reserve_sync([req("old", rule)], now=0.0)
    be.reserve_sync([req("new", rule)], now=61.0)
    assert be.inspect("old") is None
    assert be.inspect("new") is not None


def test_long_window_log_is_pruned_and_compacted() -> None:
    be = MemoryBackend()
    rule = make_rule(burst=1_000_000, interval=0.001, cap=10_000, window=10.0)
    for i in range(600):
        assert be.reserve_sync([req("k", rule)], now=i * 0.1).wait == 0.0
    snap = be.inspect("k")
    assert snap is not None
    assert 99 <= len(snap["window"]) <= 101  # only the last ~10 s are kept
    assert all(t > 59.9 - 10.0 - 1e-6 for t in snap["window"])


def test_thread_safety_exactly_burst_immediate_reservations() -> None:
    be = MemoryBackend()
    rule = make_rule(burst=50, interval=1e6, cap=10_000, window=1e9)
    out: list[float] = []
    out_lock = threading.Lock()
    barrier = threading.Barrier(8)

    def worker() -> None:
        barrier.wait()
        mine = [be.reserve_sync([req("k", rule)], now=NOW).wait for _ in range(25)]
        with out_lock:
            out.extend(mine)

    threads = [threading.Thread(target=worker) for _ in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    out.sort()
    assert out[:50] == [0.0] * 50
    assert out[50:] == [1e6 * k for k in range(1, 151)]  # every other slot is distinct and in order


async def test_async_api_is_equivalent_and_atomic_under_gather() -> None:
    be = MemoryBackend()
    rule = make_rule(burst=10, interval=1e6, cap=1000, window=1e9)
    results = await asyncio.gather(*(be.reserve([req("k", rule)], now=NOW) for _ in range(30)))
    ws = sorted(r.wait for r in results)
    assert ws[:10] == [0.0] * 10
    assert ws[10:] == [1e6 * k for k in range(1, 21)]
    await be.release(results[-1].grants)
    await be.penalize("p", rule, duration=3.0, now=NOW)
    assert (await be.reserve([req("p", rule)], now=NOW)).wait == 3.0
    assert (await be.stats())["backend"] == "memory"
    await be.aclose()
    assert len(be) == 0


def test_rule_override_between_calls_is_respected() -> None:
    be = MemoryBackend()
    slow = make_rule(burst=1, interval=10.0)
    fast = make_rule(burst=5, interval=1.0)
    assert be.reserve_sync([req("k", slow)], now=NOW).wait == 0
    # the bucket adopts the rule passed with the request (config changed at runtime)
    assert be.reserve_sync([req("k", fast)], now=NOW).wait == 1.0
