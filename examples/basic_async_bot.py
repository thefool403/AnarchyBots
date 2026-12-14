"""Basic ASYNCHRONOUS bot: concurrent reads, a message with a button and an embed, clean shutdown.

Shows ``AsyncAnarchyClient`` as an async context manager (the connection pool is created once and closed
on exit), running independent requests concurrently with ``asyncio.gather`` (the client's bounded
concurrency and rate limiter keep you inside the platform quotas), and the ``Button`` / ``Embed`` builders.

Run (zero setup, no network):      python examples/basic_async_bot.py --demo
Run against the real API:          ANARCHY_BOT_TOKEN=anb_... python examples/basic_async_bot.py --thread-id 48213
    (the bot must already be added to that chat; use a TEST chat in a TEST community. The example posts
    ONE message with an embed.)

Dependencies: the core package only (``pip install anarchy-bot-sdk``).
Security: the token comes from the environment, never from argv; it is never printed.
"""

from __future__ import annotations

import asyncio
import sys
from collections.abc import Sequence

from _demo_support import main_guard, open_async, parse_demo_args

from AnarchyBot import Button, Embed


async def main(argv: Sequence[str] | None = None) -> int:
    args = parse_demo_args(__doc__, argv=argv)
    async with open_async(args, will="send ONE message with an embed and a button") as session:
        bot = session.bot  # an AsyncAnarchyClient
        thread_id = session.thread_id
        assert thread_id is not None

        # Independent reads can run concurrently; each one still passes through the shared rate limiter.
        identity, caps = await asyncio.gather(bot.me(), bot.capabilities())
        print(f"{identity.bot.name!r} ({caps.kind}) sees {caps.thread_count} chat(s)")

        embed = (
            Embed(title="Build finished")
            .set_description("All 42 checks passed.")
            .add_field(name="Duration", value="3m 12s", inline=True)
            .add_field(name="Commit", value="a1b2c3d", inline=True)
            .set_footer("anarchy-bot-sdk example")
        )
        sent = await bot.send_message(
            thread_id,
            "Deploy now?",
            embed=embed,
            buttons=[Button(id="deploy", label="Deploy"), Button(id="later", label="Later")],
        )
        print(f"sent message {sent.message_id} (embed + 2 buttons)")

        stored = await bot.get_message(thread_id, sent.message_id)
        print(f"stored text: {stored.content!r}")
    # leaving the ``async with`` closed the HTTP pool: nothing is left running
    return 0


if __name__ == "__main__":
    main_guard(main, sys.argv[1:])
