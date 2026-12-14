"""Command bot: groups, aliases, typed arguments, cooldowns, a staff-only command and automatic help.

What it shows
-------------
* ``@bot.command`` with aliases, typed arguments (``int``, ``Enum``, optional, rest-of-line text) and
  quoted arguments (``!say "two  words"``).
* ``@bot.group("mod")`` + ``@mod.command("warn")`` -> ``!mod warn <who> [reason]`` (a subcommand).
* Cooldowns per user and per chat (an anti-spam courtesy; the SDK's rate limiter separately enforces the
  platform limits).
* ``require_staff()``: roles come ONLY from the signed event's ``author.role`` (100 Agent, 101 leader,
  102 curator). A person who is not a member has role ``None`` and is denied: the check fails closed.
  Never derive a role from message text, mentions or button ids.
* Automatic ``!help``.

This is application-side parsing of the commands Anarchy delivers; it is NOT native slash-command
registration (the API has none).

Run
---
    python examples/command_bot.py --demo            # zero setup, in-process fake API, exits 0
    ANARCHY_BOT_TOKEN=anb_... python examples/command_bot.py      # real bot, runs until Ctrl-C

Security notes: the token is read only from the environment (there is no --token option, so it can never
land in shell history). Chat text is untrusted input: this bot only echoes it back as plain text and
never fetches a URL a person typed. Use a TEST bot in a TEST community.
"""

from __future__ import annotations

from enum import Enum

from _demo_support import DemoWorld, main_guard, open_async, parse_demo_args, run_for

from AnarchyBots import AsyncAnarchyClient
from AnarchyBots.commands import CommandContext, Cooldown, RestText, require_staff
from AnarchyBots.testing import FakeClock


class Coin(Enum):
    heads = "heads"
    tails = "tails"


def register(bot: AsyncAnarchyClient) -> None:
    """Register every command on ``bot``."""

    @bot.command(
        "ping", aliases=["p"], description="Check that the bot is alive", cooldown=Cooldown(1, 5)
    )
    async def ping(ctx: CommandContext) -> None:
        await ctx.reply("Pong!")

    @bot.command("add", description="Add two whole numbers")
    async def add(ctx: CommandContext, a: int, b: int = 0) -> None:
        await ctx.reply(f"{a} + {b} = {a + b}")

    @bot.command("flip", description="Check a coin guess")
    async def flip(ctx: CommandContext, guess: Coin) -> None:
        await ctx.reply(f"You guessed {guess.value}. (Not random: this is a demo.)")

    @bot.command("say", description='Repeat one argument; quote it to keep spaces: !say "a  b"')
    async def say(ctx: CommandContext, text: str) -> None:
        await ctx.reply(text)

    @bot.group("mod", permissions=require_staff(), description="Staff tools")
    async def mod(ctx: CommandContext) -> None:
        await ctx.reply("Subcommands: warn. Try !help mod")

    @mod.command("warn", description="Warn someone", cooldown=Cooldown(1, 10, "chat"))
    async def warn(ctx: CommandContext, who: str, reason: RestText = "no reason given") -> None:
        await ctx.reply(f"Warning for {who}: {reason}")


async def _expect(world: DemoWorld, count: int) -> None:
    if not await run_for(10.0, until=lambda: len(world.bot_messages()) >= count):
        raise RuntimeError(f"expected {count} bot messages, got {len(world.bot_messages())}")


async def main(argv: list[str] | None = None) -> int:
    args = parse_demo_args(__doc__, argv=argv)
    extra = {"clock": FakeClock()} if args.demo else {}  # instant idle pauses in the scripted demo
    async with open_async(
        args, will="answer commands in every chat the bot was added to", needs_thread=False, **extra
    ) as session:
        bot, world = session.bot, session.demo
        register(bot)
        if world is None:
            await bot.run_polling()  # real mode: until Ctrl-C, shuts down gracefully
            return 0

        await bot.start_polling(after="0")  # "0" = replay everything the queue kept (no cursor yet)
        try:
            script = [
                ("!ping", False),
                ("!ping", False),  # sent back-to-back: refused by the 5 s per-user cooldown
                ("!add 2 3", False),
                ("!add two 3", False),  # usage error: names the argument, never echoes the value
                ('!say "hello   world"', False),
                ("!flip heads", False),
                ("!mod warn bob spam", False),  # Ana is not staff -> denied (fail closed)
                ("!mod warn bob spam", True),  # Leo is a leader (role 101) -> allowed
                ("!help", False),
            ]
            for index, (text, staff) in enumerate(script, start=1):
                world.say(text, staff=staff)
                if text == "!ping" and index == 1:
                    continue  # let the two pings arrive in the same poll
                await _expect(world, index)
        finally:
            await bot.stop_polling()
        print("\n".join(world.transcript()))
        replies = [m.content or "" for m in world.bot_messages()]
        ok = (
            "Pong!" in replies[0]
            and "please wait" in replies[1].lower()
            and "2 + 3 = 5" in replies[2]
            and "Warning for bob" not in replies[6]  # the non-staff attempt was denied
            and "Warning for bob" in replies[7]
        )
        return 0 if ok else 1


if __name__ == "__main__":
    main_guard(main)
