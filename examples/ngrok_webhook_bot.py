"""A webhook bot that runs on YOUR device (phone, laptop, home PC) behind an ngrok URL: no VPS needed.

Anarchy delivers webhooks to a public https address. ngrok gives your own computer or phone such an address,
so the bot runs right where you are. This example answers ``!ping`` and ``!echo <text>`` and shows the live
console: the setup steps, the public URL, and one log line per webhook, event and API request.

While it runs, type in the same window:  help | url | test | status | logs off | logs api off | quit

Run (zero setup, no network, no ngrok - a stand-in tunnel is used):   python examples/ngrok_webhook_bot.py --demo
Run for real:
    pip install "AnarchyBots[ngrok]"
    ANARCHY_BOT_TOKEN=anb_...  ANARCHY_WEBHOOK_SECRET=...  NGROK_AUTHTOKEN=...  \\
        python examples/ngrok_webhook_bot.py --thread-id 48213
    (set the three variables first; on Windows PowerShell:  $env:NGROK_AUTHTOKEN = "..." )
    Copy the printed public URL into the Anarchy app (bot > Settings > Developers > Webhook URL), type  test.
    The same without writing code:  anarchy-bot serve --tunnel ngrok     (docs/ngrok.md)

The three secrets come from the environment only and are never printed. The bot is online only while this
program runs; the ngrok address may change on each run unless you pass --ngrok-domain (your free domain).
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import queue
import socket
import sys
from typing import TYPE_CHECKING, TextIO, cast

import httpx
from _demo_support import demo_server, main_guard, open_async, parse_demo_args

from AnarchyBots.exceptions import AnarchyError
from AnarchyBots.webhook.serve import ServeConsole, describe_missing_setup, serve_webhook
from AnarchyBots.webhook.tunnel import NgrokTunnel, TunnelInfo

if TYPE_CHECKING:
    from collections.abc import Sequence

    from AnarchyBots import AsyncAnarchyClient
    from AnarchyBots.events import MessageEvent


def register_handlers(bot: AsyncAnarchyClient, thread_id: str) -> None:
    @bot.on("message")
    async def on_message(event: MessageEvent) -> None:
        if event.thread_id != thread_id or event.command is None:
            return
        try:
            if event.command.name == "ping":
                await bot.send_message(
                    event.thread_id,
                    "pong (from my own device)",
                    reply_to=event.message.message_id,
                    idempotency_key=f"pong-{event.event_id}",
                )
            elif event.command.name == "echo":
                await bot.send_message(
                    event.thread_id,
                    event.command.text or "...",
                    reply_to=event.message.message_id,
                    idempotency_key=f"echo-{event.event_id}",
                )
        except AnarchyError as exc:
            print(f"could not answer: {exc}", file=sys.stderr)


def _extra(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--port", type=int, default=8080, help="local port (default 8080)")
    parser.add_argument("--ngrok-domain", help="your ngrok domain, so the public URL never changes")


# --------------------------------------------------------------------------- demo (no network, no ngrok)
class DemoTunnel:
    """Stands in for ngrok in --demo: same interface, no program started."""

    name = "demo tunnel"

    def start(self, port: int) -> TunnelInfo:
        return TunnelInfo("demo", "https://demo.example.test", None)

    def stop(self) -> None:
        return None


class ScriptedKeyboard:
    """Feeds typed lines to the console, like a terminal would."""

    def __init__(self) -> None:
        self._lines: queue.Queue[str] = queue.Queue()

    def type(self, text: str) -> None:
        self._lines.put(text + "\n")

    def readline(self) -> str:
        return self._lines.get()

    def stream(self) -> TextIO:
        return cast("TextIO", self)


def _free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return int(probe.getsockname()[1])


async def run_demo(args: argparse.Namespace) -> int:
    world = demo_server()
    fake = world.bot
    secret = fake.webhook_secret or ""
    deliveries: list[tuple[bytes, dict[str, str]]] = []

    def capture(raw: bytes, headers: dict[str, str]) -> int:
        deliveries.append((raw, dict(headers)))  # what Anarchy would POST to your public URL
        return 200

    world.server.set_webhook(fake, "https://bot.example/hook", secret=secret, handler=capture)
    console = ServeConsole(secrets=[secret])
    port = _free_port()
    async with world.async_client(hooks=[console.transport_hooks]) as bot:
        register_handlers(bot, world.thread.thread_id)
        world.say("!ping")
        world.say("!echo hello from my phone")
        keyboard = ScriptedKeyboard()
        task = asyncio.create_task(
            serve_webhook(
                bot,
                secrets=[secret],
                port=port,
                tunnel=DemoTunnel(),
                console=console,
                command_input=keyboard.stream(),
            )
        )
        async with httpx.AsyncClient(base_url=f"http://127.0.0.1:{port}") as http:
            for _ in range(200):  # wait until the local server answers
                try:
                    if (await http.get("/healthz")).status_code == 200:
                        break
                except httpx.TransportError:
                    await asyncio.sleep(0.05)
            for raw, headers in deliveries:
                await http.post("/hook", content=raw, headers=headers)
            await world.wait_for(lambda: len(world.bot_messages()) >= 2, seconds=args.seconds + 5)
        keyboard.type("status")
        keyboard.type("logs api off")
        keyboard.type("quit")
        await asyncio.wait_for(task, timeout=20)
        print("bot replies:", json.dumps([m.content for m in world.bot_messages()]))
    return 0


# --------------------------------------------------------------------------- real mode
async def main(argv: Sequence[str] | None = None) -> int:
    args = parse_demo_args(__doc__, argv=argv, extra=_extra)
    if args.demo:
        return await run_demo(args)

    secret = os.environ.get("ANARCHY_WEBHOOK_SECRET", "").strip()
    ngrok_token = os.environ.get("NGROK_AUTHTOKEN", "").strip()
    missing = [
        (label, env)
        for label, env, value in (
            ("Webhook secret", "ANARCHY_WEBHOOK_SECRET", secret),
            ("ngrok authtoken", "NGROK_AUTHTOKEN", ngrok_token),
        )
        if not value
    ]
    if missing:
        raise SystemExit("\n".join(describe_missing_setup(missing, tunnel=True)))

    console = ServeConsole(secrets=[secret, ngrok_token])
    will = f"serve POST /hook on 127.0.0.1:{args.port} through ngrok and answer !ping / !echo"
    async with open_async(args, will=will, hooks=[console.transport_hooks]) as session:
        assert session.thread_id is not None
        register_handlers(session.bot, session.thread_id)
        await serve_webhook(
            session.bot,
            secrets=[secret],
            port=args.port,
            tunnel=NgrokTunnel(
                authtoken=ngrok_token, domain=args.ngrok_domain, on_log=console.tunnel_log
            ),
            console=console,
            command_input=sys.stdin,
        )
    return 0


if __name__ == "__main__":
    main_guard(main, sys.argv[1:])
