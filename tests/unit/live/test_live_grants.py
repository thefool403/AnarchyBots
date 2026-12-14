"""Grant lifecycle: 60 s, single use, safety margin, never visible in repr."""

from __future__ import annotations

import pytest

from AnarchyBots.live import GrantExpiredError, GrantLease
from AnarchyBots.live.mock_adapter import _fresh_grant
from AnarchyBots.testing.clock import FakeClock


def test_fresh_grant_is_usable_once() -> None:
    clock = FakeClock()
    lease = GrantLease.issue(_fresh_grant("bot:x:1"), clock=clock, margin=10.0)
    assert lease.is_usable(clock)
    assert lease.remaining(clock) == pytest.approx(60.0)
    grant = lease.take(clock)
    assert grant.identity == "bot:x:1"
    assert lease.used
    assert not lease.is_usable(clock)
    with pytest.raises(GrantExpiredError, match="already used"):
        lease.take(clock)


def test_margin_makes_a_nearly_expired_grant_unusable() -> None:
    clock = FakeClock()
    lease = GrantLease.issue(_fresh_grant("bot:x:1"), clock=clock, margin=10.0)
    clock.advance(49.9)
    assert lease.is_usable(clock)
    clock.advance(0.2)  # 9.9 s left < 10 s margin
    assert not lease.is_usable(clock)
    with pytest.raises(GrantExpiredError, match="expired"):
        lease.take(clock)
    assert not lease.used  # a refused take does not consume it


def test_expired_grant_is_never_handed_out_even_without_margin() -> None:
    clock = FakeClock()
    lease = GrantLease.issue(_fresh_grant("bot:x:1"), clock=clock, margin=0.0)
    clock.advance(60.0)
    assert lease.remaining(clock) <= 0
    with pytest.raises(GrantExpiredError):
        lease.take(clock)


def test_lifetime_is_measured_on_the_injected_monotonic_clock() -> None:
    clock = FakeClock()
    lease = GrantLease.issue(_fresh_grant("bot:x:1"), clock=clock, margin=0.0)
    clock.set_wall_time(0.0)  # wall-clock jumps must not matter
    assert lease.is_usable(clock)


def test_repr_never_contains_the_token_or_url() -> None:
    clock = FakeClock()
    grant = _fresh_grant("bot:x:1")
    lease = GrantLease.issue(grant, clock=clock)
    text = repr(lease) + str(lease) + repr(grant) + str(grant)
    assert "mock-token" not in text
    assert "livekit.invalid" not in repr(lease)
    assert grant.reveal_token() == "mock-token-not-a-real-jwt"
