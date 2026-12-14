"""Cooldown tracker (bounded, deterministic) and permission policies (fail closed)."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from AnarchyBots.commands import (
    AllowAll,
    CommandRegistrationError,
    Cooldown,
    CooldownError,
    CooldownTracker,
    DenyAll,
    PermissionDecision,
    all_of,
    allow_users,
    any_of,
    evaluate_policy,
    require_roles,
    require_staff,
)
from AnarchyBots.commands.cooldown import as_cooldowns
from AnarchyBots.testing.clock import FakeClock


def ctx(role: Any = None, uid: str = "u1") -> Any:
    return SimpleNamespace(author=SimpleNamespace(role=role, uid=uid))


class TestCooldownRule:
    def test_defaults(self) -> None:
        c = Cooldown()
        assert (c.rate, c.per, c.scope) == (1, 5.0, "user")

    @pytest.mark.parametrize(
        "kwargs",
        [
            {"rate": 0},
            {"rate": -1},
            {"rate": True},
            {"rate": 1.5},
            {"rate": 10_000},
            {"per": 0},
            {"per": -3},
            {"per": True},
            {"per": "5"},
            {"per": 10**9},
            {"scope": "server"},
        ],
    )
    def test_invalid(self, kwargs: dict[str, Any]) -> None:
        with pytest.raises(CommandRegistrationError):
            Cooldown(**kwargs)

    def test_as_cooldowns_forms(self) -> None:
        assert as_cooldowns(None) == ()
        one = Cooldown(2, 3)
        assert as_cooldowns(one) == (one,)
        assert as_cooldowns((2, 3.0)) == (Cooldown(2, 3.0),)
        assert as_cooldowns((2, 3.0, "chat")) == (Cooldown(2, 3.0, "chat"),)
        assert len(as_cooldowns([one, (1, 1.0)])) == 2
        with pytest.raises(CommandRegistrationError):
            as_cooldowns("nope")
        with pytest.raises(CommandRegistrationError):
            as_cooldowns(42)


class TestTracker:
    def test_blocks_until_window_passes(self) -> None:
        clock = FakeClock()
        tracker = CooldownTracker(clock=clock)
        rule = Cooldown(1, 5.0)
        tracker.acquire([(rule, "u1")], "ping")
        with pytest.raises(CooldownError) as info:
            tracker.acquire([(rule, "u1")], "ping")
        assert info.value.retry_after == pytest.approx(5.0)
        assert info.value.scope == "user"
        clock._now += 2.0
        with pytest.raises(CooldownError) as info2:
            tracker.acquire([(rule, "u1")], "ping")
        assert info2.value.retry_after == pytest.approx(3.0)
        clock._now += 3.0
        tracker.acquire([(rule, "u1")], "ping")

    def test_sliding_window_with_rate(self) -> None:
        clock = FakeClock()
        tracker = CooldownTracker(clock=clock)
        rule = Cooldown(3, 10.0)
        for _ in range(3):
            tracker.acquire([(rule, "k")], "c")
            clock._now += 1.0
        with pytest.raises(CooldownError) as info:
            tracker.acquire([(rule, "k")], "c")
        assert info.value.retry_after == pytest.approx(7.0)

    def test_keys_and_commands_are_independent(self) -> None:
        tracker = CooldownTracker(clock=FakeClock())
        rule = Cooldown(1, 60.0)
        tracker.acquire([(rule, "a")], "ping")
        tracker.acquire([(rule, "b")], "ping")
        tracker.acquire([(rule, "a")], "other")
        with pytest.raises(CooldownError):
            tracker.acquire([(rule, "a")], "ping")

    def test_check_does_not_consume(self) -> None:
        tracker = CooldownTracker(clock=FakeClock())
        rule = Cooldown(1, 60.0)
        tracker.check([(rule, "a")], "ping")
        tracker.check([(rule, "a")], "ping")
        tracker.acquire([(rule, "a")], "ping")

    def test_acquire_is_all_or_nothing(self) -> None:
        tracker = CooldownTracker(clock=FakeClock())
        user = Cooldown(1, 60.0, "user")
        chat = Cooldown(1, 60.0, "chat")
        tracker.acquire([(chat, "room")], "c")
        with pytest.raises(CooldownError) as info:
            tracker.acquire([(user, "u9"), (chat, "room")], "c")
        assert info.value.scope == "chat"
        # u9's user bucket was NOT consumed by the failed attempt
        tracker.acquire([(user, "u9")], "c")

    def test_worst_wait_is_reported(self) -> None:
        clock = FakeClock()
        tracker = CooldownTracker(clock=clock)
        short = Cooldown(1, 5.0, "user")
        long = Cooldown(1, 50.0, "chat")
        tracker.acquire([(short, "u"), (long, "room")], "c")
        with pytest.raises(CooldownError) as info:
            tracker.check([(short, "u"), (long, "room")], "c")
        assert info.value.retry_after == pytest.approx(50.0)

    def test_reset(self) -> None:
        tracker = CooldownTracker(clock=FakeClock())
        rule = Cooldown(1, 60.0)
        tracker.acquire([(rule, "a")], "x")
        tracker.acquire([(rule, "a")], "y")
        tracker.reset("x")
        tracker.acquire([(rule, "a")], "x")
        with pytest.raises(CooldownError):
            tracker.acquire([(rule, "a")], "y")
        tracker.reset()
        assert len(tracker) == 0

    def test_memory_is_bounded_by_lru_eviction(self) -> None:
        tracker = CooldownTracker(max_keys=100, clock=FakeClock())
        rule = Cooldown(1, 3600.0)
        for i in range(5_000):
            tracker.acquire([(rule, f"user-{i}")], "c")
        assert len(tracker) == 100

    def test_recent_entries_survive_eviction(self) -> None:
        tracker = CooldownTracker(max_keys=3, clock=FakeClock())
        rule = Cooldown(1, 3600.0)
        for key in ("a", "b", "c", "d"):
            tracker.acquire([(rule, key)], "c")
        with pytest.raises(CooldownError):
            tracker.acquire([(rule, "d")], "c")  # newest is still tracked
        tracker.acquire([(rule, "a")], "c")  # oldest was evicted

    def test_max_keys_validation(self) -> None:
        with pytest.raises(ValueError, match="max_keys"):
            CooldownTracker(max_keys=0)

    @given(st.lists(st.tuples(st.integers(0, 20), st.floats(0, 3)), max_size=60))
    @settings(max_examples=100, deadline=None)
    def test_property_never_more_than_rate_per_window(
        self, events: list[tuple[int, float]]
    ) -> None:
        clock = FakeClock()
        tracker = CooldownTracker(clock=clock)
        rule = Cooldown(2, 5.0)
        allowed: list[float] = []
        for key, dt in events:
            clock._now += dt
            if key != 0:
                continue
            try:
                tracker.acquire([(rule, "k")], "c")
            except CooldownError:
                continue
            allowed.append(clock.monotonic())
        for i, t in enumerate(allowed):
            assert sum(1 for u in allowed[: i + 1] if t - u < 5.0) <= 2


class TestPolicies:
    async def test_require_roles_reads_only_the_event_role(self) -> None:
        policy = require_roles(101, 102)
        assert (await evaluate_policy(policy, ctx(101))).allowed
        assert (await evaluate_policy(policy, ctx(102))).allowed
        assert not (await evaluate_policy(policy, ctx(100))).allowed
        assert not (await evaluate_policy(policy, ctx(None))).allowed

    @pytest.mark.parametrize("role", [None, 0, 99, 103, -1, True, "101", 101.0])
    async def test_staff_denies_everything_else(self, role: Any) -> None:
        assert not (await evaluate_policy(require_staff(), ctx(role))).allowed

    @pytest.mark.parametrize("role", [100, 101, 102])
    async def test_staff_allows_staff_roles(self, role: int) -> None:
        assert (await evaluate_policy(require_staff(), ctx(role))).allowed

    async def test_missing_author_denies(self) -> None:
        assert not (await evaluate_policy(require_staff(), SimpleNamespace())).allowed

    def test_role_validation(self) -> None:
        for bad in ([], [True], ["101"], [1.5]):
            with pytest.raises(CommandRegistrationError):
                require_roles(*bad)

    async def test_allow_users(self) -> None:
        policy = allow_users("u1", "u2")
        assert (await evaluate_policy(policy, ctx(uid="u2"))).allowed
        assert not (await evaluate_policy(policy, ctx(uid="u3"))).allowed
        assert not (await evaluate_policy(policy, SimpleNamespace())).allowed
        with pytest.raises(CommandRegistrationError):
            allow_users()

    async def test_allow_users_accepts_interaction_style_contexts(self) -> None:
        interaction = SimpleNamespace(user=SimpleNamespace(uid="u1"))
        assert (await evaluate_policy(allow_users("u1"), interaction)).allowed

    async def test_allow_all_deny_all(self) -> None:
        assert (await evaluate_policy(AllowAll(), ctx())).allowed
        decision = await evaluate_policy(DenyAll(), ctx())
        assert not decision.allowed
        assert decision.reason == "disabled"

    async def test_combinators(self) -> None:
        staff = require_staff()
        vip = allow_users("vip")
        both = all_of(staff, vip)
        either = any_of(staff, vip)
        assert (await evaluate_policy(either, ctx(101, "x"))).allowed
        assert (await evaluate_policy(either, ctx(None, "vip"))).allowed
        assert not (await evaluate_policy(either, ctx(None, "x"))).allowed
        assert (await evaluate_policy(both, ctx(101, "vip"))).allowed
        assert not (await evaluate_policy(both, ctx(101, "x"))).allowed
        assert not (await evaluate_policy(all_of(), ctx(101))).allowed
        assert not (await evaluate_policy(any_of(), ctx(101))).allowed

    async def test_plain_callables_sync_and_async(self) -> None:
        assert (await evaluate_policy(lambda c: True, ctx())).allowed

        async def async_policy(c: Any) -> bool:
            return True

        assert (await evaluate_policy(async_policy, ctx())).allowed

    async def test_decision_objects_pass_through(self) -> None:
        deny = await evaluate_policy(lambda c: PermissionDecision.deny("nope"), ctx())
        assert (deny.allowed, deny.reason) == (False, "nope")
        assert bool(PermissionDecision.allow()) is True

    @pytest.mark.parametrize("value", [False, None, 0, 1, "yes", [], object()])
    async def test_anything_but_a_clear_allow_denies(self, value: Any) -> None:
        assert not (await evaluate_policy(lambda c: value, ctx())).allowed

    async def test_exceptions_deny_and_are_logged(self, caplog: pytest.LogCaptureFixture) -> None:
        def boom(c: Any) -> bool:
            raise RuntimeError("db is down: password=hunter2")

        with caplog.at_level("WARNING", logger="AnarchyBots.commands"):
            decision = await evaluate_policy(boom, ctx(101))
        assert not decision.allowed
        assert "RuntimeError" in caplog.text
        assert (
            "hunter2" not in caplog.text
        )  # exception text may hold secrets: only the type is logged

    async def test_non_callable_policy_denies(self) -> None:
        assert not (await evaluate_policy(42, ctx())).allowed

    async def test_cancellation_is_not_swallowed(self) -> None:
        import asyncio

        async def cancelled(c: Any) -> bool:
            raise asyncio.CancelledError

        with pytest.raises(asyncio.CancelledError):
            await evaluate_policy(cancelled, ctx())
