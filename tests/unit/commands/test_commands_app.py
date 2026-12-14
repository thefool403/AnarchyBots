"""End-to-end behaviour of CommandApp (routing, pipeline order, errors, hooks, dispatcher)."""

from __future__ import annotations

import logging
import re
from typing import Any

import pytest

from AnarchyBots.commands import (
    CommandApp,
    CommandContext,
    CommandError,
    CommandMessages,
    Cooldown,
    RestText,
    require_staff,
)
from AnarchyBots.config import EventConfig
from AnarchyBots.events import EventDispatcher
from AnarchyBots.testing.clock import FakeClock

BOT_ID = "6f1c2b9e-3d4a-4e5f-8a7b-1c2d3e4f5a6b"
STAFF_UID = "0a1b2c3d-4e5f-4a6b-8c7d-9e0f1a2b3c4d"
USER_UID = "11111111-2222-4333-8444-555555555555"


class TestBasics:
    async def test_ping_replies_quoting_the_trigger(self, app, client, make) -> None:
        @app.command("ping")
        async def ping(ctx: CommandContext) -> None:
            await ctx.reply("Pong!")

        assert await app.process_message(make.message("!ping")) is True
        (sent,) = client.messages.sent
        assert sent["content"] == "Pong!"
        assert sent["reply_to"] == "90210"
        assert sent["thread_id"] == "48213"

    async def test_non_commands_are_ignored(self, app, client, make) -> None:
        @app.command("ping")
        async def ping(ctx: CommandContext) -> None:
            await ctx.reply("Pong!")

        for text in ("hello", "ping", "!!!", "! ping", "!"):
            assert await app.process_message(make.message(text, command=None)) is False
        assert client.messages.sent == []

    async def test_unknown_command_is_silent_unless_a_handler_is_registered(
        self, app, client, make
    ) -> None:
        assert await app.process_message(make.message("!nope")) is False
        assert client.messages.sent == []
        seen: list[str] = []

        @app.on_unknown_command
        async def unknown(event: Any, name: str) -> None:
            seen.append(name)

        await app.process_message(make.message("!Nope now"))
        assert seen == ["nope"]

    async def test_aliases_and_case_insensitivity(self, app, client, make) -> None:
        @app.command("ping", aliases=["P"])
        async def ping(ctx: CommandContext) -> None:
            await ctx.reply(ctx.invoked_with)

        await app.process_message(make.message("!PING"))
        await app.process_message(make.message("!p"))
        assert client.messages.texts == ["ping", "p"]

    async def test_context_fields(self, app, make) -> None:
        captured: list[CommandContext] = []

        @app.command("who")
        async def who(ctx: CommandContext, n: int = 0) -> None:
            captured.append(ctx)

        event = make.message("!who 5", role=102, uid=USER_UID)
        await app.process_message(event)
        (ctx,) = captured
        assert ctx.author.role == 102
        assert ctx.author.uid == USER_UID
        assert ctx.thread_id == "48213"
        assert ctx.message_id == "90210"
        assert ctx.bot_id == BOT_ID
        assert ctx.prefix == "!"
        assert ctx.invoked_with == "who"
        assert ctx.command_name == "who"
        assert ctx.tokens == ("5",)
        assert ctx.raw_args == "5"
        assert ctx.args == (5,)
        assert ctx.event is event
        assert "who" in repr(ctx)

    async def test_state_is_per_invocation(self, app, make) -> None:
        states: list[dict[str, Any]] = []

        @app.command("s")
        async def s(ctx: CommandContext) -> None:
            ctx.state["n"] = len(states)
            states.append(ctx.state)

        await app.process_message(make.message("!s"))
        await app.process_message(make.message("!s"))
        assert states[0] is not states[1]

    async def test_sync_handlers_work(self, app, make) -> None:
        ran: list[int] = []

        @app.command("sync")
        def sync_handler(ctx: CommandContext, n: int) -> None:
            ran.append(n)

        await app.process_message(make.message("!sync 3"))
        assert ran == [3]


class TestDetection:
    async def test_server_parsed_command_wins_over_configured_prefixes(
        self, client, clock, make
    ) -> None:
        app = CommandApp(client, prefixes=("$",), clock=clock)
        ran: list[str] = []

        @app.command("ping")
        async def ping(ctx: CommandContext) -> None:
            ran.append(ctx.prefix)

        await app.process_message(make.message("!ping"))  # the server parsed it with "!"
        assert ran == ["!"]

    async def test_text_fallback_uses_configured_prefixes(self, client, clock, make) -> None:
        app = CommandApp(client, prefixes=("$", "!"), clock=clock)
        ran: list[str] = []

        @app.command("ping")
        async def ping(ctx: CommandContext, word: str = "") -> None:
            ran.append(f"{ctx.prefix}{ctx.invoked_with} {word}".strip())

        await app.process_message(make.message("$ping hi", command=None))
        await app.process_message(make.message("%ping", command=None))  # not configured
        assert ran == ["$ping hi"]

    async def test_slash_style_is_opt_in_application_level_parsing(
        self, client, clock, make
    ) -> None:
        plain = CommandApp(client, clock=clock)
        slash = CommandApp(client, enable_slash_style=True, clock=clock)
        ran: list[str] = []
        for app in (plain, slash):

            @app.command("ping")
            async def ping(ctx: CommandContext) -> None:
                ran.append(ctx.prefix)

        await plain.process_message(make.message("/ping", command=None))
        await slash.process_message(make.message("/ping", command=None))
        await slash.process_message(make.message("\\ping", command=None))
        assert ran == ["/", "\\"]

    async def test_server_text_is_retokenized_to_honour_quotes(self, app, make) -> None:
        got: list[tuple[str, ...]] = []

        @app.command("say")
        async def say(ctx: CommandContext, *words: str) -> None:
            got.append(words)

        await app.process_message(make.message("!say \"hello big world\" 'x y' z"))
        assert got == [("hello big world", "x y", "z")]

    async def test_command_name_from_server_is_validated(self, app, client, make) -> None:
        @app.command("ping")
        async def ping(ctx: CommandContext) -> None:
            await ctx.reply("x")

        weird = make.message("!ping", command={"name": "../ping", "args": [], "text": ""})
        assert await app.process_message(weird) is False

    async def test_edited_messages_do_not_run_commands_by_default(self, app, client, make) -> None:
        @app.command("ping")
        async def ping(ctx: CommandContext) -> None:
            await ctx.reply("Pong!")

        assert await app.process_message(make.message("!ping", edited=True)) is False
        assert client.messages.sent == []

    async def test_run_on_edit_opt_in(self, client, clock, make) -> None:
        app = CommandApp(client, run_on_edit=True, clock=clock)

        @app.command("ping")
        async def ping(ctx: CommandContext) -> None:
            await ctx.reply("Pong!")

        assert await app.process_message(make.message("!ping", edited=True)) is True
        assert client.messages.texts == ["Pong!"]

    async def test_events_for_another_bot_are_ignored(self, app, client, make) -> None:
        @app.command("ping")
        async def ping(ctx: CommandContext) -> None:
            await ctx.reply("Pong!")

        other = make.message("!ping", bot_id="aaaaaaaa-bbbb-4ccc-8ddd-eeeeeeeeeeee")
        assert await app.process_message(other) is False
        assert client.messages.sent == []


class TestArguments:
    async def test_typed_arguments_reach_the_handler(self, app, make) -> None:
        got: list[Any] = []

        @app.command("calc")
        async def calc(ctx: CommandContext, a: int, b: float = 1.5, *more: int) -> None:
            got.append((a, b, more))

        await app.process_message(make.message("!calc 2 3.5 4 5"))
        assert got == [(2, 3.5, (4, 5))]

    async def test_rest_text_argument(self, app, make) -> None:
        got: list[Any] = []

        @app.command("announce")
        async def announce(ctx: CommandContext, channel: str, text: RestText) -> None:
            got.append((channel, text))

        await app.process_message(make.message("!announce news  big   update  "))
        assert got == [("news", "big   update")]

    async def test_usage_error_replies_with_usage_and_skips_the_handler(
        self, app, client, make
    ) -> None:
        ran: list[int] = []

        @app.command("add")
        async def add(ctx: CommandContext, a: int, b: int) -> None:
            ran.append(1)

        await app.process_message(make.message("!add x 1"))
        await app.process_message(make.message("!add 1"))
        await app.process_message(make.message("!add 1 2 3"))
        assert ran == []
        first, second, third = client.messages.texts
        assert first is not None
        assert "'a' must be a whole number" in first
        assert first.endswith("Usage: !add <a> <b>")
        assert second is not None
        assert "Missing argument 'b'" in second
        assert third is not None
        assert "Too many arguments" in third

    async def test_the_offending_value_is_never_echoed_back(self, app, client, make) -> None:
        @app.command("add")
        async def add(ctx: CommandContext, a: int) -> None: ...

        await app.process_message(make.message("!add HOSTILE-VALUE-123"))
        assert client.messages.texts[0] is not None
        assert "HOSTILE" not in client.messages.texts[0]

    async def test_unterminated_quote_replies_usage(self, app, client, make) -> None:
        @app.command("say")
        async def say(ctx: CommandContext, text: str) -> None: ...

        await app.process_message(make.message('!say "oops'))
        assert "never closed" in (client.messages.texts[0] or "")

    async def test_usage_replies_can_be_disabled(self, client, clock, make) -> None:
        app = CommandApp(client, reply_on_usage_error=False, clock=clock)

        @app.command("add")
        async def add(ctx: CommandContext, a: int) -> None: ...

        await app.process_message(make.message("!add x"))
        assert client.messages.sent == []

    async def test_custom_messages(self, client, clock, make) -> None:
        app = CommandApp(
            client,
            clock=clock,
            messages=CommandMessages(usage="Uso: {usage} ({error})", denied="No puedes."),
            notice_cooldowns=None,
        )

        @app.command("add")
        async def add(ctx: CommandContext, a: int) -> None: ...

        @app.command("sec", permissions=require_staff())
        async def sec(ctx: CommandContext) -> None: ...

        await app.process_message(make.message("!add x"))
        await app.process_message(make.message("!sec", role=None))
        assert client.messages.texts[0].startswith("Uso: !add <a>")
        assert client.messages.texts[1] == "No puedes."


class TestCooldownsAndPermissions:
    async def test_cooldown_replies_then_recovers(self, app, client, clock, make) -> None:
        ran: list[int] = []

        @app.command("c", cooldown=Cooldown(1, 5.0))
        async def c(ctx: CommandContext) -> None:
            ran.append(1)

        await app.process_message(make.message("!c"))
        await app.process_message(make.message("!c"))
        assert ran == [1]
        assert client.messages.texts == ["Please wait 5.0 s before using this again."]
        clock._now += 5.0
        await app.process_message(make.message("!c"))
        assert ran == [1, 1]

    async def test_cooldown_scopes(self, app, make) -> None:
        ran: list[str] = []

        @app.command("u", cooldown=Cooldown(1, 60.0, "user"))
        async def u(ctx: CommandContext) -> None:
            ran.append("u:" + ctx.author.uid[:2])

        @app.command("ch", cooldown=Cooldown(1, 60.0, "chat"))
        async def ch(ctx: CommandContext) -> None:
            ran.append("ch:" + ctx.thread_id)

        @app.command("b", cooldown=Cooldown(1, 60.0, "bot"))
        async def b(ctx: CommandContext) -> None:
            ran.append("b")

        for uid in (STAFF_UID, USER_UID, STAFF_UID):
            await app.process_message(make.message("!u", uid=uid))
        await app.process_message(make.message("!ch", thread="1"))
        await app.process_message(make.message("!ch", thread="2"))
        await app.process_message(make.message("!ch", thread="1"))
        await app.process_message(make.message("!b", uid=STAFF_UID))
        await app.process_message(make.message("!b", uid=USER_UID))
        assert ran == ["u:0a", "u:11", "ch:1", "ch:2", "b"]

    async def test_invalid_arguments_and_denials_do_not_burn_the_cooldown(self, app, make) -> None:
        ran: list[int] = []

        @app.command("n", cooldown=Cooldown(1, 60.0), permissions=require_staff())
        async def n(ctx: CommandContext, v: int) -> None:
            ran.append(v)

        await app.process_message(make.message("!n x"))  # usage error
        await app.process_message(make.message("!n 1", role=None))  # denied
        await app.process_message(make.message("!n 2"))  # first real use
        assert ran == [2]

    async def test_cooldown_replies_can_be_disabled(self, client, clock, make) -> None:
        app = CommandApp(client, reply_on_cooldown=False, clock=clock)

        @app.command("c", cooldown=Cooldown(1, 60.0))
        async def c(ctx: CommandContext) -> None: ...

        await app.process_message(make.message("!c"))
        await app.process_message(make.message("!c"))
        assert client.messages.sent == []

    async def test_staff_only_command(self, app, client, make) -> None:
        ran: list[str] = []

        @app.command("ban", permissions=require_staff())
        async def ban(ctx: CommandContext) -> None:
            ran.append(ctx.author.uid)

        await app.process_message(make.message("!ban", role=None, uid=USER_UID))
        await app.process_message(make.message("!ban", role=101, uid=STAFF_UID))
        assert ran == [STAFF_UID]
        assert client.messages.texts == ["You are not allowed to use this command."]

    async def test_denied_replies_can_be_disabled(self, client, clock, make) -> None:
        app = CommandApp(client, reply_on_denied=False, clock=clock)

        @app.command("ban", permissions=require_staff())
        async def ban(ctx: CommandContext) -> None: ...

        await app.process_message(make.message("!ban", role=None))
        assert client.messages.sent == []

    async def test_app_wide_default_policy_applies_to_every_command(
        self, client, clock, make
    ) -> None:
        app = CommandApp(client, permissions=require_staff(), clock=clock)
        ran: list[str] = []

        @app.command("a")
        async def a(ctx: CommandContext) -> None:
            ran.append("a")

        await app.process_message(make.message("!a", role=None))
        await app.process_message(make.message("!a", role=100))
        assert ran == ["a"]

    async def test_async_policy_may_consult_application_state(self, app, make) -> None:
        banned = {USER_UID}

        async def not_banned(ctx: Any) -> bool:
            return ctx.author.uid not in banned

        ran: list[str] = []

        @app.command("x", permissions=not_banned)
        async def x(ctx: CommandContext) -> None:
            ran.append(ctx.author.uid)

        await app.process_message(make.message("!x", uid=USER_UID))
        await app.process_message(make.message("!x", uid=STAFF_UID))
        assert ran == [STAFF_UID]

    async def test_policy_that_raises_fails_closed(self, app, client, make) -> None:
        def boom(ctx: Any) -> bool:
            raise RuntimeError("db down")

        ran: list[int] = []

        @app.command("x", permissions=boom)
        async def x(ctx: CommandContext) -> None:
            ran.append(1)

        await app.process_message(make.message("!x"))
        assert ran == []
        assert client.messages.texts == ["You are not allowed to use this command."]


class TestGroups:
    async def test_subcommands_and_group_handler(self, app, client, make) -> None:
        ran: list[Any] = []

        @app.group("mod", aliases=["m"])
        async def mod(ctx: CommandContext) -> None:
            ran.append("group")

        @mod.command("warn")
        async def warn(ctx: CommandContext, who: str, reason: RestText = "none") -> None:
            ran.append((ctx.command_name, who, reason))

        await app.process_message(make.message("!mod warn bob being rude"))
        await app.process_message(make.message("!M WARN carol"))
        await app.process_message(make.message("!mod"))
        assert ran == [("mod warn", "bob", "being rude"), ("mod warn", "carol", "none"), "group"]

    async def test_group_without_handler_shows_its_subcommands(self, app, client, make) -> None:
        from AnarchyBots.commands import Group

        mod = app.add_command(Group(None, name="mod", description="Moderation tools"))
        assert isinstance(mod, Group)

        @mod.command("warn", description="Warn someone")
        async def warn(ctx: CommandContext, who: str) -> None: ...

        await app.process_message(make.message("!mod"))
        text = client.messages.texts[0] or ""
        assert "Subcommands: warn" in text
        assert "Moderation tools" in text

    async def test_unknown_subcommand_lists_choices(self, app, client, make) -> None:
        @app.group("mod")
        async def mod(ctx: CommandContext) -> None: ...

        @mod.command("warn")
        async def warn(ctx: CommandContext) -> None: ...

        @mod.command("secret", hidden=True)
        async def secret(ctx: CommandContext) -> None: ...

        await app.process_message(make.message("!mod nope"))
        text = client.messages.texts[0] or ""
        assert "Available: warn" in text
        assert "secret" not in text
        assert "!mod" in text

    async def test_group_permissions_are_inherited_and_do_not_leak(self, app, client, make) -> None:
        ran: list[str] = []

        @app.group("admin", permissions=require_staff())
        async def admin(ctx: CommandContext) -> None: ...

        @admin.command("purge")
        async def purge(ctx: CommandContext) -> None:
            ran.append("purge")

        await app.process_message(make.message("!admin purge", role=None))
        await app.process_message(make.message("!admin nonsense", role=None))
        await app.process_message(make.message("!admin purge", role=101))
        assert ran == ["purge"]
        # a non-staff member learns nothing about subcommands: both attempts are plain denials
        assert client.messages.texts == ["You are not allowed to use this command."] * 2

    async def test_nested_groups(self, app, make) -> None:
        ran: list[Any] = []

        @app.group("a")
        async def a(ctx: CommandContext) -> None: ...

        @a.group("b")
        async def b(ctx: CommandContext) -> None: ...

        @b.command("c")
        async def c(ctx: CommandContext, n: int) -> None:
            ran.append((ctx.command_name, n))

        await app.process_message(make.message("!a b c 7"))
        assert ran == [("a b c", 7)]


class TestHooksAndErrors:
    async def test_hook_order_and_after_runs_on_failure(self, app, make) -> None:
        order: list[str] = []

        @app.before_invoke
        async def before(ctx: CommandContext) -> None:
            order.append("before")

        @app.after_invoke
        async def after(ctx: CommandContext) -> None:
            order.append("after")

        @app.command("ok")
        async def ok(ctx: CommandContext) -> None:
            order.append("handler")

        @app.command("bad")
        async def bad(ctx: CommandContext) -> None:
            order.append("bad")
            raise RuntimeError("boom")

        await app.process_message(make.message("!ok"))
        with pytest.raises(RuntimeError):
            await app.process_message(make.message("!bad"))
        assert order == ["before", "handler", "after", "before", "bad", "after"]

    async def test_failing_before_hook_aborts_the_handler(self, app, make) -> None:
        ran: list[int] = []

        @app.before_invoke
        def before(ctx: CommandContext) -> None:
            raise RuntimeError("no")

        @app.command("x")
        async def x(ctx: CommandContext) -> None:
            ran.append(1)

        with pytest.raises(RuntimeError):
            await app.process_message(make.message("!x"))
        assert ran == []

    async def test_failing_after_hook_is_logged_not_raised(self, app, make, caplog) -> None:
        @app.after_invoke
        async def after(ctx: CommandContext) -> None:
            raise RuntimeError("secret detail")

        @app.command("x")
        async def x(ctx: CommandContext) -> None: ...

        with caplog.at_level(logging.WARNING, logger="AnarchyBots.commands"):
            await app.process_message(make.message("!x"))
        assert "after_invoke hook raised RuntimeError" in caplog.text
        assert "secret detail" not in caplog.text

    async def test_unexpected_errors_are_reraised_for_the_dispatcher(
        self, app, make, caplog
    ) -> None:
        @app.command("x")
        async def x(ctx: CommandContext) -> None:
            raise ValueError("private chat text")

        with caplog.at_level(logging.ERROR, logger="AnarchyBots.commands"):
            with pytest.raises(ValueError, match="private chat text"):
                await app.process_message(make.message("!x"))
        assert "command x failed with ValueError" in caplog.text
        assert "private chat text" not in caplog.text

    async def test_command_error_handler_then_global_handlers(self, app, client, make) -> None:
        calls: list[str] = []

        @app.command("x")
        async def x(ctx: CommandContext) -> None:
            raise ValueError("boom")

        @x.error
        async def local(ctx: CommandContext, exc: BaseException) -> bool:
            calls.append("local")
            return False

        @app.error_handler
        async def first(ctx: Any, exc: BaseException) -> None:
            calls.append("first")

        @app.error_handler
        def second(ctx: Any, exc: BaseException) -> bool:
            calls.append("second")
            return True

        await app.process_message(make.message("!x"))  # handled: does not raise
        assert calls == ["local", "first", "second"]

    async def test_error_handlers_see_usage_errors(self, app, client, make) -> None:
        seen: list[type[BaseException]] = []

        @app.command("x")
        async def x(ctx: CommandContext, n: int) -> None: ...

        @app.error_handler
        async def handler(ctx: Any, exc: BaseException) -> bool:
            seen.append(type(exc))
            return True

        await app.process_message(make.message("!x nope"))
        assert [t.__name__ for t in seen] == ["UsageError"]
        assert client.messages.sent == []  # handled: no default reply

    async def test_a_raising_error_handler_is_isolated(self, app, make, caplog) -> None:
        @app.command("x")
        async def x(ctx: CommandContext) -> None:
            raise ValueError("boom")

        @app.error_handler
        async def bad(ctx: Any, exc: BaseException) -> bool:
            raise RuntimeError("handler bug")

        with caplog.at_level(logging.WARNING, logger="AnarchyBots.commands"):
            with pytest.raises(ValueError, match="boom"):
                await app.process_message(make.message("!x"))
        assert "error handler raised RuntimeError" in caplog.text

    async def test_configured_internal_error_reply(self, client, clock, make) -> None:
        app = CommandApp(
            client, clock=clock, messages=CommandMessages(internal_error="Something broke.")
        )

        @app.command("x")
        async def x(ctx: CommandContext) -> None:
            raise ValueError("boom")

        with pytest.raises(ValueError):
            await app.process_message(make.message("!x"))
        assert client.messages.texts == ["Something broke."]

    async def test_a_failing_reply_is_logged_not_raised(self, app, client, make, caplog) -> None:
        client.messages.fail_send = ConnectionError("down")

        @app.command("x")
        async def x(ctx: CommandContext, n: int) -> None: ...

        with caplog.at_level(logging.WARNING, logger="AnarchyBots.commands"):
            assert await app.process_message(make.message("!x nope")) is True
        assert "could not send a command reply (ConnectionError)" in caplog.text

    async def test_reply_without_a_client_is_a_clear_error(self, make) -> None:
        app = CommandApp(None)

        @app.command("x")
        async def x(ctx: CommandContext) -> None:
            await ctx.reply("hi")

        with pytest.raises(CommandError, match="no client"):
            await app.process_message(make.message("!x"))

    async def test_set_client_binds_later(self, client, make) -> None:
        app = CommandApp(None)

        @app.command("x")
        async def x(ctx: CommandContext) -> None:
            await ctx.reply("hi")

        app.set_client(client)
        await app.process_message(make.message("!x"))
        assert client.messages.texts == ["hi"]


class TestReplies:
    async def test_idempotency_keys_are_stable_per_event_and_distinct_per_reply(
        self, app, client, make
    ) -> None:
        @app.command("two")
        async def two(ctx: CommandContext) -> None:
            await ctx.reply("one")
            await ctx.reply("two")

        event = make.message("!two", event_id="7c8d9e0f-1a2b-4c3d-8e4f-0000000000aa")
        await app.process_message(event)
        await app.process_message(event)  # redelivery of the same event
        keys = [s["idempotency_key"] for s in client.messages.sent]
        assert keys[0] == keys[2]
        assert keys[1] == keys[3]
        assert keys[0] != keys[1]
        for key in keys:
            assert re.fullmatch(r"[A-Za-z0-9_-]{1,64}", key)

    async def test_idempotent_replies_can_be_disabled(self, client, clock, make) -> None:
        app = CommandApp(client, idempotent_replies=False, clock=clock)

        @app.command("x")
        async def x(ctx: CommandContext) -> None:
            await ctx.reply("hi")

        await app.process_message(make.message("!x"))
        assert client.messages.sent[0]["idempotency_key"] is None

    async def test_send_does_not_quote_and_forwards_rich_content(self, app, client, make) -> None:
        @app.command("x")
        async def x(ctx: CommandContext) -> None:
            await ctx.send("plain")
            await ctx.reply(None, buttons=["b1"], embed="EMB", image="https://img")

        await app.process_message(make.message("!x"))
        plain, rich = client.messages.sent
        assert plain["reply_to"] is None
        assert rich["content"] is None
        assert (rich["buttons"], rich["embed"], rich["image"]) == (["b1"], "EMB", "https://img")
        assert rich["reply_to"] == "90210"


class TestMiddlewareIntegration:
    async def test_command_middleware_wraps_the_whole_pipeline(self, app, make) -> None:
        order: list[str] = []

        async def outer(ctx: CommandContext, call_next: Any) -> None:
            order.append("outer-in")
            await call_next(ctx)
            order.append("outer-out")

        async def inner(ctx: CommandContext, call_next: Any) -> None:
            order.append("inner-in")
            await call_next(ctx)
            order.append("inner-out")

        app.use(outer)
        app.use(inner)

        @app.command("x")
        async def x(ctx: CommandContext) -> None:
            order.append("handler")

        await app.process_message(make.message("!x"))
        assert order == ["outer-in", "inner-in", "handler", "inner-out", "outer-out"]

    async def test_middleware_can_veto_before_permissions_and_handler(self, app, make) -> None:
        ran: list[int] = []

        async def veto(ctx: CommandContext, call_next: Any) -> None:
            return None

        app.use(veto)

        @app.command("x")
        async def x(ctx: CommandContext) -> None:
            ran.append(1)

        assert await app.process_message(make.message("!x")) is True
        assert ran == []


class TestDispatcherIntegration:
    async def test_attach_handles_messages_and_buttons_through_a_real_dispatcher(
        self, client, clock, make
    ) -> None:
        app = CommandApp(client, clock=clock)
        pressed: list[str] = []

        @app.command("ping")
        async def ping(ctx: CommandContext) -> None:
            await ctx.reply("Pong!", buttons=["again"])

        @app.button("again")
        async def again(ctx: Any) -> None:
            pressed.append(ctx.user.nickname)

        dispatcher = EventDispatcher(EventConfig(), bot_id=BOT_ID, clock=clock)
        app.attach(dispatcher)
        async with dispatcher:
            await dispatcher.submit(make.message("!ping"))
            await dispatcher.submit(make.interaction("again"))
            assert await dispatcher.wait_idle(timeout=30)
        assert client.messages.texts == ["Pong!"]
        assert pressed == ["Bo"]

    async def test_redelivered_events_run_once(self, client, clock, make) -> None:
        app = CommandApp(client, clock=clock)
        count: list[int] = []

        @app.command("ping")
        async def ping(ctx: CommandContext) -> None:
            count.append(1)

        dispatcher = EventDispatcher(EventConfig(), bot_id=BOT_ID, clock=clock)
        app.attach(dispatcher)
        event = make.message("!ping")
        async with dispatcher:
            assert await dispatcher.submit(event) == "accepted"
            assert await dispatcher.submit(event) == "duplicate"
            await dispatcher.wait_idle(timeout=30)
        assert count == [1]

    async def test_handler_failures_reach_the_dispatcher_error_hooks(
        self, client, clock, make
    ) -> None:
        app = CommandApp(client, clock=clock)

        @app.command("boom")
        async def boom(ctx: CommandContext) -> None:
            raise RuntimeError("x")

        reports: list[str] = []
        dispatcher = EventDispatcher(EventConfig(), bot_id=BOT_ID, clock=clock)
        dispatcher.add_error_hook(lambda err: reports.append(err.kind))
        app.attach(dispatcher)
        async with dispatcher:
            await dispatcher.submit(make.message("!boom"))
            await dispatcher.wait_idle(timeout=30)
        assert reports == ["handler"]

    async def test_attach_registers_edited_only_when_enabled_and_detach_works(
        self, client, clock, make
    ) -> None:
        for run_on_edit in (False, True):
            app = CommandApp(client, run_on_edit=run_on_edit, clock=clock)
            registered: list[tuple[str, ...]] = []

            class Fake:
                bot_id = BOT_ID

                def add_handler(self, handler: Any, *types: str, filter: Any = None) -> str:  # noqa: A002
                    registered.append(types)  # noqa: B023
                    return "reg"

                def remove_handler(self, registration: Any) -> bool:
                    return registration == "reg"

            fake = Fake()
            app.attach(fake)
            assert ("message.edited" in registered[0]) is run_on_edit
            assert app.bot_id == BOT_ID  # adopted from the dispatcher
            assert app.detach(fake) is True
            assert app.detach(fake) is False

    async def test_handle_event_ignores_unrelated_event_types(self, app, client) -> None:
        from AnarchyBots.events import parse_event

        await app.handle_event(
            parse_event(
                {
                    "type": "ping",
                    "eventId": "7c8d9e0f-1a2b-4c3d-8e4f-000000000013",
                    "eventTime": "2026-11-11T12:00:00.000Z",
                    "botId": BOT_ID,
                }
            )
        )
        assert client.messages.sent == []


class TestInvokedWithFakeClockIsolation:
    async def test_two_apps_do_not_share_state(self, client, make) -> None:
        a = CommandApp(client, clock=FakeClock())
        b = CommandApp(client, clock=FakeClock())
        ran: list[str] = []

        @a.command("x", cooldown=Cooldown(1, 60.0))
        async def xa(ctx: CommandContext) -> None:
            ran.append("a")

        @b.command("x", cooldown=Cooldown(1, 60.0))
        async def xb(ctx: CommandContext) -> None:
            ran.append("b")

        await a.process_message(make.message("!x"))
        await b.process_message(make.message("!x"))  # b's cooldown is its own
        await a.process_message(make.message("!x"))  # a's is exhausted
        assert ran == ["a", "b"]
        assert b.get_command("help") is not a.get_command("help")
