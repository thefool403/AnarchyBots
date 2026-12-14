"""Button routing and out-of-band authorization (a press carries no role)."""

from __future__ import annotations

import logging
from typing import Any

import pytest

from AnarchyBots.commands import (
    AllowListAuthorizer,
    ButtonRoute,
    ButtonRouter,
    CommandApp,
    CommandRegistrationError,
    InteractionContext,
    MessageOwnerRegistry,
    OwnerAuthorizer,
    PermissionDecision,
    is_valid_button_id,
)
from AnarchyBots.testing.clock import FakeClock

BOT_ID = "6f1c2b9e-3d4a-4e5f-8a7b-1c2d3e4f5a6b"
OWNER = "0a1b2c3d-4e5f-4a6b-8c7d-9e0f1a2b3c4d"
STRANGER = "11111111-2222-4333-8444-555555555555"


async def handler(ctx: Any) -> None: ...


class TestButtonIds:
    @pytest.mark.parametrize("good", ["a", "A-b_9", "x" * 32])
    def test_valid(self, good: str) -> None:
        assert is_valid_button_id(good)

    @pytest.mark.parametrize("bad", ["", "x" * 33, "a b", "a:b", "a/b", "ä", "a\n", None, 5, "*"])
    def test_invalid(self, bad: Any) -> None:
        assert not is_valid_button_id(bad)


class TestRouter:
    def test_exact_before_prefix_and_longest_prefix(self) -> None:
        router = ButtonRouter()
        exact = router.add(ButtonRoute("vote-yes", handler))
        short = router.add(ButtonRoute("vote-*", handler))
        long = router.add(ButtonRoute("vote-poll-*", handler))
        assert router.resolve("vote-yes") == (exact, "")
        assert router.resolve("vote-no") == (short, "no")
        assert router.resolve("vote-poll-42") == (long, "42")
        assert router.resolve("other") is None
        assert len(router) == 3
        assert set(router.routes()) == {exact, short, long}

    def test_invalid_pressed_ids_never_match(self) -> None:
        router = ButtonRouter()
        router.add(ButtonRoute("vote-*", handler))
        assert router.resolve("vote-" + "x" * 40) is None  # > 32 chars
        assert router.resolve("vote- ") is None
        assert router.resolve("vote-é") is None
        assert router.resolve("") is None

    @pytest.mark.parametrize("bad", ["", "a:b", "x" * 33, "a*b", "*", "**", "a b", "x" * 32 + "*"])
    def test_invalid_patterns(self, bad: str) -> None:
        with pytest.raises(CommandRegistrationError):
            ButtonRouter().add(ButtonRoute(bad, handler))

    def test_duplicates(self) -> None:
        router = ButtonRouter()
        router.add(ButtonRoute("a", handler))
        router.add(ButtonRoute("b-*", handler))
        with pytest.raises(CommandRegistrationError, match="already registered"):
            router.add(ButtonRoute("a", handler))
        with pytest.raises(CommandRegistrationError, match="already registered"):
            router.add(ButtonRoute("b-*", handler))

    def test_route_properties(self) -> None:
        wild = ButtonRoute("vote-*", handler)
        assert wild.wildcard
        assert wild.prefix == "vote-"
        assert wild.match("vote-3") == "3"
        assert wild.match("nope") is None
        exact = ButtonRoute("go", handler)
        assert not exact.wildcard
        assert exact.match("go") == ""
        assert exact.match("gone") is None


class TestRouting:
    async def test_public_route_receives_the_press(self, app, make) -> None:
        seen: list[Any] = []

        @app.button("again")
        async def again(ctx: InteractionContext) -> None:
            seen.append((ctx.button_id, ctx.route, ctx.suffix, ctx.user.uid, ctx.message_id))

        assert await app.process_interaction(make.interaction("again")) is True
        assert seen == [("again", "again", "", STRANGER, "90211")]

    async def test_prefix_route_exposes_the_suffix(self, app, make) -> None:
        seen: list[str] = []

        @app.button("vote-*")
        async def vote(ctx: InteractionContext) -> None:
            seen.append(ctx.suffix)

        await app.process_interaction(make.interaction("vote-42"))
        assert seen == ["42"]

    async def test_unmatched_press_is_ignored(self, app, make) -> None:
        assert await app.process_interaction(make.interaction("nothing")) is False

    async def test_press_for_another_bot_is_ignored(self, app, make) -> None:
        @app.button("x")
        async def x(ctx: InteractionContext) -> None:
            raise AssertionError("must not run")

        other = make.interaction("x", bot_id="aaaaaaaa-bbbb-4ccc-8ddd-eeeeeeeeeeee")
        assert await app.process_interaction(other) is False

    async def test_reply_and_remove_buttons(self, app, client, make) -> None:
        @app.button("done")
        async def done(ctx: InteractionContext) -> None:
            await ctx.reply(f"thanks {ctx.user.nickname}")
            await ctx.remove_buttons()
            await ctx.remove_buttons(["a", "b"])

        await app.process_interaction(make.interaction("done"))
        assert client.messages.texts == ["thanks Bo"]
        assert client.messages.sent[0]["reply_to"] == "90211"
        assert client.messages.edits == [
            {"thread_id": "48213", "message_id": "90211", "remove_buttons": True},
            {"thread_id": "48213", "message_id": "90211", "remove_buttons": ["a", "b"]},
        ]

    async def test_handler_exceptions_propagate(self, app, make) -> None:
        @app.button("x")
        async def x(ctx: InteractionContext) -> None:
            raise RuntimeError("boom")

        with pytest.raises(RuntimeError):
            await app.process_interaction(make.interaction("x"))

    async def test_interaction_middleware(self, app, make) -> None:
        order: list[str] = []

        async def mw(ctx: InteractionContext, call_next: Any) -> None:
            order.append("in")
            await call_next(ctx)
            order.append("out")

        app.use_interaction(mw)

        @app.button("x")
        async def x(ctx: InteractionContext) -> None:
            order.append("handler")

        await app.process_interaction(make.interaction("x"))
        assert order == ["in", "handler", "out"]

    def test_interaction_repr(self, app, make) -> None:
        ctx = InteractionContext(
            app=app, event=make.interaction("x"), client=None, route="x", suffix=""
        )
        assert "route='x'" in repr(ctx)


class TestPrivilegedRoutes:
    def test_privileged_without_any_authorizer_refuses_to_attach(self, app) -> None:
        @app.button("close", privileged=True)
        async def close(ctx: InteractionContext) -> None: ...

        with pytest.raises(CommandRegistrationError, match="InteractionAuthorizer"):
            app.validate()

        class Dispatcher:
            def add_handler(self, *a: Any, **k: Any) -> str:
                raise AssertionError("must not attach")

            def remove_handler(self, r: Any) -> bool:
                return False

        with pytest.raises(CommandRegistrationError):
            app.attach(Dispatcher())

    def test_an_app_level_authorizer_satisfies_validation(self, client, clock) -> None:
        app = CommandApp(client, clock=clock, interaction_authorizer=AllowListAuthorizer([OWNER]))

        @app.button("close", privileged=True)
        async def close(ctx: InteractionContext) -> None: ...

        app.validate()

    async def test_privileged_press_without_authorizer_is_denied_at_runtime(
        self, app, client, make, caplog
    ) -> None:
        ran: list[int] = []

        @app.button("close", privileged=True)
        async def close(ctx: InteractionContext) -> None:
            ran.append(1)

        with caplog.at_level(logging.ERROR, logger="AnarchyBots.commands"):
            await app.process_interaction(make.interaction("close", uid=OWNER))
        assert ran == []
        assert "no authorizer" in caplog.text

    async def test_allowlist_authorizer(self, app, make) -> None:
        ran: list[str] = []

        @app.button("close", privileged=True, authorizer=AllowListAuthorizer([OWNER]))
        async def close(ctx: InteractionContext) -> None:
            ran.append(ctx.user.uid)

        await app.process_interaction(make.interaction("close", uid=STRANGER))
        await app.process_interaction(make.interaction("close", uid=OWNER))
        assert ran == [OWNER]

    async def test_owner_authorizer_with_registry(self, app, make) -> None:
        registry = MessageOwnerRegistry()
        registry.bind("90211", OWNER)
        ran: list[str] = []

        @app.button("close", privileged=True, authorizer=OwnerAuthorizer(registry))
        async def close(ctx: InteractionContext) -> None:
            ran.append(ctx.user.uid)

        await app.process_interaction(make.interaction("close", uid=STRANGER, message_id="90211"))
        await app.process_interaction(make.interaction("close", uid=OWNER, message_id="90999"))
        await app.process_interaction(make.interaction("close", uid=OWNER, message_id="90211"))
        assert ran == [OWNER]

    async def test_raising_authorizer_denies(self, app, make) -> None:
        def broken(ctx: Any) -> bool:
            raise RuntimeError("db down")

        ran: list[int] = []

        @app.button("close", privileged=True, authorizer=broken)
        async def close(ctx: InteractionContext) -> None:
            ran.append(1)

        await app.process_interaction(make.interaction("close"))
        assert ran == []

    @pytest.mark.parametrize("value", [False, None, 1, "yes", object()])
    async def test_non_boolean_authorizer_results_deny(self, app, make, value: Any) -> None:
        ran: list[int] = []

        @app.button("close", privileged=True, authorizer=lambda ctx: value)
        async def close(ctx: InteractionContext) -> None:
            ran.append(1)

        await app.process_interaction(make.interaction("close"))
        assert ran == []

    async def test_denied_presses_are_silent_by_default_and_notify_hooks(
        self, app, client, make
    ) -> None:
        denied: list[PermissionDecision] = []

        @app.on_interaction_denied
        async def on_denied(ctx: InteractionContext, decision: PermissionDecision) -> None:
            denied.append(decision)

        @app.button("close", privileged=True, authorizer=AllowListAuthorizer([OWNER]))
        async def close(ctx: InteractionContext) -> None: ...

        await app.process_interaction(make.interaction("close", uid=STRANGER))
        assert client.messages.sent == []
        assert [d.allowed for d in denied] == [False]
        assert denied[0].reason == "user not allowed"

    async def test_denied_presses_can_reply(self, client, clock, make) -> None:
        app = CommandApp(client, reply_on_interaction_denied=True, clock=clock)

        @app.button("close", privileged=True, authorizer=AllowListAuthorizer([OWNER]))
        async def close(ctx: InteractionContext) -> None: ...

        await app.process_interaction(make.interaction("close", uid=STRANGER))
        assert client.messages.texts == ["You are not allowed to use this button."]

    async def test_a_raising_denied_hook_is_isolated(self, app, make, caplog) -> None:
        @app.on_interaction_denied
        async def bad(ctx: InteractionContext, decision: PermissionDecision) -> None:
            raise RuntimeError("x")

        @app.button("close", privileged=True, authorizer=AllowListAuthorizer([OWNER]))
        async def close(ctx: InteractionContext) -> None: ...

        with caplog.at_level(logging.WARNING, logger="AnarchyBots.commands"):
            await app.process_interaction(make.interaction("close", uid=STRANGER))
        assert "interaction-denied handler raised RuntimeError" in caplog.text

    async def test_the_pressed_label_and_nickname_grant_nothing(self, app, make) -> None:
        ran: list[int] = []

        @app.button("close", privileged=True, authorizer=AllowListAuthorizer([OWNER]))
        async def close(ctx: InteractionContext) -> None:
            ran.append(1)

        await app.process_interaction(make.interaction("close", uid=STRANGER, nickname="Owner"))
        await app.process_interaction(make.interaction("close", uid=STRANGER, nickname="Admin"))
        assert ran == []


class TestOwnerRegistry:
    def test_bind_lookup_forget(self) -> None:
        registry = MessageOwnerRegistry()
        registry.bind("1", "u")
        assert registry.owner_of("1") == "u"
        assert registry.owner_of("2") is None
        registry.forget("1")
        assert registry.owner_of("1") is None
        assert len(registry) == 0

    def test_entries_expire(self) -> None:
        clock = FakeClock()
        registry = MessageOwnerRegistry(ttl=60.0, clock=clock)
        registry.bind("1", "u")
        clock._now += 59.0
        assert registry.owner_of("1") == "u"
        clock._now += 2.0
        assert registry.owner_of("1") is None
        assert len(registry) == 0

    def test_memory_is_bounded(self) -> None:
        registry = MessageOwnerRegistry(max_entries=50, clock=FakeClock())
        for i in range(2_000):
            registry.bind(str(i), "u")
        assert len(registry) == 50
        assert registry.owner_of("1999") == "u"
        assert registry.owner_of("0") is None

    def test_rebinding_moves_to_newest(self) -> None:
        registry = MessageOwnerRegistry(max_entries=2, clock=FakeClock())
        registry.bind("1", "a")
        registry.bind("2", "b")
        registry.bind("1", "c")
        registry.bind("3", "d")
        assert registry.owner_of("1") == "c"
        assert registry.owner_of("2") is None

    def test_validation(self) -> None:
        with pytest.raises(ValueError, match="max_entries"):
            MessageOwnerRegistry(max_entries=0)
        with pytest.raises(ValueError, match="ttl"):
            MessageOwnerRegistry(ttl=0)
