"""Several webhook bots behind ONE ASGI app: a unique route per bot, per-bot secrets, strict identity checks.

Two ways to serve bots, both shown here:

* ``MultiBotManager`` + ``manager.register_webhook(name, route, secrets)``: the bots you operate; the manager
  verifies each bot (``GET /me``), binds the route to the SERVER-reported bot id and drains each bot's durable
  queue into that bot's own handlers.
* a ``WebhookRouter`` with a *resolver* (``secrets_resolver.py``) for tenants you only learn about at request
  time (SaaS): the secret comes from your database/vault when the first delivery arrives.

``--demo`` is a self-test with three bots on the in-process fake server: genuine deliveries are accepted and
each bot answers in its own chat; a delivery signed for bot A but POSTed to bot B's route is REFUSED (the route
is not identity); an unknown route is refused; a dynamic tenant (resolver) is accepted and its secret rotation
is shown. Nothing leaves your machine.

Run (zero setup, no network):      python examples/multi_bot_webhook/app.py --demo
Run for real (public https URL per bot, see README.md):
    pip install "AnarchyBots[webhook]" uvicorn
    python examples/multi_bot_webhook/app.py --bots bots.json --port 8080

Security: tokens/secrets come from environment variables named in the config file, never from argv, and are
never printed. Delivery is at-least-once: handlers are idempotent on the event id.
"""

from __future__ import annotations

import argparse
import json
import os
import secrets as token_source
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))  # find examples/_demo_support.py

import httpx
from _demo_support import demo_server, main_guard, parse_demo_args
from secrets_resolver import TenantDirectory

from AnarchyBots import AsyncAnarchyClient
from AnarchyBots.events import MessageEvent
from AnarchyBots.exceptions import AnarchyError
from AnarchyBots.multibot import MultiBotManager
from AnarchyBots.storage import MemoryStorage
from AnarchyBots.testing import sign_webhook
from AnarchyBots.webhook import WebhookRouter
from AnarchyBots.webhook.starlette_app import create_webhook_app


def register_handlers(client: AsyncAnarchyClient, name: str, thread_id: str) -> None:
    @client.on("message")
    async def on_message(event: MessageEvent) -> None:
        if event.thread_id != thread_id or event.command is None or event.command.name != "ping":
            return
        try:
            await client.send_message(
                event.thread_id,
                f"pong from {name} (webhook)",
                reply_to=event.message.message_id,
                idempotency_key=f"pong-{event.event_id}",
            )
        except AnarchyError as exc:
            print(f"[{name}] could not answer: {exc}", file=sys.stderr)


def new_route() -> str:
    """An unguessable route token (8-128 URL-safe characters). It is a lookup key, never identity."""
    return token_source.token_urlsafe(24)


def _extra(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--bots", type=Path, help="JSON file listing the bots (real mode)")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8080)


async def run_demo(args: argparse.Namespace) -> int:
    world = demo_server(bots=3, bot_name="Tenant")
    names = ["alpha", "beta", "gamma"]
    routes = {name: new_route() for name in names}
    captured: dict[str, list[tuple[bytes, dict[str, str]]]] = {name: [] for name in names}

    def capture_for(name: str) -> Any:
        def handler(raw: bytes, headers: dict[str, str]) -> int:
            captured[name].append((raw, dict(headers)))  # what Anarchy would POST to this bot's URL
            return 200

        return handler

    for name, fake in zip(names, world.bots, strict=True):
        url = f"https://bots.example/webhooks/{routes[name]}"
        world.server.set_webhook(fake, url, secret=fake.webhook_secret, handler=capture_for(name))

    async with MultiBotManager(httpx_transport=world.server.async_transport()) as manager:
        for name, fake in zip(names, world.bots, strict=True):
            client = manager.create_client(name, fake.token)
            register_handlers(client, name, world.thread_of(fake).thread_id)
            await manager.register_webhook(name, routes[name], [fake.webhook_secret or ""])
        manager.start_all()  # webhook-mode workers drain each bot's durable queue into its own handlers
        await manager.wait_ready(timeout=10)

        for fake in world.bots:
            world.say("!ping", bot=fake)

        app = create_webhook_app(manager.webhook_router)
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://testserver"
        ) as http:
            for name in names:
                raw, headers = captured[name][0]
                status = (
                    await http.post(f"/webhooks/{routes[name]}", content=raw, headers=headers)
                ).status_code
                print(f"{name}: genuine delivery on its own route -> {status}")

            # The route is NOT identity: alpha's correctly signed delivery posted to beta's route is refused.
            raw_a, headers_a = captured["alpha"][0]
            status = (
                await http.post(f"/webhooks/{routes['beta']}", content=raw_a, headers=headers_a)
            ).status_code
            print(f"alpha's signed delivery sent to beta's route -> {status}")
            status = (
                await http.post(f"/webhooks/{new_route()}", content=raw_a, headers=headers_a)
            ).status_code
            print(f"unknown route -> {status}")

            await world.wait_for(
                lambda: all(len(world.bot_messages(f)) >= 1 for f in world.bots),
                seconds=args.seconds + 5,
            )
            for name, fake in zip(names, world.bots, strict=True):
                print(f"{name} replied: {[m.content for m in world.bot_messages(fake)]}")

        # --- SaaS style: a tenant that is not registered, resolved when its first delivery arrives ---------
        tenant = world.add_bot("Tenant 4")
        directory = TenantDirectory()
        tenant_route = new_route()
        directory.add(tenant_route, tenant.bot_id, "whsec_demo_old_secret")
        store = MemoryStorage()
        dynamic_router = WebhookRouter(
            dedup=store.dedup, queue=store.queue, resolver=directory.resolve
        )
        dynamic_app = create_webhook_app(dynamic_router)
        event = world.server.build_event(tenant, "ping")
        raw = json.dumps(event).encode()
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=dynamic_app), base_url="http://testserver"
        ) as http:
            ok = sign_webhook(raw, "whsec_demo_old_secret")
            print(
                f"dynamic tenant, current secret -> {(await http.post(f'/webhooks/{tenant_route}', content=raw, headers=ok)).status_code}"
            )
            directory.rotate(
                tenant_route, "whsec_demo_new_secret"
            )  # rotation: new first, old still accepted
            await dynamic_router.aremove(
                tenant_route
            )  # drop the cached receiver so the resolver runs again
            event2 = world.server.build_event(tenant, "ping")
            raw2 = json.dumps(event2).encode()
            new = sign_webhook(raw2, "whsec_demo_new_secret")
            print(
                f"dynamic tenant, rotated secret  -> {(await http.post(f'/webhooks/{tenant_route}', content=raw2, headers=new)).status_code}"
            )
        await dynamic_router.aclose()
    print("manager shut down cleanly")
    return 0


async def main(argv: Sequence[str] | None = None) -> int:
    args = parse_demo_args(__doc__, argv=argv, extra=_extra)
    if args.demo:
        return await run_demo(args)

    if args.bots is None:
        raise SystemExit(
            "error: give --bots bots.json (or run with --demo); see README.md for the format"
        )
    try:
        import uvicorn
    except ImportError:
        raise SystemExit(
            'error: real mode needs a server: pip install uvicorn "AnarchyBots[webhook]"'
        ) from None
    specs: Any = json.loads(args.bots.read_text(encoding="utf-8"))
    async with MultiBotManager() as manager:
        for spec in specs:
            token = os.environ.get(spec["token_env"], "").strip()
            secret = os.environ.get(spec["secret_env"], "").strip()
            if not token or not secret:
                raise SystemExit(
                    f"error: set {spec['token_env']} and {spec['secret_env']} ({spec['name']})"
                )
            client = manager.create_client(spec["name"], token)
            register_handlers(client, spec["name"], spec["thread_id"])
            await manager.register_webhook(spec["name"], spec["route"], [secret])
        print(
            f"[real API mode] serving {len(specs)} webhook bot(s) on {args.host}:{args.port}; Ctrl-C stops."
        )
        manager.start_all()
        await manager.wait_ready(timeout=60)
        app = create_webhook_app(manager.webhook_router)
        await uvicorn.Server(
            uvicorn.Config(app, host=args.host, port=args.port, log_level="warning")
        ).serve()
    return 0


if __name__ == "__main__":
    main_guard(main, sys.argv[1:])
