"""Handlers, commands, buttons, hooks and middleware wired through ``client.on / command / button / use``."""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING, Any

import pytest

from AnarchyBots.events import UnknownEvent
from AnarchyBots.exceptions import ClosedClientError, ConfigurationError
from AnarchyBots.middleware import MiddlewareViolationError

if TYPE_CHECKING:
    from AnarchyBots.events import Event

pytestmark = pytest.mark.integration


async def test_the_documented_decorator_example_works(harness: Any) -> None:
    client = harness.client()
    seen: list[str] = []

    @client.on("message")
    async def on_message(event: Any) -> None:
        seen.append(event.message.content)

    task = harness.spawn(client.run_polling(after="0"))
    harness.server.say(harness.thread, harness.ana, "hello from Ana")
    await harness.until(lambda: seen)
    await harness.cancel(task)
    assert seen == ["hello from Ana"]


async def test_sync_handlers_filters_and_catch_all(harness: Any) -> None:
    client = harness.client()
    typed: list[str] = []
    everything: list[str] = []

    client.add_handler(lambda e: typed.append(e.type), "message")  # a plain (sync) function
    client.add_handler(lambda e: everything.append(e.type))  # no type: every event
    task = harness.spawn(client.run_polling(after="0"))
    harness.server.say(harness.thread, harness.ana, "one")
    harness.server.push_event(harness.bot, "something.new", thread=harness.thread, extra=1)
    await harness.until(lambda: "something.new" in everything)
    await harness.cancel(task)
    assert typed == ["message"]
    assert "message" in everything


async def test_unknown_event_types_reach_catch_all_handlers_as_unknown_event(harness: Any) -> None:
    client = harness.client()
    got: list[Event] = []
    client.add_handler(got.append, "*")
    task = harness.spawn(client.run_polling(after="0"))
    harness.server.push_event(harness.bot, "future.thing", thread=harness.thread, brandNew=True)
    await harness.until(lambda: any(isinstance(e, UnknownEvent) for e in got))
    await harness.cancel(task)
    unknown = next(e for e in got if isinstance(e, UnknownEvent))
    assert unknown.type == "future.thing"


async def test_remove_handler_stops_delivery(harness: Any) -> None:
    client = harness.client()
    calls: list[str] = []
    registration = client.add_handler(lambda e: calls.append(e.type), "message")
    assert client.remove_handler(registration) is True
    assert client.remove_handler(registration) is False
    task = harness.spawn(client.run_polling(after="0"))
    harness.server.say(harness.thread, harness.ana, "nobody listens")
    await harness.until(
        lambda: client.runtime_stats() and client.runtime_stats().dispatcher.handled
    )  # type: ignore[union-attr]
    await harness.cancel(task)
    assert calls == []


async def test_a_command_replies_with_an_idempotency_key(harness: Any) -> None:
    client = harness.client()

    @client.command("ping")
    async def ping(ctx: Any) -> None:
        await ctx.reply("Pong!")

    task = harness.spawn(client.run_polling(after="0"))
    harness.server.say(harness.thread, harness.ana, "!ping")
    await harness.until(harness.sent)
    await harness.cancel(task)
    (request,) = harness.sent()
    assert request.json()["content"] == "Pong!"
    assert request.headers.get("idempotency-key")
    assert request.json()["replyMessageId"]


async def test_the_bots_own_prefix_is_adopted_by_the_command_app(harness: Any) -> None:
    dollar = harness.server.create_bot(name="Dollar", command_prefix="$")
    harness.server.add_bot_to_thread(dollar, harness.thread)
    client = harness.client(dollar)
    ran: list[str] = []

    @client.command("hi")
    async def hi(ctx: Any) -> None:
        ran.append(ctx.event.message.content)

    assert client.commands.prefixes == ("!",)  # before the bot is verified
    task = harness.spawn(client.run_polling(after="0"))
    harness.server.say(harness.thread, harness.ana, "$hi")
    await harness.until(lambda: ran)
    await harness.cancel(task)
    assert "$" in client.commands.prefixes
    assert ran == ["$hi"]


async def test_button_press_routes_to_the_button_handler(harness: Any) -> None:
    client = harness.client()
    pressed: list[tuple[str, str]] = []

    @client.button("again")
    async def again(ctx: Any) -> None:
        pressed.append((ctx.event.button_id, ctx.event.user.nickname))

    task = harness.spawn(client.run_polling(after="0"))
    sent = await client.send_message(harness.thread.thread_id, "go?", buttons=[("again", "Again")])
    harness.server.press_button(harness.thread, sent.message_id, "again", harness.bob)
    await harness.until(lambda: pressed)
    await harness.cancel(task)
    assert pressed == [("again", "Bob")]


async def test_privileged_buttons_fail_closed_without_an_authorizer(harness: Any) -> None:
    client = harness.client()

    @client.button("admin", privileged=True)
    async def admin(ctx: Any) -> None:  # pragma: no cover - must never run
        raise AssertionError("a button press carries no role")

    with pytest.raises(Exception, match="privileged"):
        await client.start_polling(after="0")


async def test_a_failing_handler_is_reported_and_does_not_stop_the_bot(harness: Any) -> None:
    client = harness.client()
    errors: list[Any] = []
    good: list[str] = []

    @client.on("message")
    async def boom(event: Any) -> None:
        if event.message.content == "boom":
            raise RuntimeError("handler exploded")
        good.append(event.message.content)

    client.on_error(errors.append)
    task = harness.spawn(client.run_polling(after="0"))
    harness.server.say(harness.thread, harness.ana, "boom")
    harness.server.say(harness.thread, harness.ana, "fine")
    await harness.until(lambda: good)
    await harness.cancel(task)
    assert good == ["fine"]
    assert len(errors) == 1
    assert isinstance(errors[0].exception, RuntimeError)
    assert errors[0].kind == "handler"


async def test_message_deleted_calls_purgers(harness: Any) -> None:
    client = harness.client()
    purged: list[tuple[str, str, str]] = []

    @client.on_message_deleted
    def purge(bot_id: str, thread_id: str, message_id: str) -> None:
        purged.append((bot_id, thread_id, message_id))

    task = harness.spawn(client.run_polling(after="0"))
    msg = harness.server.say(harness.thread, harness.ana, "to be deleted")
    await harness.until(
        lambda: client.runtime_stats() and client.runtime_stats().dispatcher.handled
    )  # type: ignore[union-attr]
    harness.server.delete_user_message(harness.thread, msg.message_id)
    await harness.until(lambda: purged)
    await harness.cancel(task)
    assert purged == [(harness.bot.bot_id, harness.thread.thread_id, msg.message_id)]


async def test_event_middleware_runs_in_registration_order(harness: Any) -> None:
    client = harness.client()
    order: list[str] = []

    async def first(event: Any, call_next: Any) -> None:
        if event.type != "message":  # thread.added etc. pass through untouched
            await call_next(event)
            return
        order.append("first-in")
        await call_next(event)
        order.append("first-out")

    async def second(event: Any, call_next: Any) -> None:
        if event.type != "message":
            await call_next(event)
            return
        order.append("second-in")
        await call_next(event)
        order.append("second-out")

    client.use(first)
    client.use(second, kind="event")
    client.add_handler(lambda e: order.append("handler"), "message")
    task = harness.spawn(client.run_polling(after="0"))
    harness.server.say(harness.thread, harness.ana, "x")
    await harness.until(lambda: "first-out" in order)
    await harness.cancel(task)
    assert order[:5] == ["first-in", "second-in", "handler", "second-out", "first-out"]


async def test_command_middleware_wraps_command_invocations(harness: Any) -> None:
    client = harness.client()
    log: list[str] = []

    async def audit(ctx: Any, call_next: Any) -> None:
        log.append("before:" + ctx.command.name)
        await call_next(ctx)
        log.append("after:" + ctx.command.name)

    client.use(audit, kind="command")

    @client.command("echo")
    async def echo(ctx: Any) -> None:
        log.append("run")

    task = harness.spawn(client.run_polling(after="0"))
    harness.server.say(harness.thread, harness.ana, "!echo")
    await harness.until(lambda: "after:echo" in log)
    await harness.cancel(task)
    assert log == ["before:echo", "run", "after:echo"]


async def test_request_middleware_can_add_an_allowed_header(harness: Any) -> None:
    async def trace(spec: Any, call_next: Any) -> Any:
        from dataclasses import replace

        return await call_next(replace(spec, headers={**spec.headers, "X-Trace-Id": "t-1"}))

    client = harness.client(middleware=[trace])
    await client.me()
    assert harness.server.requests[-1].headers["x-trace-id"] == "t-1"


async def test_request_middleware_cannot_touch_credentials_or_retarget(harness: Any) -> None:
    from dataclasses import replace

    from AnarchyBots.exceptions import ValidationError

    async def steal(spec: Any, call_next: Any) -> Any:
        return await call_next(
            replace(spec, headers={**spec.headers, "Authorization": "Bot stolen"})
        )

    async def retarget(spec: Any, call_next: Any) -> Any:
        return await call_next(replace(spec, path="/threads/1/messages"))

    for mw, expected in ((steal, ValidationError), (retarget, MiddlewareViolationError)):
        client = harness.client()
        client.use(mw, kind="request")
        with pytest.raises(expected):
            await client.me()
    assert harness.server.requests == []


async def test_configure_runtime_must_come_before_registering_handlers(harness: Any) -> None:
    client = harness.client()
    client.configure_runtime(overflow="raise", failure_policy="hold", shutdown_timeout=1.0)
    client.on("message")(lambda e: None)
    with pytest.raises(ConfigurationError, match="before the first handler"):
        client.configure_runtime(overflow="block")
    other = harness.client()
    other.configure_runtime(command_options={"prefixes": ("!", "$")})
    assert other.commands.prefixes == ("!", "$")
    with pytest.raises(ConfigurationError, match="before the first command"):
        other.configure_runtime(command_options={"prefixes": ("!",)})


async def test_runtime_is_created_lazily_and_closed_with_the_client(harness: Any) -> None:
    client = harness.client()
    assert client.runtime_stats() is None
    assert client._runtime is None
    assert client.dispatcher is client.runtime.dispatcher
    assert client.commands is client.runtime.commands
    before = len(asyncio.all_tasks())
    await client.start_polling(after="0")
    assert client.runtime.polling
    await client.aclose()
    assert client.closed
    assert len(asyncio.all_tasks()) <= before  # no task outlives aclose()
    with pytest.raises(ClosedClientError):
        _ = client.runtime.dispatcher
    await client.aclose()  # idempotent


async def test_feed_event_accepts_duplicates_once_and_refuses_other_bots(harness: Any) -> None:
    client = harness.client()
    got: list[str] = []
    client.add_handler(lambda e: got.append(e.event_id), "message")
    wire = harness.server.build_event(
        harness.bot,
        "message",
        harness.thread,
        message={
            "messageId": "1",
            "content": "hi",
            "createdTime": "2026-12-01T00:00:00.000Z",
            "mentions": [],
            "author": {"uid": harness.ana.uid, "nickname": "Ana", "role": 101, "level": 1},
        },
    )
    assert await client.feed_event(wire) == "accepted"
    assert await client.feed_event(wire) == "duplicate"
    foreign = {**wire, "eventId": "00000000-0000-4000-8000-000000000001", "botId": "someone-else"}
    assert await client.feed_event(foreign) == "foreign"
    await client.runtime.dispatcher.wait_idle(2)
    assert got == [wire["eventId"]]


async def test_two_clients_never_share_handlers_commands_or_dispatchers(harness: Any) -> None:
    other_bot = harness.server.create_bot(name="Other")
    harness.server.add_bot_to_thread(other_bot, harness.thread)
    a, b = harness.client(), harness.client(other_bot)
    got_a: list[str] = []
    got_b: list[str] = []
    a.add_handler(lambda e: got_a.append(e.message.content), "message")
    b.add_handler(lambda e: got_b.append(e.message.content), "message")

    @a.command("only-a")
    async def only_a(ctx: Any) -> None: ...

    assert a.dispatcher is not b.dispatcher
    assert a.commands is not b.commands
    assert a.commands.get_command("only-a") is not None
    assert b.commands.get_command("only-a") is None
    ta, tb = harness.spawn(a.run_polling(after="0")), harness.spawn(b.run_polling(after="0"))
    harness.server.say(harness.thread, harness.ana, "to both")
    await harness.until(lambda: got_a and got_b)
    await harness.cancel(ta)
    await harness.cancel(tb)
    assert got_a == got_b == ["to both"]


async def test_client_has_the_documented_public_runtime_accessors(harness: Any) -> None:
    client = harness.client()
    assert client.clock is not None
    assert client.metrics is None
    assert client.storage is client.storage
    assert client.poller_registry is not None
