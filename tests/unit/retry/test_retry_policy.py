"""Retry policy: the §4.6.1 decision table, backoff arithmetic and properties."""

from __future__ import annotations

import random

import pytest
from hypothesis import given
from hypothesis import strategies as st

from AnarchyBots.config import RetryConfig
from AnarchyBots.retry import Outcome, RetryPolicy, RetryReason


def policy(**kw) -> RetryPolicy:
    kw.setdefault("jitter", "none")
    return RetryPolicy(**kw)


def resp(status: int, cause: str | None = None, retry_after: float | None = None) -> Outcome:
    return Outcome("response", status=status, cause=cause, retry_after=retry_after)


NETWORK_SENT = Outcome("network", request_sent=True)
NETWORK_UNSENT = Outcome("network", request_sent=False)
TIMEOUT_SENT = Outcome("timeout", request_sent=True)
TIMEOUT_UNSENT = Outcome("timeout", request_sent=False)
TLS = Outcome("network", request_sent=False, tls=True)


def decide(p: RetryPolicy, safety, outcome, *, attempts=1, elapsed=0.0, key_age=None):
    return p.decide(
        safety=safety, attempts_made=attempts, elapsed=elapsed, outcome=outcome, key_age=key_age
    )


# --------------------------------------------------------------------------- decision table
@pytest.mark.parametrize("safety", ["read", "idempotent", "keyed", "unsafe"])
@pytest.mark.parametrize("status", [400, 401, 403, 404, 409, 413, 418])
def test_client_errors_are_never_retried_and_never_uncertain(safety, status):
    d = decide(policy(), safety, resp(status))
    assert (d.retry, d.delivery_uncertain, d.reason) == (False, False, RetryReason.NON_RETRYABLE)


@pytest.mark.parametrize("safety", ["read", "idempotent", "keyed", "unsafe"])
def test_429_is_retried_for_every_class(safety):
    d = decide(policy(), safety, resp(429, "rate_limited"))
    assert d.retry
    assert d.reason == RetryReason.RATE_LIMITED
    assert d.delay == 0.5


@pytest.mark.parametrize("safety", ["read", "idempotent", "keyed", "unsafe"])
def test_cause_rate_limited_counts_as_429_even_with_other_status(safety):
    assert decide(policy(), safety, resp(200, "rate_limited")).retry


@pytest.mark.parametrize("status", [500, 502, 503, 504])
@pytest.mark.parametrize("safety", ["read", "idempotent"])
def test_reads_retry_on_server_errors(safety, status):
    assert decide(policy(), safety, resp(status)).retry


@pytest.mark.parametrize("status", [501, 505, 507])
def test_reads_do_not_retry_exotic_5xx(status):
    d = decide(policy(), "read", resp(status))
    assert not d.retry


@pytest.mark.parametrize(
    ("status", "retries"),
    [(500, False), (502, False), (503, True), (504, False)],
)
def test_keyed_retries_only_503(status, retries):
    d = decide(policy(), "keyed", resp(status))
    assert d.retry is retries
    if not retries:
        assert d.delivery_uncertain  # a 5xx we did not retry: the send may have been stored
        assert d.reason == RetryReason.KEYED_NOT_RETRIED


def test_unsafe_5xx_is_uncertain_unless_503_retry_is_enabled():
    d = decide(policy(), "unsafe", resp(503, "unavailable"))
    assert (d.retry, d.delivery_uncertain) == (False, True)
    assert d.reason == RetryReason.UNSAFE_AMBIGUOUS
    assert decide(policy(retry_unsafe_on_503=True), "unsafe", resp(503, "unavailable")).retry
    assert not decide(policy(retry_unsafe_on_503=True), "unsafe", resp(500)).retry  # only 503


@pytest.mark.parametrize("safety", ["read", "keyed", "unsafe"])
def test_image_busy_is_retried_everywhere_and_is_never_uncertain(safety):
    d = decide(policy(), safety, resp(503, "image_busy", retry_after=2.0))
    assert d.retry
    assert d.reason == RetryReason.IMAGE_BUSY
    assert d.delay == 2.0
    last = decide(policy(max_attempts=1), safety, resp(503, "image_busy"))
    assert not last.retry
    assert not last.delivery_uncertain


def test_live_unavailable_is_certain_not_processed_but_not_retried_for_unsafe():
    d = decide(policy(), "unsafe", resp(503, "live_unavailable"))
    assert (d.retry, d.delivery_uncertain) == (False, False)


@pytest.mark.parametrize("outcome", [NETWORK_SENT, TIMEOUT_SENT])
def test_ambiguous_transport_failures(outcome):
    assert decide(policy(), "read", outcome).retry
    assert decide(policy(), "idempotent", outcome).retry
    assert decide(policy(), "keyed", outcome).retry
    d = decide(policy(), "unsafe", outcome)
    assert (d.retry, d.delivery_uncertain, d.reason) == (False, True, RetryReason.UNSAFE_AMBIGUOUS)


@pytest.mark.parametrize("outcome", [NETWORK_UNSENT, TIMEOUT_UNSENT])
@pytest.mark.parametrize("safety", ["read", "idempotent", "keyed", "unsafe"])
def test_failures_before_sending_are_retried_for_every_class(outcome, safety):
    d = decide(policy(), safety, outcome)
    assert d.retry
    assert d.reason == RetryReason.NETWORK_UNSENT
    assert not decide(policy(max_attempts=1), safety, outcome).delivery_uncertain


@pytest.mark.parametrize("safety", ["read", "keyed", "unsafe"])
def test_tls_failures_are_terminal_and_never_uncertain(safety):
    d = decide(policy(), safety, TLS)
    assert (d.retry, d.delivery_uncertain, d.reason) == (False, False, RetryReason.TLS_ERROR)


def test_protocol_failures_are_terminal():
    d = decide(policy(), "read", Outcome("protocol", status=200))
    assert (d.retry, d.delivery_uncertain, d.reason) == (False, False, RetryReason.PROTOCOL_ERROR)


@pytest.mark.parametrize(
    ("status", "uncertain"),
    [(200, True), (204, True), (302, False), (404, False), (500, True), (None, True)],
)
def test_protocol_failure_uncertainty_for_state_changes(status, uncertain):
    d = decide(policy(), "unsafe", Outcome("protocol", status=status))
    assert d.delivery_uncertain is uncertain
    assert (
        decide(policy(), "keyed", Outcome("protocol", status=status)).delivery_uncertain
        is uncertain
    )
    assert decide(policy(), "read", Outcome("protocol", status=status)).delivery_uncertain is False


def test_retry_reads_false_keeps_429_but_stops_other_read_retries():
    p = policy(retry_reads=False)
    assert decide(p, "read", resp(429, "rate_limited")).retry
    for outcome in (NETWORK_SENT, TIMEOUT_SENT, resp(503)):
        d = decide(p, "read", outcome)
        assert not d.retry
        assert d.reason == RetryReason.READS_DISABLED
    assert decide(p, "read", NETWORK_UNSENT).retry  # nothing was sent: always safe
    assert decide(p, "keyed", NETWORK_SENT).retry  # keyed sends are unaffected


# --------------------------------------------------------------------------- limits
def test_max_attempts_exhaustion():
    p = policy(max_attempts=3)
    assert decide(p, "read", resp(503), attempts=2).retry
    d = decide(p, "read", resp(503), attempts=3)
    assert (d.retry, d.reason) == (False, RetryReason.MAX_ATTEMPTS)


def test_max_attempts_exhaustion_keeps_uncertainty():
    d = decide(policy(max_attempts=2), "keyed", TIMEOUT_SENT, attempts=2)
    assert not d.retry
    assert d.delivery_uncertain
    assert d.reason == RetryReason.MAX_ATTEMPTS
    d429 = decide(policy(max_attempts=2), "keyed", resp(429, "rate_limited"), attempts=2)
    assert not d429.retry
    assert not d429.delivery_uncertain


def test_max_elapsed_is_a_hard_ceiling_including_the_next_delay():
    p = policy(max_elapsed=10.0, base_delay=1.0)
    assert decide(p, "read", resp(503), elapsed=8.9).retry
    d = decide(p, "read", resp(503), elapsed=9.5)
    assert (d.retry, d.reason) == (False, RetryReason.MAX_ELAPSED)


def test_retry_after_takes_precedence_and_is_capped():
    p = policy(max_retry_after=60.0, base_delay=0.5)
    d = decide(p, "read", resp(429, "rate_limited", retry_after=45.0))
    assert d.retry
    assert d.delay == 45.0
    capped = decide(p, "read", resp(429, "rate_limited", retry_after=61.0))
    assert (capped.retry, capped.reason) == (False, RetryReason.RETRY_AFTER_CAP)
    zero = decide(p, "read", resp(429, "rate_limited", retry_after=0.0))
    assert zero.retry
    assert zero.delay == 0.0


def test_retry_after_is_ignored_for_network_errors():
    d = decide(policy(), "read", Outcome("network", request_sent=True, retry_after=30.0))
    assert d.delay == 0.5


def test_retry_after_jitter_never_goes_below_the_server_value():
    p = RetryPolicy(jitter="full", rng=random.Random(7))
    for _ in range(200):
        d = decide(p, "read", resp(429, "rate_limited", retry_after=5.0))
        assert 5.0 <= d.delay <= 5.5


def test_keyed_retry_is_refused_beyond_the_dedup_window():
    p = policy()
    ok = decide(p, "keyed", TIMEOUT_SENT, key_age=500.0)
    assert ok.retry
    late = decide(p, "keyed", TIMEOUT_SENT, key_age=599.9)  # + 0.5 s delay crosses 600 s
    assert (late.retry, late.delivery_uncertain, late.reason) == (
        False,
        True,
        RetryReason.KEY_LIFETIME,
    )
    assert decide(policy(allow_retry_beyond_dedup=True), "keyed", TIMEOUT_SENT, key_age=900.0).retry
    assert decide(
        p, "read", TIMEOUT_SENT, key_age=900.0
    ).retry  # key age only matters for keyed sends


# --------------------------------------------------------------------------- backoff
def test_exponential_backoff_without_jitter():
    p = policy(base_delay=0.5, multiplier=2.0, max_delay=30.0)
    assert [p.backoff(n) for n in range(1, 9)] == [0.5, 1.0, 2.0, 4.0, 8.0, 16.0, 30.0, 30.0]


def test_backoff_survives_absurd_exponents():
    assert policy(multiplier=100.0, max_delay=7.0).backoff(10_000) == 7.0


@pytest.mark.parametrize("mode", ["full", "equal"])
@given(attempt=st.integers(1, 40), seed=st.integers(0, 10_000))
def test_jittered_backoff_stays_within_bounds(mode, attempt, seed):
    p = RetryPolicy(
        jitter=mode, base_delay=0.5, multiplier=2.0, max_delay=30.0, rng=random.Random(seed)
    )
    ceiling = min(30.0, 0.5 * 2.0 ** (attempt - 1))
    value = p.backoff(attempt)
    assert 0.0 <= value <= ceiling
    if mode == "equal":
        assert value >= ceiling / 2


def test_full_jitter_actually_varies():
    p = RetryPolicy(jitter="full", rng=random.Random(1))
    assert len({p.backoff(5) for _ in range(20)}) > 10


def test_private_rng_instances_do_not_share_state():
    a = RetryPolicy(jitter="full", rng=random.Random(42))
    b = RetryPolicy(jitter="full", rng=random.Random(42))
    assert [a.backoff(3) for _ in range(5)] == [b.backoff(3) for _ in range(5)]


def test_from_config_round_trip():
    cfg = RetryConfig(
        max_attempts=5,
        base_delay=1.0,
        max_delay=9.0,
        multiplier=3.0,
        jitter="equal",
        max_elapsed=33.0,
        max_retry_after=12.0,
        retry_reads=False,
        retry_unsafe_on_503=True,
        allow_retry_beyond_dedup=True,
    )
    p = RetryPolicy.from_config(cfg)
    assert (p.max_attempts, p.base_delay, p.max_delay, p.multiplier, p.jitter) == (
        5,
        1.0,
        9.0,
        3.0,
        "equal",
    )
    assert (p.max_elapsed, p.max_retry_after) == (33.0, 12.0)
    assert (p.retry_reads, p.retry_unsafe_on_503, p.allow_retry_beyond_dedup) == (False, True, True)


def test_invalid_max_attempts():
    with pytest.raises(ValueError, match="max_attempts"):
        RetryPolicy(max_attempts=0)


# --------------------------------------------------------------------------- properties
OUTCOMES = st.one_of(
    st.builds(
        Outcome,
        kind=st.just("response"),
        status=st.sampled_from([200, 400, 401, 403, 404, 409, 413, 429, 500, 502, 503, 504, 599]),
        cause=st.sampled_from(
            [None, "rate_limited", "unavailable", "image_busy", "internal", "invalid_token"]
        ),
        retry_after=st.one_of(st.none(), st.floats(0, 1000)),
    ),
    st.builds(
        Outcome,
        kind=st.sampled_from(["network", "timeout"]),
        request_sent=st.booleans(),
        tls=st.booleans(),
    ),
    st.builds(
        Outcome,
        kind=st.just("protocol"),
        status=st.one_of(st.none(), st.sampled_from([200, 302, 404, 502])),
    ),
)


@given(
    safety=st.sampled_from(["read", "idempotent", "keyed", "unsafe"]),
    outcome=OUTCOMES,
    attempts=st.integers(1, 6),
    elapsed=st.floats(0, 200),
    key_age=st.one_of(st.none(), st.floats(0, 900)),
)
def test_decision_invariants(safety, outcome, attempts, elapsed, key_age):
    p = RetryPolicy(jitter="none", max_attempts=4, max_elapsed=60.0, max_retry_after=60.0)
    d = p.decide(
        safety=safety, attempts_made=attempts, elapsed=elapsed, outcome=outcome, key_age=key_age
    )
    assert d.delay >= 0.0
    if d.retry:
        assert attempts < 4  # never beyond max_attempts
        assert elapsed + d.delay <= 60.0  # never beyond max_elapsed
        assert d.delay <= 60.0 + 1e-9
        assert not d.delivery_uncertain
        assert not outcome.tls
        assert outcome.kind != "protocol"
        # the stable cause wins over an odd status: a "rate_limited" cause is retryable wherever it appears
        assert (
            outcome.status not in {400, 401, 403, 404, 409, 413} or outcome.cause == "rate_limited"
        )
        if safety == "unsafe":  # unsafe retries only when the server certainly did not act
            sent_and_ambiguous = outcome.kind in ("network", "timeout") and outcome.request_sent
            assert not sent_and_ambiguous
    else:
        assert d.delay == 0.0
        assert d.reason
    if d.delivery_uncertain:
        assert safety in ("keyed", "unsafe")
