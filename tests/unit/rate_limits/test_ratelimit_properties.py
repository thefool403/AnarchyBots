"""Property-based tests of the reservation algorithm (MemoryBackend, deterministic virtual time)."""

from __future__ import annotations

from itertools import pairwise

from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st
from rl_helpers import make_rule, req

from AnarchyBots.rate_limits import MemoryBackend, RateLimitRule

SETTINGS = settings(
    max_examples=200,
    deadline=None,
    suppress_health_check=[HealthCheck.too_slow],
)

# exact binary fractions: float arithmetic is exact, so the properties can be checked strictly
INTERVALS = st.sampled_from([0.25, 0.5, 1.0, 2.0])
WINDOWS = st.sampled_from([2.0, 5.0, 10.0])
GAPS = st.lists(st.sampled_from([0.0, 0.0, 0.25, 0.5, 1.0, 3.0, 20.0]), min_size=1, max_size=60)
EPS = 1e-6
PROBE = (
    1e-3  # how much earlier than the granted instant a request would have to go to be 'too early'
)


def violates(fires: list[float], rule: RateLimitRule) -> bool:
    """True if a schedule of send times breaks the token bucket or the window cap."""
    n = len(fires)
    for i in range(n):
        for j in range(i, n):  # any span [f_i, f_j] holds at most burst + elapsed * rate requests
            if (j - i + 1) > rule.burst + (fires[j] - fires[i]) / rule.refill_interval + EPS:
                return True
    # any cap+1 consecutive requests must span at least one full window
    return any(
        fires[i + rule.window_cap] - fires[i] < rule.window_seconds - EPS
        for i in range(n - rule.window_cap)
    )


@st.composite
def rules(draw: st.DrawFn) -> RateLimitRule:
    return make_rule(
        burst=draw(st.integers(1, 6)),
        interval=draw(INTERVALS),
        cap=draw(st.integers(1, 12)),
        window=draw(WINDOWS),
    )


def live_state(be: MemoryBackend, key: str, rule: RateLimitRule, now: float) -> object:
    """Bucket state without window entries that already expired (pruning them is not a change)."""
    snap = be.inspect(key)
    if snap is None:
        return None
    live = tuple(e for e in snap["window"] if e + rule.window_seconds > now)
    return (snap["tokens"], snap["ts"], snap["penalty_until"], live)


def run(
    be: MemoryBackend, rule: RateLimitRule, gaps: list[float]
) -> tuple[list[float], list[float]]:
    now = 0.0
    arrivals: list[float] = []
    fires: list[float] = []
    for g in gaps:
        now += g
        res = be.reserve_sync([req("k", rule)], now=now)
        assert res.granted
        assert res.wait >= 0.0
        arrivals.append(now)
        fires.append(now + res.wait)
    return arrivals, fires


@SETTINGS
@given(rule=rules(), gaps=GAPS)
def test_schedule_never_exceeds_burst_refill_or_window_cap(
    rule: RateLimitRule, gaps: list[float]
) -> None:
    _, fires = run(MemoryBackend(), rule, gaps)
    assert not violates(fires, rule)


@SETTINGS
@given(rule=rules(), gaps=GAPS)
def test_requests_are_served_in_arrival_order_and_never_early(
    rule: RateLimitRule, gaps: list[float]
) -> None:
    arrivals, fires = run(MemoryBackend(), rule, gaps)
    assert all(f >= a for a, f in zip(arrivals, fires, strict=True))
    assert all(b >= a for a, b in pairwise(fires))


@SETTINGS
@given(rule=rules(), gaps=GAPS)
def test_no_over_throttling_each_request_goes_at_the_earliest_allowed_instant(
    rule: RateLimitRule, gaps: list[float]
) -> None:
    arrivals, fires = run(MemoryBackend(), rule, gaps)
    for j, (a, f) in enumerate(zip(arrivals, fires, strict=True)):
        lower = max(a, fires[j - 1]) if j else a
        if f > lower + PROBE:  # it had to wait: going any earlier would break a limit
            assert violates([*fires[:j], f - PROBE], rule)


@SETTINGS
@given(rule=rules(), gaps=GAPS)
def test_refused_probes_never_change_what_other_callers_get(
    rule: RateLimitRule, gaps: list[float]
) -> None:
    """A refused fail-fast probe (``max_wait=0``) leaves no trace; a granted one is a charge."""
    probed = MemoryBackend()
    twin = MemoryBackend()  # sees only the operations that really happened
    now = 0.0
    for g in gaps:
        now += g
        probe = probed.reserve_sync([req("k", rule)], now=now, max_wait=0.0)
        if probe.granted:
            twin.reserve_sync([req("k", rule)], now=now)
        real_a = probed.reserve_sync([req("k", rule)], now=now).wait
        real_b = twin.reserve_sync([req("k", rule)], now=now).wait
        assert real_a == real_b


@SETTINGS
@given(rule=rules(), gaps=GAPS, data=st.data())
def test_releasing_everything_leaves_no_trace(
    rule: RateLimitRule, gaps: list[float], data: st.DataObject
) -> None:
    be = MemoryBackend()
    grants = []
    now = 0.0
    for g in gaps:
        now += g
        grants.append(be.reserve_sync([req("k", rule)], now=now).grants)
    order = data.draw(st.permutations(range(len(grants))))
    for i in order:
        be.release_sync(grants[i])
    snap = be.inspect("k")
    assert snap is not None
    assert snap["window"] == ()
    assert snap["tokens"] <= rule.burst
    # after the horizon of the abandoned queue the bucket behaves exactly like a fresh one
    horizon = snap["ts"] + 1_000.0
    fresh = MemoryBackend()
    for _ in range(rule.burst + rule.window_cap + 2):
        a = be.reserve_sync([req("k", rule)], now=horizon).wait
        b = fresh.reserve_sync([req("k", rule)], now=horizon).wait
        assert a == b


@SETTINGS
@given(rule=rules(), gaps=GAPS, data=st.data())
def test_partial_release_never_over_credits(
    rule: RateLimitRule, gaps: list[float], data: st.DataObject
) -> None:
    be = MemoryBackend()
    now = 0.0
    kept: list[float] = []
    for g in gaps:
        now += g
        res = be.reserve_sync([req("k", rule)], now=now)
        if data.draw(st.booleans()):
            be.release_sync(res.grants)
        else:
            kept.append(now + res.wait)
    # new traffic after the previous queue: together with what was kept, the limits still hold
    more: list[float] = []
    t = max([*kept, now], default=now)
    for _ in range(data.draw(st.integers(1, 15))):
        res = be.reserve_sync([req("k", rule)], now=t)
        more.append(t + res.wait)
    assert not violates(sorted(kept) + more, rule)


@SETTINGS
@given(
    rule_a=rules(),
    rule_b=rules(),
    plan=st.lists(
        st.tuples(
            st.sampled_from([0.0, 0.25, 1.0, 3.0]),
            st.sampled_from(["a", "b", "ab"]),
            st.sampled_from([None, 0.0, 1.0]),
        ),
        min_size=1,
        max_size=40,
    ),
)
def test_multi_bucket_reservations_are_atomic(
    rule_a: RateLimitRule, rule_b: RateLimitRule, plan: list[tuple[float, str, float | None]]
) -> None:
    be = MemoryBackend()
    by_key = {"A": rule_a, "B": rule_b}
    fires: dict[str, list[float]] = {"A": [], "B": []}
    now = 0.0
    for gap, which, max_wait in plan:
        now += gap
        keys = [k for k in ("A", "B") if k.lower() in which]
        before = {k: live_state(be, k, by_key[k], now) for k in ("A", "B")}
        res = be.reserve_sync([req(k, by_key[k]) for k in keys], now=now, max_wait=max_wait)
        if not res.granted:
            after = {k: live_state(be, k, by_key[k], now) for k in ("A", "B")}
            assert after == before  # nothing committed anywhere
            assert res.grants == ()
            continue
        assert {g.key for g in res.grants} == set(keys)
        assert len({g.scheduled_at for g in res.grants}) == 1  # all buckets charged at one instant
        for k in keys:
            fires[k].append(now + res.wait)
    for k in ("A", "B"):
        assert not violates(fires[k], by_key[k])
