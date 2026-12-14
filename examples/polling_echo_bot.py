"""Polling echo bot: ``!ping`` -> pong with a button, ``!echo <text>``, and a button press handler.

Shows the event runtime of the async client: ``@bot.on("message")`` / ``@bot.on("interaction")`` handlers,
long polling with a persisted cursor (``bot.run_polling()``), at-least-once handling made safe with an
``Idempotency-Key`` derived from the event id, and removing a button after it was used. No server and no
public URL are needed: the bot polls ``GET /events`` (it must have NO webhook configured, otherwise the API
answers 409 ``webhook_mode``).

Run (zero setup, no network):      python examples/polling_echo_bot.py --demo
Run against the real API:          ANARCHY_BOT_TOKEN=anb_... python examples/polling_echo_bot.py --thread-id 48213
    The bot only answers inside --thread-id (a TEST chat in a TEST community); it posts a reply for every
    ``!ping`` / ``!echo`` someone writes there, and runs until Ctrl-C.

Dependencies: the core package only (``pip install anarchy-bot-sdk``).
Security: chat text is untrusted input - this example only echoes it back as plain text and never fetches
URLs or runs anything from it. The token comes from the environment and is never printed.
"""

from __future__ import annotations

import sys
from collections.abc import Sequence

from _demo_support import main_guard, open_async, parse_demo_args

from AnarchyBot import AsyncAnarchyClient, Button
from AnarchyBot.events import InteractionEvent, MessageEvent
from AnarchyBot.exceptions import AnarchyError


def register_handlers(bot: AsyncAnarchyClient, thread_id: str) -> None:
    """Attach the handlers. Delivery is at-least-once, so every side effect is idempotent."""

    @bot.on("message")
    async def on_message(event: MessageEvent) -> None:
        if event.thread_id != thread_id or event.command is None:
            return  # not our chat, or not a command: ignore (new event types are ignored the same way)
        try:
            if event.command.name == "ping":
                await bot.send_message(
                    event.thread_id,
                    "pong",
                    reply_to=event.message.message_id,
                    buttons=[Button(id="again", label="Again")],
                    # the same key on a redelivered event -> the server returns the first message, no duplicate
                    idempotency_key=f"pong-{event.event_id}",
                )
            elif event.command.name == "echo":
                await bot.send_message(
                    event.thread_id,
                    event.command.text or "...",
                    reply_to=event.message.message_id,
                    idempotency_key=f"echo-{event.event_id}",
                )
        except AnarchyError as exc:  # never let one failed reply stop the bot
            print(f"could not answer: {exc}", file=sys.stderr)

    @bot.on("interaction")
    async def on_button(event: InteractionEvent) -> None:
        if event.thread_id != thread_id or event.button_id != "again":
            return
        who = event.user.nickname or "you"
        try:
            await bot.send_message(
                event.thread_id, f"pong, {who}", idempotency_key=f"again-{event.event_id}"
            )
            # The button works once: remove it (removing buttons is allowed at any time).
            await bot.edit_message(event.thread_id, event.message_id, remove_buttons=True)
        except AnarchyError as exc:
            print(f"could not answer the button: {exc}", file=sys.stderr)


async def main(argv: Sequence[str] | None = None) -> int:
    args = parse_demo_args(__doc__, argv=argv)
    will = "answer !ping / !echo with replies and a button, until you press Ctrl-C"
    async with open_async(args, will=will) as session:
        bot = session.bot
        assert session.thread_id is not None
        register_handlers(bot, session.thread_id)

        demo = session.demo
        if demo is None:
            await bot.run_polling()  # blocks; Ctrl-C -> graceful shutdown (cursor stored)
            return 0

        # --demo: script a little chat, poll until the bot answered, then shut down gracefully.
        demo.say("just chatting")  # ignored: not a command
        demo.say("!ping")
        demo.say("!echo hello anarchy")
        # Without `after` the API starts at the NEWEST event; `after="0"` replays everything it kept - the
        # demo scripted the chat first, so it asks for everything.
        await bot.start_polling(after="0")
        await demo.wait_for(lambda: len(demo.bot_messages()) >= 2, seconds=args.seconds)
        pong = demo.bot_messages()[0]
        demo.press(pong.message_id, "again")  # Ana presses the button
        await demo.wait_for(lambda: len(demo.bot_messages()) >= 3, seconds=args.seconds)
        await bot.stop_polling()
        print("\n".join(demo.transcript()))
    return 0


if __name__ == "__main__":
    main_guard(main, sys.argv[1:])
