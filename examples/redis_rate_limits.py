"""Redis rate limits: two workers of the SAME bot share one quota; one IP coordinator shares the address quota.

Why
---
Upstream rate limits (``bot-send``, ``bot-read``, ... see docs/rate-limiting.md) are charged per BOT, and
``bot-api-ip`` per ADDRESS, no matter how many processes you run. The SDK's default limiter is per client
object (in memory): two workers of one bot would each think they have the whole quota and the server
would answer 429 to the sum. A shared backend fixes that:

* ``RedisBackend`` keeps the buckets of a bot in Redis behind ONE atomic Lua script (all-or-nothing
  reservation across the bot buckets), so any number of processes draw from the same bucket. Keys are
  namespaced by the bot id (+ ``StorageConfig.namespace_prefix``), so bots never share state.
* ``IPCoordinator(name="egress-1")``: pass the SAME instance to every client of one process that leaves
  through the same address, so the ``bot-api-ip`` bucket (60 burst, 10/s, 20000/h) is shared fairly. In a
  multi-process deployment give the coordinator a Redis backend as well.
* The server stays authoritative: a 429 (``Retry-After`` + ``X-RateLimit-Rule``) still applies a cooldown
  to the named rule.

**Proxies must never be used to dodge a shared quota** and the SDK never rotates them: the limits are
platform quotas, whatever route the traffic takes.

What this example does
----------------------
Demo (``--demo``): two clients for the same bot send 3 messages each to two chats (6 sends; ``bot-send``
allows a burst of 5, then 1 per second). Run 1 uses separate in-memory limiters (each worker thinks it is
alone: nobody waits, the server would have refused the 6th). Run 2 shares a Redis backend (fakeredis, so no
server is needed): the 6th send waits for the refill. Real mode: ``ANARCHY_REDIS_URL`` (never printed)
and ``--yes``: two real clients share a real Redis and make a handful of read-only ``GET /me`` calls.

    pip install "AnarchyBots[redis]"            # real Redis; the demo also needs: pip install "fakeredis[lua]"
    python examples/redis_rate_limits.py --demo
    ANARCHY_BOT_TOKEN=anb_... ANARCHY_REDIS_URL=redis://localhost:6379/0 python examples/redis_rate_limits.py --yes

Security notes: the token and the Redis URL (it may contain a password) are read only from the environment
and never printed. Use a dedicated Redis database/user; keys contain the bot id and rule names only.
"""

from __future__ import annotations

import argparse
import asyncio
import os
import time

from _demo_support import DemoWorld, demo_server, get_token_from_env, main_guard, parse_demo_args

from AnarchyBots import AsyncAnarchyClient
from AnarchyBots.auth import SecretToken
from AnarchyBots.config import ClientConfig, StorageConfig
from AnarchyBots.rate_limits import IPCoordinator, RedisBackend

REDIS_ENV = "ANARCHY_REDIS_URL"


def _cli(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--yes",
        action="store_true",
        help="real mode: confirm a few read-only GET /me calls through the shared limiter",
    )
    parser.add_argument(
        "--calls",
        type=int,
        default=12,
        help="real mode: number of GET /me calls in total (default %(default)s)",
    )


#: A wait counts as "waited for quota" only when it lasted at least this long. The shared `bot-send` bucket
#: needs about a second to refill, whereas sub-millisecond scheduling jitter on a starved machine is not a quota
#: wait (and would make this demo flaky).
_REAL_WAIT = 0.25


def _waited(clients: list[AsyncAnarchyClient]) -> tuple[int, float]:
    rules = [
        rule
        for client in clients
        if (stats := client.rate_limit_stats())
        for rule in stats.rules.values()
        if rule.max_wait >= _REAL_WAIT
    ]
    return sum(r.waited for r in rules), sum(r.waited_seconds for r in rules)


async def _run_demo_pair(world: DemoWorld, *, shared: bool) -> tuple[int, float, float]:
    """Two clients of one bot send 3 messages each; returns (sends that waited, seconds waited, elapsed)."""
    import fakeredis  # the demo's stand-in for a Redis server

    second_chat = world.server.add_thread(title="Second chat")
    world.server.add_bot_to_thread(world.bot, second_chat)
    chats = [world.thread.thread_id, second_chat.thread_id]
    redis_server = fakeredis.FakeServer()  # one "Redis server" ...
    ip = IPCoordinator(name="egress-1")  # ... and one address-level coordinator for both clients
    clients: list[AsyncAnarchyClient] = []
    for _ in range(2):  # two "worker processes"
        backend = RedisBackend(fakeredis.FakeAsyncRedis(server=redis_server)) if shared else None
        clients.append(
            world.async_client(
                bot_id=world.bot.bot_id, rate_limit_backend=backend, ip_coordinator=ip
            )
        )
    started = time.monotonic()
    try:
        await asyncio.gather(
            *(clients[i % 2].messages.send(chats[i % 2], f"hello {i}") for i in range(6))
        )
        elapsed = time.monotonic() - started
        waited, seconds = _waited(clients)
    finally:
        for client in clients:
            await client.aclose()
    return waited, seconds, elapsed


async def _demo() -> int:
    results = {}
    for shared in (False, True):
        world = demo_server()
        results[shared] = await _run_demo_pair(world, shared=shared)
    for shared, (waited, seconds, elapsed) in results.items():
        mode = "shared Redis backend  " if shared else "separate local limiters"
        print(f"{mode}: sends that waited={waited}, waited={seconds:.1f}s, elapsed={elapsed:.1f}s")
    isolated, coordinated = results[False], results[True]
    # Separate limiters never wait for each other (the server would have answered 429); sharing does.
    return 0 if isolated[0] == 0 and coordinated[0] >= 1 else 1


async def _real(args: argparse.Namespace) -> int:
    url = os.environ.get(REDIS_ENV, "").strip()
    if not url:
        raise SystemExit(
            f"error: set {REDIS_ENV} (a redis:// URL; never passed on the command line or printed). Or use --demo."
        )
    if not args.yes:
        raise SystemExit(
            f"error: this will make {args.calls} read-only GET /me calls with two clients sharing your Redis. Add --yes to continue."
        )
    token: SecretToken = get_token_from_env()
    from pydantic import SecretStr

    # Config-driven way: StorageConfig(backend="redis") makes each client build a RedisBackend itself.
    config = ClientConfig(storage=StorageConfig(backend="redis", redis_url=SecretStr(url)))
    ip = IPCoordinator(name="egress-1")
    clients = [AsyncAnarchyClient(token, config=config, ip_coordinator=ip) for _ in range(2)]
    try:
        identity = await clients[0].me()  # the verified bot id namespaces the shared buckets
        print(f"bot {identity.bot.name!r}: sharing its rate-limit state through Redis")
        started = time.monotonic()
        await asyncio.gather(*(clients[i % 2].me() for i in range(args.calls)))
        print(
            f"{args.calls} calls in {time.monotonic() - started:.1f}s; waited (sends, seconds): {_waited(clients)}"
        )
    finally:
        for client in clients:
            await client.aclose()
    return 0


async def main(argv: list[str] | None = None) -> int:
    args = parse_demo_args(__doc__, argv=argv, extra=_cli)
    if args.demo:
        try:
            import fakeredis  # noqa: F401
        except ImportError:
            print('The demo needs fakeredis: pip install "fakeredis[lua]"')
            return 1
        return await _demo()
    return await _real(args)


if __name__ == "__main__":
    main_guard(main)
