"""Several bots in ONE process with ``MultiBotManager``: polling workers, shared quota, failure isolation.

Shows the optional multi-bot utility: every bot gets its own client (credentials, HTTP pool, rate-limit
state, cursor, handlers), the manager supervises one polling worker per bot, shares the per-address
(``bot-api-ip``) quota fairly between them, and keeps failures separate: in ``--demo`` one of the bots has a
revoked token and its worker stops with ``invalid_token`` while the others keep answering. Shutdown is
graceful (workers drained or cancelled, every client closed).

Run (zero setup, no network):      python examples/multi_bot_polling.py --demo
Run against the real API:          python examples/multi_bot_polling.py --bots bots.json
    ``bots.json`` lists the bots; tokens are never stored in it, only the NAME of the environment variable
    that holds each token (add your own bots, one test chat each):
        [{"name": "alpha", "token_env": "ALPHA_BOT_TOKEN", "thread_id": "48213"},
         {"name": "beta",  "token_env": "BETA_BOT_TOKEN",  "thread_id": "48214"}]
    Each bot answers ``!ping`` ONLY in its own thread_id, until Ctrl-C.

Dependencies: the core package only. For independent containers per bot you do not need the manager at all
(see examples/isolated_docker_worker/); this is for several bots inside one process.
Security: tokens come from the environment, are never printed, and never cross between clients.
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import json
import os
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from _demo_support import demo_server, main_guard, parse_demo_args

from AnarchyBots import AsyncAnarchyClient
from AnarchyBots.events import MessageEvent
from AnarchyBots.exceptions import AnarchyError
from AnarchyBots.multibot import ManagerConfig, MultiBotManager

REVOKED_DEMO_TOKEN = "anb_demo_this_token_was_revoked_0000"


def register_handlers(client: AsyncAnarchyClient, name: str, thread_id: str) -> None:
    """Each client has its OWN handler registry: nothing registered here is visible to another bot."""

    @client.on("message")
    async def on_message(event: MessageEvent) -> None:
        if event.thread_id != thread_id or event.command is None or event.command.name != "ping":
            return
        try:
            await client.send_message(
                event.thread_id,
                f"pong from {name}",
                reply_to=event.message.message_id,
                idempotency_key=f"pong-{event.event_id}",
            )
        except AnarchyError as exc:
            print(f"[{name}] could not answer: {exc}", file=sys.stderr)


def load_specs(path: Path) -> list[dict[str, str]]:
    """Read ``bots.json``: names, the NAME of each token's environment variable, and the chat."""
    raw: Any = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(raw, list) or not raw:
        raise SystemExit("error: the bots file must be a non-empty JSON list")
    specs: list[dict[str, str]] = []
    for item in raw:
        if not isinstance(item, dict) or not {"name", "token_env", "thread_id"} <= item.keys():
            raise SystemExit("error: every bot needs name, token_env and thread_id")
        specs.append({k: str(item[k]) for k in ("name", "token_env", "thread_id")})
    return specs


def _extra(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--bots", type=Path, help="JSON file listing the bots (real mode)")


def _print_statuses(manager: MultiBotManager) -> None:
    for status in manager.statuses():
        extra = (
            f"  last_error={status.last_error_cause or status.last_error}"
            if status.last_error
            else ""
        )
        print(
            f"  {status.name:<8} {status.state.value:<9} polls={status.polls:<3} handled={status.handled}{extra}"
        )


async def main(argv: Sequence[str] | None = None) -> int:
    args = parse_demo_args(__doc__, argv=argv, extra=_extra)

    if args.demo:
        world = demo_server(bots=3, bot_name="Bot")
        manager = MultiBotManager(
            ManagerConfig(max_restarts=2), httpx_transport=world.server.async_transport()
        )
        names = ["alpha", "beta", "gamma"]
        bots = dict(zip(names, world.bots, strict=True))
        async with manager:
            for name, fake in bots.items():
                client = manager.create_client(name, fake.token)
                register_handlers(client, name, world.thread_of(fake).thread_id)
                # Continue from cursor "0" (everything the queue kept): the same mechanism that makes a
                # restart lose and repeat nothing. A first-ever run would start at the newest event.
                await client.storage.cursors.set(fake.bot_id, "0")
            # A bot with a revoked token: its worker fails with invalid_token and stops. Only that worker.
            broken = manager.create_client("broken", REVOKED_DEMO_TOKEN)
            register_handlers(broken, "broken", "0")
            manager.on_error(
                lambda name, _bot_id, exc: print(
                    f"  error listener: {name!r} -> {type(exc).__name__}"
                )
            )

            for fake in bots.values():
                world.say("!ping", bot=fake)
            manager.start_all()
            await manager.wait_ready(timeout=10)
            await world.wait_for(
                lambda: all(len(world.bot_messages(f)) >= 1 for f in bots.values()),
                seconds=args.seconds + 5,
            )
            print("worker statuses:")
            _print_statuses(manager)
            for name, fake in bots.items():
                print(f"  {name}: {[m.content for m in world.bot_messages(fake)]}")
        print("manager shut down: all workers stopped, all clients closed")
        return 0

    # ----- real API: bots from a JSON file, tokens from the environment --------------------------------
    if args.bots is None:
        raise SystemExit("error: give --bots bots.json (or run with --demo)")
    specs = load_specs(args.bots)
    async with MultiBotManager() as manager:
        for spec in specs:
            token = os.environ.get(spec["token_env"], "").strip()
            if not token:
                raise SystemExit(
                    f"error: set the {spec['token_env']} environment variable ({spec['name']})"
                )
            client = manager.create_client(spec["name"], token)
            register_handlers(client, spec["name"], spec["thread_id"])
        print(
            f"[real API mode] {len(specs)} bot(s) will answer !ping in their own chat. Ctrl-C stops."
        )
        manager.start_all()
        await manager.wait_ready(timeout=60)
        _print_statuses(manager)
        with contextlib.suppress(asyncio.CancelledError):
            await asyncio.Event().wait()  # run until cancelled (Ctrl-C)
    return 0


if __name__ == "__main__":
    main_guard(main, sys.argv[1:])
