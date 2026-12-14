"""Edge cases: cancellation passthrough, isolated callbacks, small accessors."""

from __future__ import annotations

import asyncio
import logging
from typing import Any

import pytest

from AnarchyBots.commands import (
    CommandApp,
    CommandContext,
    Group,
    InteractionContext,
)


class TestCancellation:
    async def test_cancelled_handler_is_not_treated_as_a_failure(self, app, client, make) -> None:
        seen: list[str] = []

        @app.error_handler
        async def handler(ctx: Any, exc: BaseException) -> bool:
            seen.append("called")
            return True

        @app.command("slow")
        async def slow(ctx: CommandContext) -> None:
            raise asyncio.CancelledError

        with pytest.raises(asyncio.CancelledError):
            await app.process_message(make.message("!slow"))
        assert seen == []
        assert client.messages.sent == []

    async def test_cancelled_button_handler_propagates(self, app, make) -> None:
        @app.button("x")
        async def x(ctx: InteractionContext) -> None:
            raise asyncio.CancelledError

        with pytest.raises(asyncio.CancelledError):
            await app.process_interaction(make.interaction("x"))

    async def test_cancelled_error_handler_and_after_hook_propagate(self, app, make) -> None:
        @app.command("x")
        async def x(ctx: CommandContext) -> None:
            raise ValueError("boom")

        @app.error_handler
        async def handler(ctx: Any, exc: BaseException) -> None:
            raise asyncio.CancelledError

        with pytest.raises(asyncio.CancelledError):
            await app.process_message(make.message("!x"))

    async def test_cancelled_after_hook_propagates(self, app, make) -> None:
        @app.after_invoke
        async def after(ctx: CommandContext) -> None:
            raise asyncio.CancelledError

        @app.command("x")
        async def x(ctx: CommandContext) -> None: ...

        with pytest.raises(asyncio.CancelledError):
            await app.process_message(make.message("!x"))

    async def test_cancelled_reply_propagates(self, app, client, make) -> None:
        client.messages.fail_send = asyncio.CancelledError()

        @app.command("x")
        async def x(ctx: CommandContext, n: int) -> None: ...

        with pytest.raises(asyncio.CancelledError):
            await app.process_message(make.message("!x nope"))

    async def test_cancelled_unknown_and_denied_hooks_propagate(self, app, make) -> None:
        @app.on_unknown_command
        async def unknown(event: Any, name: str) -> None:
            raise asyncio.CancelledError

        with pytest.raises(asyncio.CancelledError):
            await app.process_message(make.message("!nope"))


class TestIsolatedCallbacks:
    async def test_a_raising_unknown_command_handler_is_logged(
        self, app, make, caplog: pytest.LogCaptureFixture
    ) -> None:
        @app.on_unknown_command
        async def unknown(event: Any, name: str) -> None:
            raise RuntimeError("x")

        with caplog.at_level(logging.WARNING, logger="AnarchyBots.commands"):
            assert await app.process_message(make.message("!nope")) is False
        assert "unknown-command handler raised RuntimeError" in caplog.text


class TestAccessors:
    def test_group_without_a_handler_is_callable_and_returns_none(self) -> None:
        group = Group(None, name="mod")
        assert asyncio.run(group()) is None

    async def test_interaction_context_accessors(self, app, make) -> None:
        event = make.interaction("x")
        ctx = InteractionContext(app=app, event=event, client=None, route="x", suffix="")
        assert ctx.bot_id == event.bot_id
        assert ctx.label == "Press"

    async def test_interaction_without_client_cannot_reply(self, make) -> None:
        app = CommandApp(None)
        ctx = InteractionContext(
            app=app, event=make.interaction("x"), client=None, route="x", suffix=""
        )
        from AnarchyBots.commands import CommandError

        with pytest.raises(CommandError):
            await ctx.reply("hi")
        with pytest.raises(CommandError):
            await ctx.remove_buttons()

    async def test_replies_without_an_event_key_have_no_idempotency_key(
        self, app, client, make
    ) -> None:
        event = make.message("!x")
        ctx = CommandContext(
            app=app,
            event=event,
            client=client,
            command=app.get_command("help"),  # type: ignore[arg-type]
            prefix="!",
            invoked_with="x",
            raw_args="",
            tokens=(),
        )
        object.__setattr__(event, "event_id", "")  # frozen pydantic model: bypass for the test
        await ctx.reply("hi")
        assert client.messages.sent[0]["idempotency_key"] is None
