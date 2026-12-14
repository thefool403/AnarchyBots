"""Interactive buttons: routing, one-shot buttons, owner-only buttons and the edit-window fallback.

What it shows
-------------
* ``!menu`` posts a message with two buttons. A press arrives as an ``interaction`` event routed with
  ``@bot.button("again")`` (exact id) -- ids are 1-32 of ``A-Za-z0-9_-``.
* ``again`` is a public **one-shot** button: after the first press only that button is removed (removing
  buttons works at any time; buttons can never be added or relabelled, send a new message for that).
* ``close`` is **privileged**. An ``interaction`` event carries the presser's ``uid`` but NO community role
  (upstream: "a button press does not carry the role of who pressed it"), and a button id is not a
  credential. So the bot records out-of-band who owns each menu (``MessageOwnerRegistry``, filled when the
  bot SENDS the message) and an ``OwnerAuthorizer`` lets only that account press ``close``. Without an
  authorizer a privileged route fails closed.
* Closing edits the text and removes the buttons with ``messages.edit_text_or_remove_buttons``. The text of a
  message can only be edited for 15 minutes; after that the buttons are still removed and the result goes
  in a NEW message (``result.edit_window_closed``).

Run
---
    python examples/interactive_buttons.py --demo
    ANARCHY_BOT_TOKEN=anb_... python examples/interactive_buttons.py   # then write !menu in a chat

Security notes: the token comes only from the environment; every part of a press (button id, label) is
untrusted input; the owner mapping lives in your process (use a database + your own authorizer for
multi-process bots, see docs/commands.md).
"""

from __future__ import annotations

import time

from _demo_support import DemoWorld, main_guard, open_async, parse_demo_args, run_for

from AnarchyBots import AsyncAnarchyClient, Button
from AnarchyBots.commands import (
    CommandContext,
    InteractionContext,
    MessageOwnerRegistry,
    OwnerAuthorizer,
)
from AnarchyBots.testing import FakeClock


def register(bot: AsyncAnarchyClient) -> MessageOwnerRegistry:
    """Register the command and the button routes; returns the owner registry (for tests/demos)."""
    owners = (
        MessageOwnerRegistry()
    )  # message id -> account that opened the menu (bounded, expiring)

    @bot.command("menu", description="Open a small menu with buttons")
    async def menu(ctx: CommandContext) -> None:
        sent = await ctx.reply(
            "What now?",
            buttons=[
                Button(id="again", label="Another round"),
                Button(id="close", label="Close (owner)"),
            ],
        )
        owners.bind(
            sent.message_id, ctx.author.uid
        )  # recorded by US when sending, never taken from a press

    @bot.button("again")
    async def again(ctx: InteractionContext) -> None:
        # One-shot: remove just this button first so a double press cannot act twice, then answer.
        await ctx.remove_buttons(["again"])
        await ctx.send(f"pong, {ctx.user.nickname or 'someone'}")

    @bot.button("close", privileged=True, authorizer=OwnerAuthorizer(owners))
    async def close(ctx: InteractionContext) -> None:
        text = f"Closed by {ctx.user.nickname or 'the owner'}"
        result = await bot.messages.edit_text_or_remove_buttons(ctx.thread_id, ctx.message_id, text)
        if (
            result.edit_window_closed
        ):  # the 15-minute text-edit window is over; buttons are gone anyway
            await ctx.send(text)

    return owners


class _AgingClock:
    """Real time plus an offset, so the demo can make the fake server think 16 minutes passed."""

    def __init__(self) -> None:
        self.offset = 0.0

    def time(self) -> float:
        return time.time() + self.offset

    def monotonic(self) -> float:
        return time.monotonic() + self.offset


def _last_menu(world: DemoWorld) -> str:
    return world.bot_messages()[-1].message_id


async def _wait(world: DemoWorld, predicate) -> None:  # type: ignore[no-untyped-def]
    if not await run_for(10.0, until=predicate):
        raise RuntimeError("timed out waiting for the bot")


async def main(argv: list[str] | None = None) -> int:
    args = parse_demo_args(__doc__, argv=argv)
    extra = {"clock": FakeClock()} if args.demo else {}
    async with open_async(
        args, will="answer !menu in every chat the bot was added to", needs_thread=False, **extra
    ) as session:
        bot, world = session.bot, session.demo
        register(bot)
        if world is None:
            await bot.run_polling()
            return 0

        aging = _AgingClock()
        world.server.clock = aging  # type: ignore[assignment]
        await bot.start_polling(after="0")
        try:
            # 1) Ana opens a menu; she and Leo press the public one-shot button.
            world.say("!menu")
            await _wait(world, lambda: len(world.bot_messages()) >= 1)
            menu1 = _last_menu(world)
            world.press(menu1, "again")  # Ana
            await _wait(world, lambda: len(world.bot_messages()) >= 2)
            # 2) Leo (staff!) presses the owner-only button: buttons carry no role, so he is refused.
            world.press(menu1, "close", user=world.staff)
            await run_for(0.5)
            still_open = any(
                b["id"] == "close"
                for b in world.server.thread(world.thread).messages[menu1].buttons
            )
            # 3) The owner closes it: within the edit window the TEXT is edited in place.
            world.press(menu1, "close")
            await _wait(
                world,
                lambda: (
                    world.server.thread(world.thread).messages[menu1].content.startswith("Closed")
                ),
            )
            # 4) A second menu, 16 minutes later: text can no longer be edited -> new message instead.
            world.say("!menu")
            await _wait(world, lambda: len(world.bot_messages()) >= 3)
            menu2 = _last_menu(world)
            aging.offset += 16 * 60
            before = len(world.bot_messages())
            world.press(menu2, "close")
            await _wait(world, lambda: len(world.bot_messages()) > before)
        finally:
            await bot.stop_polling()
        print("\n".join(world.transcript()))
        closed_in_place = (
            world.server.thread(world.thread).messages[menu1].content.startswith("Closed")
        )
        menu2_buttons = world.server.thread(world.thread).messages[menu2].buttons
        ok = still_open and closed_in_place and not menu2_buttons
        print(
            f"staff press refused: {still_open}; closed in place: {closed_in_place}; fallback message sent: {not menu2_buttons}"
        )
        return 0 if ok else 1


if __name__ == "__main__":
    main_guard(main)
