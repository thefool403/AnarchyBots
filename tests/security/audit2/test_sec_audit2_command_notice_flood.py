"""SB-01: automatic failure notices must not let one chat member turn the bot into a spammer.

Before the fix every denied command, usage error and cooldown violation made the bot post a reply, and
those paths run *before* cooldown accounting. One account could therefore burn the bot's ``bot-send`` /
``bot-thread`` quota and pin dispatcher slots behind the rate limiter. Notices are now throttled per user
and per chat (bounded memory, injected clock); the command itself is still refused every time.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any

import pytest

from AnarchyBots.commands import CommandApp, CommandContext, Cooldown, require_staff
from AnarchyBots.events import MessageLikeEvent, parse_event
from AnarchyBots.testing.clock import FakeClock

BOT_ID = "6f1c2b9e-3d4a-4e5f-8a7b-1c2d3e4f5a6b"
THREAD = "48213"


def _uid(n: int) -> str:
    return f"00000000-0000-4000-8000-{n:012d}"


@dataclass
class _Messages:
    sent: list[str | None] = field(default_factory=list)

    async def send(self, thread_id: str, content: str | None = None, **_: Any) -> dict[str, str]:
        self.sent.append(content)
        return {"messageId": str(90000 + len(self.sent))}

    async def edit(self, thread_id: str, message_id: str, **_: Any) -> dict[str, str]:
        return {}


class _Client:
    def __init__(self) -> None:
        self.messages = _Messages()


class _Maker:
    def __init__(self) -> None:
        self.n = 0

    def __call__(self, content: str, *, uid: str, role: int | None = None) -> MessageLikeEvent:
        self.n += 1
        match = re.match(r"^!([^\W\d_][\w-]*)(?:\s+(.*))?$", content, re.DOTALL)
        assert match is not None
        raw = {
            "type": "message",
            "threadId": THREAD,
            "message": {
                "messageId": str(90000 + self.n),
                "content": content,
                "createdTime": "2026-11-11T12:00:00.000Z",
                "mentions": [],
                "author": {"uid": uid, "nickname": "x", "role": role, "level": 1},
            },
            "trigger": "command",
            "command": {
                "name": match.group(1),
                "args": (match.group(2) or "").split(),
                "text": (match.group(2) or "").strip(),
            },
            "ndcId": 12,
            "eventId": f"7c8d9e0f-1a2b-4c3d-8e4f-{self.n:012d}",
            "eventTime": "2026-11-11T12:00:00.000Z",
            "botId": BOT_ID,
        }
        event = parse_event(raw)
        assert isinstance(event, MessageLikeEvent)
        return event


@pytest.fixture
def make() -> _Maker:
    return _Maker()


@pytest.fixture
def clock() -> FakeClock:
    return FakeClock()


@pytest.fixture
def client() -> _Client:
    return _Client()


def _app(client: _Client, clock: FakeClock, **kwargs: Any) -> CommandApp:
    app = CommandApp(client, clock=clock, bot_id=BOT_ID, **kwargs)

    @app.command("ban", permissions=require_staff())
    async def ban(ctx: CommandContext) -> None:
        await ctx.reply("banned")

    @app.command("add")
    async def add(ctx: CommandContext, a: int, b: int) -> None:
        await ctx.reply(str(a + b))

    @app.command("slow", cooldown=Cooldown(1, 3600.0, "user"))
    async def slow(ctx: CommandContext) -> None:
        await ctx.reply("ok")

    @app.command("boom")
    async def boom(ctx: CommandContext) -> None:
        raise RuntimeError("secret internal detail")

    return app


async def test_denied_command_spam_is_refused_every_time_but_answered_rarely(
    client: _Client, clock: FakeClock, make: _Maker
) -> None:
    app = _app(client, clock)
    for _ in range(200):
        assert await app.process_message(make("!ban someone", uid=_uid(1), role=None))
    assert "banned" not in client.messages.sent  # never executed
    assert len(client.messages.sent) <= 2  # one notice, then silence


async def test_usage_error_spam_is_answered_rarely(
    client: _Client, clock: FakeClock, make: _Maker
) -> None:
    app = _app(client, clock)
    for _ in range(200):
        await app.process_message(make("!add x y", uid=_uid(1)))
    assert len(client.messages.sent) <= 2


async def test_cooldown_notice_spam_is_answered_rarely(
    client: _Client, clock: FakeClock, make: _Maker
) -> None:
    app = _app(client, clock)
    for _ in range(200):
        await app.process_message(make("!slow", uid=_uid(1)))
    # one successful run + at most one cooldown notice
    assert len(client.messages.sent) <= 3


async def test_internal_error_notice_spam_is_answered_rarely(
    client: _Client, clock: FakeClock, make: _Maker
) -> None:
    app = _app(client, clock)
    for _ in range(100):
        with pytest.raises(RuntimeError):
            await app.process_message(make("!boom", uid=_uid(1)))
    assert len(client.messages.sent) <= 2


async def test_many_accounts_cannot_flood_one_chat(
    client: _Client, clock: FakeClock, make: _Maker
) -> None:
    """A per-user throttle alone is bypassed with many accounts: the per-chat cap bounds the total."""
    app = _app(client, clock)
    for i in range(500):
        await app.process_message(make("!ban x", uid=_uid(i), role=None))
    assert len(client.messages.sent) <= 12


async def test_notices_resume_after_the_interval(
    client: _Client, clock: FakeClock, make: _Maker
) -> None:
    app = _app(client, clock)
    await app.process_message(make("!ban x", uid=_uid(1)))
    await app.process_message(make("!ban x", uid=_uid(1)))
    first = len(client.messages.sent)
    assert first == 1
    clock.advance(11.0)
    await app.process_message(make("!ban x", uid=_uid(1)))
    assert len(client.messages.sent) == 2


async def test_legitimate_commands_are_unaffected_by_the_notice_throttle(
    client: _Client, clock: FakeClock, make: _Maker
) -> None:
    app = _app(client, clock)
    for _ in range(50):  # a hostile user is being throttled ...
        await app.process_message(make("!ban x", uid=_uid(1)))
    before = len(client.messages.sent)
    for i in range(5):  # ... but a staff member's real command still replies every time
        await app.process_message(make("!ban", uid=_uid(100 + i), role=101))
    assert client.messages.sent[before:] == ["banned"] * 5


async def test_throttle_can_be_disabled_explicitly(
    client: _Client, clock: FakeClock, make: _Maker
) -> None:
    app = _app(client, clock, notice_cooldowns=None)
    for _ in range(10):
        await app.process_message(make("!ban x", uid=_uid(1)))
    assert len(client.messages.sent) == 10


async def test_notice_state_is_bounded_under_an_identity_flood(
    client: _Client, clock: FakeClock, make: _Maker
) -> None:
    app = _app(client, clock, cooldown_max_keys=50)
    for i in range(2_000):
        await app.process_message(make("!ban x", uid=_uid(i)))
    assert len(app._notices) <= 50  # asserting the memory bound
