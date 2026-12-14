"""RateLimiter: upstream-rule scheduling, fairness, cancellation, server feedback, statistics."""

from __future__ import annotations

import asyncio
import math
import threading
from typing import TYPE_CHECKING, Any

import pytest
from rl_helpers import make_rule

from AnarchyBots.config import RateLimitConfig, RuleOverride
from AnarchyBots.exceptions import (
    ConfigurationError,
    RateLimitQueueFullError,
    RateLimitWaitTimeoutError,
)
from AnarchyBots.rate_limits import (
    DEFAULT_RULES,
    IPCoordinator,
    MemoryBackend,
    Permit,
    RateLimiter,
    RuleRegistry,
)
from AnarchyBots.testing.clock import FakeClock

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

SEND = "POST /threads/:threadId/messages"
EDIT = "PATCH /threads/:threadId/messages/:messageId"
ME = "GET /me"
ICON = "PUT /me/icon"
UNKNOWN = "GET /brand/new/route"


def make(
    clock: FakeClock,
    config: RateLimitConfig | None = None,
    *,
    bot_key: str = "bot-1",
    **kwargs: Any,
) -> RateLimiter:
    return RateLimiter(config or RateLimitConfig(), bot_key=bot_key, clock=clock, **kwargs)


async def wait_for_sleepers(clock: FakeClock, n: int) -> None:
    for _ in range(200):
        if clock.pending_sleepers == n:
            return
        await asyncio.sleep(0)
    raise AssertionError(f"expected {n} sleepers, have {clock.pending_sleepers}")


async def settle() -> None:
    for _ in range(20):
        await asyncio.sleep(0)


# --------------------------------------------------------------------------- scheduling


async def test_first_requests_are_free_and_then_the_thread_rule_throttles(clock: FakeClock) -> None:
    rl = make(clock)
    for _ in range(3):
        p = await rl.acquire(SEND, thread_id="1")
        assert p.waited == 0.0
    assert clock.sleeps == []
    fourth = await rl.acquire(SEND, thread_id="1")
    assert clock.sleeps == [2.0]  # bot-thread: 1 token / 2 s
    assert fourth.waited == 2.0
    assert fourth.endpoint == SEND
    assert fourth.rules == ("bot-send", "bot-thread", "bot-api-ip")


async def test_each_chat_has_its_own_thread_bucket_but_all_share_bot_send(clock: FakeClock) -> None:
    rl = make(clock)
    for _ in range(3):
        await rl.acquire(SEND, thread_id="A")
    for _ in range(2):
        await rl.acquire(SEND, thread_id="B")  # different chat: own bot-thread bucket
    assert clock.sleeps == []
    await rl.acquire(SEND, thread_id="B")  # bot-send burst (5) is spent -> 1 token / s
    assert clock.sleeps == [1.0]


async def test_missing_thread_id_uses_one_shared_pseudo_chat(clock: FakeClock) -> None:
    rl = make(clock)
    for _ in range(3):
        await rl.acquire(SEND)
    assert clock.sleeps == []
    await rl.acquire(SEND)
    assert clock.sleeps == [2.0]


async def test_edit_charges_edit_and_thread_rules(clock: FakeClock) -> None:
    rl = make(clock)
    for _ in range(3):
        await rl.acquire(EDIT, thread_id="1")
    await rl.acquire(EDIT, thread_id="1")
    assert clock.sleeps == [2.0]
    stats = rl.stats()
    assert stats.rules["bot-edit"].acquired == 4
    assert stats.rules["bot-thread"].acquired == 4
    assert "bot-send" not in stats.rules


async def test_address_rule_is_charged_on_every_route(clock: FakeClock) -> None:
    rl = make(clock)
    for _ in range(60):
        await rl.acquire(UNKNOWN)
    assert clock.sleeps == []
    await rl.acquire(UNKNOWN)
    assert clock.sleeps == [pytest.approx(0.1)]


async def test_address_rule_can_be_disabled(clock: FakeClock) -> None:
    rl = make(clock, RateLimitConfig(include_ip_rule=False))
    for _ in range(200):
        p = await rl.acquire(UNKNOWN)
    assert clock.sleeps == []
    assert p.rules == ()


async def test_disabled_limiter_never_waits_but_still_counts(clock: FakeClock) -> None:
    rl = make(clock, RateLimitConfig(enabled=False))
    assert rl.enabled is False
    for _ in range(50):
        await rl.acquire(SEND, thread_id="1")
    rl.acquire_sync(SEND, thread_id="1")
    rl.note_response(SEND, status=429, rule="bot-send", retry_after=100.0)
    p = await rl.acquire(SEND, thread_id="1")  # a 429 does not make a disabled limiter wait
    assert clock.sleeps == []
    assert p.waited == 0.0
    assert rl.stats().acquired == 52
    assert rl.stats().server_429s == 1


async def test_rule_overrides_from_config_are_used(clock: FakeClock) -> None:
    cfg = RateLimitConfig(rule_overrides={"bot-thread": RuleOverride(burst=1)})
    rl = make(clock, cfg)
    await rl.acquire(SEND, thread_id="1")
    await rl.acquire(SEND, thread_id="1")
    assert clock.sleeps == [2.0]


async def test_retries_are_charged_like_any_other_attempt(clock: FakeClock) -> None:
    rl = make(clock)
    for _ in range(5):  # five attempts of the "same" logical upload (e.g. after 503s)
        await rl.acquire(ICON, max_wait=math.inf)
    assert clock.sleeps == [60.0, 60.0]  # burst 3, then one token per minute
    assert rl.stats().rules["bot-icon"].acquired == 5


# --------------------------------------------------------------------------- limits on waiting


async def test_max_wait_zero_fails_fast_without_consuming_quota(clock: FakeClock) -> None:
    rl = make(clock)
    for _ in range(3):
        await rl.acquire(SEND, thread_id="1")
    with pytest.raises(RateLimitWaitTimeoutError) as exc:
        await rl.acquire(SEND, thread_id="1", max_wait=0)
    assert exc.value.needed == 2.0
    assert exc.value.waited == 0.0
    assert exc.value.bot_id == "bot-1"
    assert clock.sleeps == []
    assert rl.stats().rejected_timeout == 1
    # nothing was committed by the refusal: the next patient caller still waits only 2 s
    await rl.acquire(SEND, thread_id="1")
    assert clock.sleeps == [2.0]


async def test_default_max_wait_comes_from_config(clock: FakeClock) -> None:
    rl = make(clock)
    for _ in range(3):
        await rl.acquire(ICON)
    with pytest.raises(RateLimitWaitTimeoutError) as exc:  # next icon upload needs 60 s > 30 s
        await rl.acquire(ICON)
    assert exc.value.needed == 60.0
    p = await rl.acquire(ICON, max_wait=math.inf)  # explicit opt-in to waiting
    assert p.waited == 60.0


async def test_negative_max_wait_is_treated_as_zero(clock: FakeClock) -> None:
    rl = make(clock)
    for _ in range(3):
        await rl.acquire(SEND, thread_id="1")
    with pytest.raises(RateLimitWaitTimeoutError):
        await rl.acquire(SEND, thread_id="1", max_wait=-5)


async def test_queue_is_bounded_and_the_rejected_reservation_is_returned(
    manual_clock: FakeClock,
) -> None:
    clock = manual_clock
    rl = make(clock, RateLimitConfig(max_queue=1))
    for _ in range(3):
        await rl.acquire(SEND, thread_id="1")
    first = asyncio.create_task(rl.acquire(SEND, thread_id="1"))
    await wait_for_sleepers(clock, 1)
    assert rl.stats().waiting_now == 1
    with pytest.raises(RateLimitQueueFullError) as exc:
        await rl.acquire(SEND, thread_id="1")
    assert exc.value.bot_id == "bot-1"
    assert rl.stats().rejected_queue_full == 1
    clock.advance(2.0)
    permit = await first
    assert permit.waited == 2.0
    assert rl.stats().waiting_now == 0
    # the refused caller's slot (t+4) was handed back: the next one is served at t+2, not t+4
    third = asyncio.create_task(rl.acquire(SEND, thread_id="1"))
    await wait_for_sleepers(clock, 1)
    clock.advance(2.0)
    assert (await third).waited == 2.0


async def test_cancelled_waiter_returns_its_reservation(manual_clock: FakeClock) -> None:
    clock = manual_clock
    rl = make(clock)
    for _ in range(3):
        await rl.acquire(SEND, thread_id="1")
    victim = asyncio.create_task(rl.acquire(SEND, thread_id="1"))
    await wait_for_sleepers(clock, 1)
    victim.cancel()
    with pytest.raises(asyncio.CancelledError):
        await victim
    assert rl.stats().waiting_now == 0
    assert clock.pending_sleepers == 0
    follower = asyncio.create_task(rl.acquire(SEND, thread_id="1"))
    await wait_for_sleepers(clock, 1)
    clock.advance(2.0)  # would need 4.0 if the cancelled waiter had kept its slot
    assert (await follower).waited == 2.0


async def test_waiters_are_served_first_come_first_served(manual_clock: FakeClock) -> None:
    clock = manual_clock
    rl = make(clock)
    for _ in range(3):
        await rl.acquire(SEND, thread_id="1")
    order: list[int] = []

    async def worker(i: int) -> None:
        await rl.acquire(SEND, thread_id="1")
        order.append(i)

    tasks = []
    for i in range(5):
        tasks.append(asyncio.create_task(worker(i)))
        await wait_for_sleepers(clock, i + 1)
    for _ in range(5):
        clock.advance(2.0)
        await settle()
    await asyncio.gather(*tasks)
    assert order == [0, 1, 2, 3, 4]


async def test_concurrent_acquires_are_spaced_by_the_refill_rate() -> None:
    clock = FakeClock(start=500.0)
    rl = make(clock)
    permits = await asyncio.gather(*(rl.acquire(SEND, thread_id="1") for _ in range(12)))
    # bot-thread: burst 3, then one token every 2 s -> nine waiters are queued 2 s apart
    assert clock.sleeps == [2.0] * 9
    assert clock.monotonic() == 500.0 + 18.0
    assert [p.waited for p in permits].count(0.0) == 3
    assert rl.stats().acquired == 12


async def test_a_failing_sleep_returns_the_reservation(clock: FakeClock) -> None:
    class Boom(FakeClock):
        async def sleep(self, delay: float) -> None:
            raise RuntimeError("boom")

    boom = Boom(start=1000.0)
    backend = MemoryBackend()
    rl = RateLimiter(RateLimitConfig(), bot_key="bot-1", clock=boom, backend=backend)
    for _ in range(3):
        await rl.acquire(SEND, thread_id="1")
    with pytest.raises(RuntimeError, match="boom"):
        await rl.acquire(SEND, thread_id="1")
    snap = backend.inspect("anarchy:rl:bot:bot-1:bot-thread:t:1")
    assert snap is not None
    assert len(snap["window"]) == 3  # only the three real charges remain
    assert rl.stats().waiting_now == 0


# --------------------------------------------------------------------------- synchronous API


def test_sync_acquire_blocks_on_the_clock(clock: FakeClock) -> None:
    rl = make(clock)
    for _ in range(3):
        assert rl.acquire_sync(SEND, thread_id="1").waited == 0.0
    p = rl.acquire_sync(SEND, thread_id="1")
    assert clock.sleeps == [2.0]
    assert p.waited == 2.0


def test_sync_acquire_respects_max_wait(clock: FakeClock) -> None:
    rl = make(clock)
    for _ in range(3):
        rl.acquire_sync(ICON)
    with pytest.raises(RateLimitWaitTimeoutError):
        rl.acquire_sync(ICON)
    assert rl.acquire_sync(ICON, max_wait=100).waited == 60.0


def test_sync_failing_sleep_returns_the_reservation() -> None:
    class Boom(FakeClock):
        def sleep_sync(self, delay: float) -> None:
            raise RuntimeError("boom")

    backend = MemoryBackend()
    rl = RateLimiter(RateLimitConfig(), bot_key="bot-1", clock=Boom(start=1000.0), backend=backend)
    for _ in range(3):
        rl.acquire_sync(SEND, thread_id="1")
    with pytest.raises(RuntimeError, match="boom"):
        rl.acquire_sync(SEND, thread_id="1")
    snap = backend.inspect("anarchy:rl:bot:bot-1:bot-thread:t:1")
    assert snap is not None
    assert len(snap["window"]) == 3


def test_sync_queue_is_bounded_too() -> None:
    clock = FakeClock(start=1000.0, auto_advance=False)
    rl = make(clock, RateLimitConfig(max_queue=1))
    for _ in range(3):
        rl.acquire_sync(SEND, thread_id="1")
    result: list[Permit] = []
    t = threading.Thread(target=lambda: result.append(rl.acquire_sync(SEND, thread_id="1")))
    t.start()
    for _ in range(2000):
        if clock.pending_sleepers == 1:
            break
        threading.Event().wait(0.001)
    assert clock.pending_sleepers == 1
    with pytest.raises(RateLimitQueueFullError):
        rl.acquire_sync(SEND, thread_id="1")
    clock.advance(2.0)
    t.join(timeout=30)
    assert len(result) == 1
    assert result[0].waited == 2.0


def test_sync_use_of_an_async_only_backend_is_a_configuration_error(clock: FakeClock) -> None:
    class AsyncOnly(MemoryBackend):
        @property
        def supports_sync(self) -> bool:
            return False

    rl = make(clock, backend=AsyncOnly())
    with pytest.raises(ConfigurationError, match="async"):
        rl.acquire_sync(ME)


# --------------------------------------------------------------------------- server feedback


async def test_429_freezes_only_the_reported_rule_and_restarts_with_one_token(
    clock: FakeClock,
) -> None:
    rl = make(clock)
    rl.note_response(SEND, status=429, rule="bot-send", retry_after=10, thread_id="1")
    assert (await rl.acquire(ME)).waited == 0.0  # other routes are unaffected
    first = await rl.acquire(SEND, thread_id="1")
    assert first.waited == 10.0
    second = await rl.acquire(SEND, thread_id="1")  # no burst after the cool-down
    assert second.waited == 1.0
    assert clock.sleeps == [10.0, 1.0]
    stats = rl.stats()
    assert stats.server_429s == 1
    assert stats.rules["bot-send"].server_429s == 1


async def test_429_without_a_known_rule_freezes_every_rule_of_the_endpoint(
    clock: FakeClock,
) -> None:
    for reported in (None, "bot-from-the-future"):
        c = FakeClock(start=1000.0)
        rl = make(c)
        rl.note_response(SEND, status=429, rule=reported, retry_after=4, thread_id="1")
        assert (await rl.acquire(SEND, thread_id="1")).waited == 4.0
        assert (await rl.acquire(ME)).waited == 0.0


async def test_429_retry_after_defaults_and_validation(clock: FakeClock) -> None:
    cases: list[tuple[float | None, float]] = [
        (None, 1.0),  # no header: one refill interval of the rule (bot-send: 1 s)
        (float("nan"), 1.0),
        (float("inf"), 1.0),
        (-5.0, 1.0),
        (0.0, 0.0),
    ]
    for retry_after, expected in cases:
        c = FakeClock(start=1000.0)
        rl = make(c)
        rl.note_response(SEND, status=429, rule="bot-send", retry_after=retry_after, thread_id="1")
        assert (await rl.acquire(SEND, thread_id="1")).waited == expected


async def test_a_default_cooldown_follows_the_refill_interval_of_slow_rules(
    clock: FakeClock,
) -> None:
    rl = make(clock)
    rl.note_response(ICON, status=429, rule="bot-icon", retry_after=None)
    assert (await rl.acquire(ICON, max_wait=100)).waited == 60.0


async def test_an_absurd_retry_after_is_capped_and_refused_by_max_wait(clock: FakeClock) -> None:
    rl = make(clock)
    rl.note_response(SEND, status=429, rule="bot-send", retry_after=1e9, thread_id="1")
    with pytest.raises(RateLimitWaitTimeoutError) as exc:
        await rl.acquire(SEND, thread_id="1")
    assert exc.value.needed == 3600.0  # never frozen for longer than the rule window / one hour


async def test_thread_rule_429_is_scoped_to_the_reported_chat(clock: FakeClock) -> None:
    rl = make(clock)
    rl.note_response(SEND, status=429, rule="bot-thread", retry_after=5, thread_id="1")
    assert (await rl.acquire(SEND, thread_id="2")).waited == 0.0
    assert (await rl.acquire(SEND, thread_id="1")).waited == 5.0


async def test_thread_rule_429_without_chat_freezes_the_rule_for_all_chats(
    clock: FakeClock,
) -> None:
    rl = make(clock)
    rl.note_response(SEND, status=429, rule="bot-thread", retry_after=5)
    assert (await rl.acquire(SEND, thread_id="2")).waited == 5.0


async def test_only_429_has_an_effect(clock: FakeClock) -> None:
    rl = make(clock)
    for status in (200, 400, 401, 500, 503):
        rl.note_response(SEND, status=status, rule="bot-send", retry_after=100, thread_id="1")
        await rl.anote_response(SEND, status=status, rule="bot-send", retry_after=100)
    assert (await rl.acquire(SEND, thread_id="1")).waited == 0.0
    assert rl.stats().server_429s == 0


async def test_async_note_response_matches_sync(clock: FakeClock) -> None:
    rl = make(clock)
    await rl.anote_response(SEND, status=429, rule="bot-send", retry_after=7, thread_id="1")
    assert (await rl.acquire(SEND, thread_id="1")).waited == 7.0


async def test_cooldown_expires(clock: FakeClock) -> None:
    rl = make(clock)
    rl.note_response(ME, status=429, rule="bot-read", retry_after=5)
    clock.advance(6.0)
    assert (await rl.acquire(ME)).waited == 0.0


async def test_address_429_is_shared_through_the_coordinator_and_backend(clock: FakeClock) -> None:
    backend = MemoryBackend()
    ip = IPCoordinator()
    a = make(clock, bot_key="bot-a", backend=backend, ip_coordinator=ip)
    b = make(clock, bot_key="bot-b", backend=backend, ip_coordinator=ip)
    a.note_response(ME, status=429, rule="bot-api-ip", retry_after=7)
    assert (await b.acquire(ME)).waited == 7.0


async def test_many_penalties_keep_the_local_table_bounded(clock: FakeClock) -> None:
    rl = make(clock)
    for i in range(1500):
        rl.note_response(SEND, status=429, rule="bot-thread", retry_after=1, thread_id=str(i))
        clock.advance(2.0)  # earlier cool-downs expire
    assert len(rl._penalties) <= 1100


# --------------------------------------------------------------------------- permits


async def test_unused_permit_can_be_released_exactly_once(clock: FakeClock) -> None:
    rl = make(clock)
    for _ in range(3):
        await rl.acquire(SEND, thread_id="1")
    p = await rl.acquire(SEND, thread_id="1")  # waited 2 s
    assert clock.sleeps == [2.0]
    p.release()
    p.release()  # idempotent: no double refund
    await rl.acquire(SEND, thread_id="1")  # uses the refunded token: no wait
    assert clock.sleeps == [2.0]
    await rl.acquire(SEND, thread_id="1")  # and the next one needs a real refill again
    assert clock.sleeps == [2.0, 2.0]


async def test_async_release(clock: FakeClock) -> None:
    rl = make(clock)
    for _ in range(3):
        await rl.acquire(SEND, thread_id="1")
    p = await rl.acquire(SEND, thread_id="1")
    await p.arelease()
    await p.arelease()
    await rl.acquire(SEND, thread_id="1")
    assert clock.sleeps == [2.0]
    assert "Permit(" in repr(p)


async def test_releasing_a_passthrough_permit_is_harmless(clock: FakeClock) -> None:
    rl = make(clock, RateLimitConfig(enabled=False))
    p = await rl.acquire(SEND, thread_id="1")
    p.release()
    await p.arelease()


# --------------------------------------------------------------------------- statistics


async def test_stats_snapshot(clock: FakeClock) -> None:
    rl = make(clock)
    assert rl.stats().acquired == 0
    for _ in range(4):
        await rl.acquire(SEND, thread_id="1")
    await rl.acquire(ME)
    s = rl.stats()
    assert s.acquired == 5
    assert s.waited == 1
    assert s.waited_seconds == 2.0
    assert s.waiting_now == 0
    assert s.rules["bot-thread"].acquired == 4
    assert s.rules["bot-thread"].waited == 1
    assert s.rules["bot-thread"].waited_seconds == 2.0
    assert s.rules["bot-thread"].max_wait == 2.0
    assert s.rules["bot-read"].acquired == 1
    assert s.rules["bot-api-ip"].acquired == 5
    with pytest.raises(TypeError):
        s.rules["x"] = s.rules["bot-read"]  # type: ignore[index]


# --------------------------------------------------------------------------- isolation / keys


async def test_bots_on_a_shared_backend_have_independent_bot_buckets(clock: FakeClock) -> None:
    backend = MemoryBackend()
    one = make(clock, bot_key="bot-1", backend=backend)
    two = make(clock, bot_key="bot-2", backend=backend)
    for _ in range(3):
        await one.acquire(SEND, thread_id="1")
    assert (await two.acquire(SEND, thread_id="1")).waited == 0.0  # bot-2 is unaffected by bot-1
    assert (await one.acquire(SEND, thread_id="1")).waited == 2.0


async def test_bots_sharing_a_backend_share_the_address_quota(clock: FakeClock) -> None:
    backend = MemoryBackend()
    one = make(clock, bot_key="bot-1", backend=backend)
    two = make(clock, bot_key="bot-2", backend=backend)
    for _ in range(40):
        await one.acquire(UNKNOWN)
    for _ in range(20):
        await two.acquire(UNKNOWN)
    assert clock.sleeps == []
    await two.acquire(UNKNOWN)  # 61st request from the same address
    assert clock.sleeps == [pytest.approx(0.1)]


async def test_coordinators_with_different_names_do_not_share_the_address_bucket(
    clock: FakeClock,
) -> None:
    backend = MemoryBackend()
    one = make(clock, bot_key="bot-1", backend=backend, ip_coordinator=IPCoordinator(name="a"))
    two = make(clock, bot_key="bot-2", backend=backend, ip_coordinator=IPCoordinator(name="b"))
    for _ in range(60):
        await one.acquire(UNKNOWN)
        await two.acquire(UNKNOWN)
    assert clock.sleeps == []


async def test_bucket_keys_are_namespaced_and_escaped(clock: FakeClock) -> None:
    backend = MemoryBackend()
    rl = make(clock, bot_key="b:ot/1", backend=backend, namespace="tenant7")
    await rl.acquire(SEND, thread_id="a:b")
    assert backend.inspect("tenant7:rl:bot:b%3Aot%2F1:bot-send") is not None
    assert backend.inspect("tenant7:rl:bot:b%3Aot%2F1:bot-thread:t:a%3Ab") is not None
    assert backend.inspect("tenant7:rl:ip:default:bot-api-ip") is not None


@pytest.mark.parametrize("bad", ["", "a\nb", "a\x00b"])
def test_bot_key_must_be_a_clean_non_empty_string(bad: str, clock: FakeClock) -> None:
    with pytest.raises(ConfigurationError):
        make(clock, bot_key=bad)


async def test_introspection_properties(clock: FakeClock) -> None:
    backend = MemoryBackend()
    ip = IPCoordinator(name="x")
    reg = RuleRegistry()
    rl = make(clock, backend=backend, ip_coordinator=ip, registry=reg)
    assert rl.backend is backend
    assert rl.ip_coordinator is ip
    assert rl.registry is reg
    assert rl.bot_key == "bot-1"
    assert "bot-1" in repr(rl)
    assert repr(ip) == "IPCoordinator(name='x', dedicated_backend=False)"
    with pytest.raises(ValueError, match="name"):
        IPCoordinator(name=" ")


async def test_plan_cache_is_bounded(clock: FakeClock) -> None:
    rl = make(clock, RateLimitConfig(include_ip_rule=False))
    for i in range(400):
        await rl.acquire(f"GET /x/{i}")
    assert len(rl._plans) <= 256


# --------------------------------------------------------------------------- two stores


async def test_address_bucket_in_a_dedicated_backend_is_shared_across_limiters(
    clock: FakeClock,
) -> None:
    ip_backend = MemoryBackend()
    ip = IPCoordinator(backend=ip_backend)
    one = make(clock, bot_key="bot-1", ip_coordinator=ip)  # private bot backend
    two = make(clock, bot_key="bot-2", ip_coordinator=ip)
    for _ in range(30):
        await one.acquire(UNKNOWN)
        await two.acquire(UNKNOWN)
    assert clock.sleeps == []
    await one.acquire(UNKNOWN)
    assert clock.sleeps == [pytest.approx(0.1)]
    assert one.ip_coordinator.backend is ip_backend


def _freeze_address(ip_backend: MemoryBackend, ip: IPCoordinator, now: float) -> None:
    """Freeze the address bucket *in the backend only* (as another worker's 429 would)."""
    ip_backend.penalize_sync(
        ip.bucket_key("anarchy"), DEFAULT_RULES["bot-api-ip"], duration=100.0, now=now
    )


async def test_two_phase_refusal_gives_the_bot_buckets_back(clock: FakeClock) -> None:
    ip_backend = MemoryBackend()
    ip = IPCoordinator(backend=ip_backend)
    bot_backend = MemoryBackend()
    rl = make(clock, backend=bot_backend, ip_coordinator=ip)
    _freeze_address(ip_backend, ip, clock.monotonic())
    with pytest.raises(RateLimitWaitTimeoutError) as exc:
        await rl.acquire(ICON, max_wait=5)  # bot-icon is free, the address bucket is frozen
    assert exc.value.needed == 100.0
    snap = bot_backend.inspect("anarchy:rl:bot:bot-1:bot-icon")
    assert snap is not None  # phase 1 did reserve ...
    assert snap["window"] == ()  # ... and then gave the charge back
    assert snap["tokens"] == 3.0


def test_two_phase_sync(clock: FakeClock) -> None:
    ip = IPCoordinator(backend=MemoryBackend())
    rl = make(clock, ip_coordinator=ip)
    for _ in range(60):
        rl.acquire_sync(UNKNOWN)
    rl.acquire_sync(UNKNOWN)
    assert clock.sleeps == [pytest.approx(0.1)]

    ip_backend = MemoryBackend()
    ip2 = IPCoordinator(backend=ip_backend)
    bot_backend = MemoryBackend()
    c2 = FakeClock(start=1000.0)
    frozen = make(c2, backend=bot_backend, ip_coordinator=ip2)
    _freeze_address(ip_backend, ip2, c2.monotonic())
    with pytest.raises(RateLimitWaitTimeoutError):
        frozen.acquire_sync(ICON, max_wait=5)
    snap = bot_backend.inspect("anarchy:rl:bot:bot-1:bot-icon")
    assert snap is not None
    assert snap["window"] == ()


async def test_cancellation_between_the_two_phases_returns_the_first_reservation() -> None:
    bot_backend = MemoryBackend()

    class SlowIp(MemoryBackend):
        async def reserve(self, *args: Any, **kwargs: Any) -> Any:
            raise asyncio.CancelledError

    rl = RateLimiter(
        RateLimitConfig(),
        bot_key="bot-1",
        clock=FakeClock(start=1000.0),
        backend=bot_backend,
        ip_coordinator=IPCoordinator(backend=SlowIp()),
    )
    with pytest.raises(asyncio.CancelledError):
        await rl.acquire(ICON)
    snap = bot_backend.inspect("anarchy:rl:bot:bot-1:bot-icon")
    assert snap is not None
    assert snap["window"] == ()


# --------------------------------------------------------------------------- misc


async def test_sleep_hook_signature_is_awaitable(clock: FakeClock) -> None:
    rl = make(clock)
    fn: Callable[..., Awaitable[Permit]] = rl.acquire
    assert (await fn(ME)).waited == 0.0


def test_make_rule_helper_is_sane() -> None:
    assert make_rule(burst=2).burst == 2
