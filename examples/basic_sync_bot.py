"""Basic SYNCHRONOUS bot: identity, capabilities, send / read / edit / delete a message.

Shows the blocking ``AnarchyClient`` (no event loop, no ``asyncio``): ``me()``, ``capabilities()``,
``send_message()`` with a button, ``get_message()``, ``edit_message()`` (removing buttons) and
``delete_message()``. Every call goes through the same retry / rate-limit / idempotency engine as the
async client.

Run (zero setup, no network):      python examples/basic_sync_bot.py --demo
Run against the real API:          ANARCHY_BOT_TOKEN=anb_... python examples/basic_sync_bot.py --thread-id 48213
    (the bot must already be added to that chat; use a TEST chat in a TEST community. The example posts
    ONE message and removes it again.)

Dependencies: the core package only (``pip install anarchy-bot-sdk``).
Security: the token comes from the environment, never from argv; it is never printed.
"""

from __future__ import annotations

import sys
from collections.abc import Sequence

from _demo_support import main_guard, open_sync, parse_demo_args

from AnarchyBot import Button


def main(argv: Sequence[str] | None = None) -> int:
    args = parse_demo_args(__doc__, argv=argv)
    with open_sync(args, will="send ONE message with a button, edit it, then delete it") as session:
        bot = session.bot  # an AnarchyClient (blocking)
        thread_id = session.thread_id
        assert thread_id is not None

        identity = bot.me()  # GET /me - per-bot limit: call it at start-up, not in a loop
        print(
            f"I am {identity.bot.name!r}: a {identity.kind} bot in {len(identity.threads)} chat(s); "
            f"events by {identity.bot.events_mode}"
        )

        caps = bot.capabilities()  # derived from the identity, no extra request
        print(
            f"can join live rooms: {caps.can_join_live_rooms}; reads the whole chat: "
            f"{caps.receives_all_chat_messages}; max message length: {caps.max_message_chars}"
        )

        # An idempotency key is generated for you and reused on retries, so a retried send never posts twice.
        sent = bot.send_message(
            thread_id,
            "Shall we continue?",
            buttons=[Button(id="yes", label="Yes"), Button(id="no", label="No")],
        )
        print(f"sent message {sent.message_id}")

        again = bot.get_message(
            thread_id, sent.message_id
        )  # your own messages can always be read back
        print(f"read it back: {again.content!r}, own={again.own}")

        # Text can be edited for 15 minutes; removing buttons works at any time.
        edited = bot.edit_message(
            thread_id, sent.message_id, content="Decision recorded.", remove_buttons=True
        )
        print(f"edited to {edited.content!r}")

        deleted = bot.delete_message(thread_id, sent.message_id)
        print(f"deleted: {deleted}")
    return 0


if __name__ == "__main__":
    main_guard(main, sys.argv[1:])
