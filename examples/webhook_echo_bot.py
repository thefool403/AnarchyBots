"""Webhook echo bot: a Starlette app that verifies signed deliveries, queues them durably and answers fast.

Shows the secure webhook pipeline of the SDK behind a tiny ASGI app:

1. read the RAW body (with a size cap),
2. ``bot.feed_webhook(raw_body, headers, secrets=[...])`` - HMAC-SHA256 over ``<timestamp>.<raw body>``,
   constant-time compare, freshness window, bot identity taken from the VERIFIED body (never from a header
   or the URL), de-duplication on the verified ``eventId``, and a DURABLE enqueue,
3. answer 2xx immediately (Anarchy waits 5 s and never retries a timeout); your ``@bot.on`` handlers run out
   of band from the queue. If the durable enqueue fails the answer is 503, never 2xx.

``--demo`` is a self-test: the in-process fake server signs real-looking deliveries (``testing.signing``),
they are POSTed to the app through ``httpx.ASGITransport``, and forged / tampered / stale / duplicate requests
are shown being refused or absorbed. Nothing leaves your machine.

Run (zero setup, no network):      python examples/webhook_echo_bot.py --demo
Run for real (needs a public https URL):
    pip install "anarchy-bot-sdk[webhook]" uvicorn
    ANARCHY_BOT_TOKEN=anb_... ANARCHY_WEBHOOK_SECRET=... \\
        python examples/webhook_echo_bot.py --thread-id 48213 --port 8080
    Then set the bot's webhook URL to https://<your-host>/hook in the Anarchy app/portal. There is NO API to
    switch a bot between polling and webhook delivery. Behind a reverse proxy terminate TLS there.

Security: the secret and token come from the environment and are never printed; handlers treat chat text as
untrusted input. Delivery is at-least-once, so handlers must be idempotent (this one uses the event id as
Idempotency-Key).
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from collections.abc import Sequence

import httpx
from _demo_support import demo_server, main_guard, open_async, parse_demo_args
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.routing import Route

from AnarchyBot import AsyncAnarchyClient
from AnarchyBot.events import MessageEvent
from AnarchyBot.exceptions import AnarchyError
from AnarchyBot.testing import sign_webhook

MAX_BODY_BYTES = 256 * 1024  # a signed event is small; refuse anything bigger BEFORE verifying


class BodyTooLargeError(Exception):
    """The request body exceeded the cap."""


async def read_raw_body(request: Request, limit: int) -> bytes:
    """Read the raw body without ever buffering more than ``limit`` bytes (checks Content-Length first)."""
    declared = request.headers.get("content-length", "")
    if declared.isdigit() and int(declared) > limit:
        raise BodyTooLargeError
    chunks: list[bytes] = []
    total = 0
    async for chunk in request.stream():
        total += len(chunk)
        if total > limit:
            raise BodyTooLargeError
        chunks.append(chunk)
    return b"".join(chunks)


def register_handlers(bot: AsyncAnarchyClient, thread_id: str) -> None:
    @bot.on("message")
    async def on_message(event: MessageEvent) -> None:
        if event.thread_id != thread_id or event.command is None:
            return
        try:
            if event.command.name == "ping":
                await bot.send_message(
                    event.thread_id,
                    "pong (via webhook)",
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


def create_app(bot: AsyncAnarchyClient, secrets: Sequence[str]) -> Starlette:
    """The ASGI app: ``POST /hook`` (the webhook) and ``GET /healthz``."""

    async def hook(request: Request) -> Response:
        try:
            raw = await read_raw_body(request, MAX_BODY_BYTES)
        except BodyTooLargeError:
            return Response(status_code=413)
        # Verification, de-duplication and the durable enqueue happen inside feed_webhook; we only relay its
        # verdict (401 bad signature, 200 accepted or duplicate, 503 could not store durably).
        result = await bot.feed_webhook(raw, request.headers, secrets=list(secrets))
        return Response(result.body, status_code=result.status, headers=dict(result.headers))

    async def healthz(_request: Request) -> Response:
        return JSONResponse({"ok": True})

    return Starlette(
        routes=[Route("/hook", hook, methods=["POST"]), Route("/healthz", healthz, methods=["GET"])]
    )


def _extra(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--host", default="127.0.0.1", help="bind address (real mode)")
    parser.add_argument("--port", type=int, default=8080, help="port (real mode)")


async def run_demo(args: argparse.Namespace) -> int:
    world = demo_server()
    fake = world.bot
    secret = fake.webhook_secret or ""
    deliveries: list[tuple[bytes, dict[str, str]]] = []

    def capture(raw: bytes, headers: dict[str, str]) -> int:
        deliveries.append((raw, dict(headers)))  # what Anarchy would POST to your URL
        return 200

    world.server.set_webhook(fake, "https://bot.example/hook", secret=secret, handler=capture)
    async with world.async_client() as bot:
        register_handlers(bot, world.thread.thread_id)
        app = create_app(bot, [secret])
        world.say("!ping")
        world.say("!echo hello webhook")
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://testserver"
        ) as http:
            for raw, headers in deliveries:
                reply = await http.post("/hook", content=raw, headers=headers)
                print(f"genuine delivery -> {reply.status_code}")

            raw, headers = deliveries[0]
            forged = {**headers, "X-Anarchy-Bot-Signature": "v1=" + "0" * 64}
            print(
                f"forged signature -> {(await http.post('/hook', content=raw, headers=forged)).status_code}"
            )
            print(
                f"tampered body    -> {(await http.post('/hook', content=raw + b' ', headers=headers)).status_code}"
            )
            stale = sign_webhook(raw, secret, timestamp=1_000_000_000)
            print(
                f"stale timestamp  -> {(await http.post('/hook', content=raw, headers=stale)).status_code}"
            )
            print(
                f"duplicate replay -> {(await http.post('/hook', content=raw, headers=headers)).status_code}"
                " (acknowledged, processed only once)"
            )
            print(
                f"oversized body   -> {(await http.post('/hook', content=b'x' * (MAX_BODY_BYTES + 1))).status_code}"
            )

            await world.wait_for(lambda: len(world.bot_messages()) >= 2, seconds=args.seconds + 2)
        print("bot replies:", json.dumps([m.content for m in world.bot_messages()]))
        await bot.runtime.stop_queue_worker()
    return 0


async def main(argv: Sequence[str] | None = None) -> int:
    args = parse_demo_args(__doc__, argv=argv, extra=_extra)
    if args.demo:
        return await run_demo(args)

    secret = os.environ.get("ANARCHY_WEBHOOK_SECRET", "").strip()
    if not secret:
        raise SystemExit(
            "error: set the ANARCHY_WEBHOOK_SECRET environment variable (shown once when the bot was created)"
        )
    try:
        import uvicorn
    except ImportError:
        raise SystemExit(
            'error: real mode needs a server: pip install uvicorn "anarchy-bot-sdk[webhook]"'
        ) from None
    will = f"serve POST /hook on {args.host}:{args.port} and answer !ping / !echo"
    async with open_async(args, will=will) as session:
        bot = session.bot
        assert session.thread_id is not None
        register_handlers(bot, session.thread_id)
        server = uvicorn.Server(
            uvicorn.Config(
                create_app(bot, [secret]), host=args.host, port=args.port, log_level="warning"
            )
        )
        await server.serve()  # returns on SIGINT/SIGTERM; then the client is closed by open_async
    return 0


if __name__ == "__main__":
    main_guard(main, sys.argv[1:])
