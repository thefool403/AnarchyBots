"""Moderation assistant: warnings and staff notifications, using ONLY what the Bot API allows.

What the API does NOT offer (so this example does not pretend to): a bot cannot kick, ban, mute, delete other
people's messages, read a chat's history or see the member list. Moderation by a bot is therefore limited to
(a) noticing messages it legitimately receives, (b) warning in the chat, (c) telling staff, and (d) deleting
ITS OWN messages. Real enforcement stays with community staff and Team Anarchy.

What it shows
-------------
* A developer bot receives every text message people write in the chats it is in (a community bot only what
  is directed at it, unless the Agent granted read-all). It never sees photos, voice notes or other bots.
* Rule: a non-staff member posting a link gets a quoted warning (``replyMessageId``) and a notification in
  a staff chat. Links are only DETECTED as text, never fetched (a bot that fetched what a chat member typed
  would let them make your machine request anything).
* Staff are recognised ONLY by ``author.role`` of the signed event (100 Agent, 101 leader, 102 curator),
  which is ``None`` for people who are not members: fail closed. Staff commands use ``require_staff()``.
* ``!inspect`` (staff, as a reply to a message) reads that message with ``GET message``. Upstream only lets a
  bot read its own messages and what it could have received as an event in the last 24 h; anything else is
  ``MessageNotFoundError`` and the bot says so.
* ``!cleanup`` deletes the bot's OWN warnings (the only deletion the API allows).
* Data minimisation: the ledger keeps ids and counters only (never message text) and implements the SDK's
  ``MessageContentPurger`` protocol: when ``message.deleted`` arrives, the reference to that message is
  erased ("what you already received is yours: delete your copy"). Warning counts are per account id; delete
  them on request and expire them in a real deployment.

Run
---
    python examples/moderation_assistant.py --demo
    ANARCHY_BOT_TOKEN=anb_... python examples/moderation_assistant.py --staff-thread-id 48214

Security notes: token only from the environment; staff notifications go ONLY to the explicit
``--staff-thread-id`` (without it, no notification is posted); use a TEST community.
"""

from __future__ import annotations

import argparse
import re
from dataclasses import dataclass, field

from _demo_support import DemoWorld, main_guard, open_async, parse_demo_args, run_for

from AnarchyBots import AsyncAnarchyClient
from AnarchyBots.commands import CommandContext, require_staff
from AnarchyBots.constants import STAFF_ROLES
from AnarchyBots.events import MessageEvent
from AnarchyBots.exceptions import AnarchyError, MessageNotFoundError
from AnarchyBots.testing import FakeClock

LINK_RE = re.compile(r"https?://\S+", re.IGNORECASE)  # detection only: nothing is ever fetched
WARN_EVERY_S = (
    60.0  # at most one warning per account per minute (the bot-send/bot-thread limits are small)
)


@dataclass
class Ledger:
    """What the assistant remembers: ids and counters, never message text."""

    warnings: dict[str, int] = field(default_factory=dict)  # account uid -> number of warnings
    flagged: dict[tuple[str, str], str] = field(default_factory=dict)  # (thread, message) -> uid
    own_warnings: list[tuple[str, str]] = field(default_factory=list)  # (thread, OUR message id)
    last_warned: dict[str, float] = field(default_factory=dict)

    # --- the SDK's MessageContentPurger protocol (called on `message.deleted`) -------------------
    async def purge(self, bot_id: str, thread_id: str, message_id: str) -> None:
        self.purge_sync(bot_id, thread_id, message_id)

    def purge_sync(self, bot_id: str, thread_id: str, message_id: str) -> None:
        self.flagged.pop((thread_id, message_id), None)


def _cli(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--staff-thread-id", help="chat where staff notifications are posted (none if omitted)"
    )


def register(bot: AsyncAnarchyClient, ledger: Ledger, staff_thread: str | None) -> None:
    bot.on_message_deleted(ledger)

    @bot.on("message")
    async def moderate(event: MessageEvent) -> None:
        author = event.message.author
        if author.role in STAFF_ROLES or event.command is not None:
            return  # staff are exempt (role comes from the signed event); commands are handled elsewhere
        if not LINK_RE.search(event.message.content):
            return
        ledger.flagged[(event.thread_id, event.message.message_id)] = author.uid  # ids only
        now = bot.clock.monotonic()
        if now - ledger.last_warned.get(author.uid, -WARN_EVERY_S) < WARN_EVERY_S:
            return  # already warned recently: do not spam the chat
        ledger.last_warned[author.uid] = now
        count = ledger.warnings[author.uid] = ledger.warnings.get(author.uid, 0) + 1
        nick = author.nickname or "someone"
        warning = await bot.messages.send(
            event.thread_id,
            f"{nick}: links are not allowed here (warning {count}).",
            reply_to=event.message.message_id,  # quote the message; no content is copied
        )
        ledger.own_warnings.append((event.thread_id, warning.message_id))
        if staff_thread:
            await bot.messages.send(
                staff_thread,
                f"[mod] warning {count} for {nick} in chat {event.thread_id}, message {event.message.message_id}",
            )

    @bot.command(
        "warns", description="Staff: how many warnings were issued", permissions=require_staff()
    )
    async def warns(ctx: CommandContext) -> None:
        await ctx.reply(
            f"{len(ledger.warnings)} account(s) warned, {len(ledger.flagged)} flagged message(s) on record."
        )

    @bot.command(
        "inspect",
        description="Staff: reply to a message with !inspect to see who wrote it",
        permissions=require_staff(),
    )
    async def inspect(ctx: CommandContext) -> None:
        target = ctx.event.message.reply_message_id
        if not target:
            await ctx.reply("Reply to a message with !inspect.")
            return
        try:
            seen = await bot.messages.get(ctx.thread_id, target)
        except MessageNotFoundError:
            await ctx.reply(
                "I cannot read that message (the API only shows a bot what it could have received in the last 24 h)."
            )
            return
        await ctx.reply(
            f"Author: {seen.author.nickname or 'unknown'}; written by this bot: {seen.own}."
        )

    @bot.command(
        "cleanup", description="Staff: delete this bot's own warnings", permissions=require_staff()
    )
    async def cleanup(ctx: CommandContext) -> None:
        removed = 0
        for thread_id, message_id in list(ledger.own_warnings):
            try:
                removed += int(
                    await bot.messages.delete(thread_id, message_id, missing_ok=True)
                )  # our own messages only
            except AnarchyError:
                continue
            ledger.own_warnings.remove((thread_id, message_id))
        await ctx.reply(f"Deleted {removed} of my own warning(s).")


async def main(argv: list[str] | None = None) -> int:
    args = parse_demo_args(__doc__, argv=argv, extra=_cli)
    extra = {"clock": FakeClock()} if args.demo else {}
    async with open_async(
        args,
        will="warn about links and notify staff (only in the staff chat you named)",
        needs_thread=False,
        **extra,
    ) as session:
        bot, world = session.bot, session.demo
        ledger = Ledger()
        if world is None:
            register(bot, ledger, args.staff_thread_id)
            await bot.run_polling()
            return 0
        staff = world.server.add_thread(title="Staff")
        world.server.add_bot_to_thread(world.bot, staff)
        register(bot, ledger, staff.thread_id)
        return await _demo(bot, world, ledger, staff.thread_id)


async def _demo(
    bot: AsyncAnarchyClient, world: DemoWorld, ledger: Ledger, staff_thread: str
) -> int:
    async def until(predicate) -> None:  # type: ignore[no-untyped-def]
        if not await run_for(10.0, until=predicate):
            raise RuntimeError("timed out waiting for the bot")

    staff = world.server.thread(staff_thread)
    await bot.start_polling(after="0")
    try:
        spam = world.say("great deal https://spam.example/offer")
        await until(
            lambda: len(world.bot_messages()) >= 1 and len(world.bot_messages(thread=staff)) >= 1
        )
        ok_message = world.say("hello everyone")  # no rule matches: nothing happens
        world.say("!warns")  # Ana is not staff -> denied
        await until(lambda: len(world.bot_messages()) >= 2)
        world.say("!warns", staff=True)
        await until(lambda: len(world.bot_messages()) >= 3)
        world.server.delete_user_message(world.thread, spam.message_id)  # Ana deletes her message
        await until(lambda: (world.thread.thread_id, spam.message_id) not in ledger.flagged)
        world.say("!inspect", staff=True, reply_to=ok_message.message_id)
        await until(lambda: len(world.bot_messages()) >= 4)
        world.say("!cleanup", staff=True)
        await until(lambda: not ledger.own_warnings)
    finally:
        await bot.stop_polling()
    print(chr(10).join(world.transcript()))
    print("staff chat:", [m.content for m in world.bot_messages(thread=staff)])
    print(
        f"ledger after message.deleted: flagged={len(ledger.flagged)} warnings={len(ledger.warnings)} account(s)"
    )
    return 0 if not ledger.flagged and not ledger.own_warnings and len(ledger.warnings) == 1 else 1


if __name__ == "__main__":
    main_guard(main)
