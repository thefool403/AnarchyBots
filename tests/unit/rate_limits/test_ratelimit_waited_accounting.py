"""``waited`` means time spent waiting for QUOTA, never the (tiny) run time of an acquire that did not wait.

Regression: ``waited`` used to be ``clock.monotonic() - started`` for every acquire. On a low-resolution clock
(Windows before Python 3.13: 15.6 ms ticks) that rounds to exactly 0, but on a high-resolution clock (Linux
always, Windows 3.13+) a few microseconds of overhead made every send count as "waited", inflating
``RateLimitStats.waited`` / ``Permit.waited`` and any metric built on them.
"""

from __future__ import annotations

from AnarchyBots.config import RateLimitConfig
from AnarchyBots.rate_limits import RateLimiter
from AnarchyBots.testing.clock import FakeClock


class TickingClock(FakeClock):
    """A fake clock that moves a microsecond on every read, like a high-resolution monotonic clock."""

    def monotonic(self) -> float:
        self.advance(1e-6)
        return super().monotonic()


def make_limiter(clock: FakeClock) -> RateLimiter:
    return RateLimiter(RateLimitConfig(), bot_key="bot-under-test", clock=clock)


async def test_acquires_within_the_burst_report_no_wait_on_a_high_resolution_clock() -> None:
    limiter = make_limiter(TickingClock())
    permits = [await limiter.acquire("GET /me") for _ in range(5)]  # bot-read: burst 10
    assert [p.waited for p in permits] == [0.0] * 5
    stats = limiter.stats()
    assert stats.waited == 0
    assert stats.waited_seconds == 0.0


def test_blocking_acquires_report_no_wait_on_a_high_resolution_clock() -> None:
    limiter = make_limiter(TickingClock())
    permits = [limiter.acquire_sync("GET /me") for _ in range(5)]
    assert [p.waited for p in permits] == [0.0] * 5
    assert limiter.stats().waited == 0


async def test_a_real_wait_is_still_counted_and_measured() -> None:
    clock = TickingClock()
    limiter = make_limiter(clock)
    for _ in range(10):  # exhaust the bot-read burst of 10
        assert (await limiter.acquire("GET /me")).waited == 0.0
    permit = await limiter.acquire("GET /me")  # the 11th must wait for the 1/s refill
    assert 0.9 < permit.waited < 1.2
    stats = limiter.stats()
    assert stats.waited == 1
    assert 0.9 < stats.waited_seconds < 1.2
