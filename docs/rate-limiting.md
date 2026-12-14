# Rate limiting

Upstream limits are enforced per **rule**. Over a limit the server answers `429 rate_limited` with `Retry-After`
(seconds) and `X-RateLimit-Rule` (which rule). Each rule has a *burst* (what you can do in a row), a *refill rate*
and a *cap per window*. Two upstream facts shape the whole design:

* limits are **charged before any work**, also on a refused or a replayed request, so a retry costs quota too;
* `bot-api-ip` is **per address**, so bots that share an egress IP share that quota.

The SDK contains a client-side limiter that follows the upstream rules so well-behaved bots rarely see a `429` at all.
**The server stays authoritative**: if it says 429, the SDK obeys it.

## The upstream rules

Copied from the [upstream Limits table](https://api.anarchyapps.org/developers/bots#limites) (a test checks this table
against `AnarchyBots.rate_limits.DEFAULT_RULES`).

| Rule | Burst | Refill | Cap | Scope in the SDK | Routes |
|---|---|---|---|---|---|
| `bot-api-ip` | 60 | 10 / s | 20000 / h | per address (`IPCoordinator`) | all |
| `bot-read` | 10 | 1 / s | 1200 / h | per bot | `GET /me`, `GET /threads/:threadId`, `GET /threads/:threadId/messages/:messageId` |
| `bot-events` | 10 | 2 / s | 7200 / h | per bot | `GET /events`, `GET /webhook/failures` |
| `bot-send` | 5 | 1 / s | 300 / h | per bot | `POST /threads/:threadId/messages` |
| `bot-thread` | 3 | 1 / 2 s | 60 / 10 min | per bot **and chat** | `POST /threads/:threadId/messages`, `PATCH …/messages/:messageId`, `DELETE …/messages/:messageId` |
| `bot-edit` | 5 | 1 / 2 s | 300 / h | per bot | `PATCH …/messages/:messageId`, `DELETE …/messages/:messageId` |
| `bot-test` | 2 | 1 / 30 s | 20 / h | per bot | `POST /events/test` |
| `bot-profile` | 5 | 1 / 6 s | 300 / h | per bot | `PATCH /me` |
| `bot-icon` | 3 | 1 / 60 s | 10 / h | per bot | `PUT /me/icon`, `PUT /me/cover`, `POST /me/gallery` |
| `bot-media` | 5 | 1 / 6 s | 100 / h | per bot | `POST /media` |
| `bot-live` | 10 | 1 / 3 s | 300 / h | per bot | `GET /live-rooms`, `POST …/join`, `POST …/leave` |

Practical consequences: `GET /me` is limited (call it at start-up, not in a loop); a chat takes **60 sends/edits/deletes per
10 minutes**; the three image routes share 10 uploads an hour; a message send is charged to `bot-send` **and**
`bot-thread` (and `bot-api-ip`) at once.

!!! note "Scope of `bot-thread`"
    Upstream calls it "the chat limit". The SDK keeps one `bot-thread` bucket per (bot, chat), which is the reading of the
    docs that never under-counts. If the server disagrees, the `429` cooldown still corrects the SDK.

## What the limiter does

* **Token buckets + window caps**, one per rule, driven by a monotonic clock (immune to wall-clock jumps).
* **Atomic multi-bucket reservation**: a send either gets `bot-send`, `bot-thread` and `bot-api-ip` together or waits.
* **Fair FIFO waiting** with a bounded queue (`max_queue`) and a maximum wait (`max_wait`). A call that cannot be served
  in time raises `RateLimitWaitTimeoutError` (queue full: `RateLimitQueueFullError`): it never waits forever and never
  silently drops.
* **Cancellation-safe**: cancelling a waiting task returns its reservation and never starves the tasks behind it.
* **Every attempt is charged, retries included**, because upstream charges before any work.
* **On a `429`**: the SDK reads `X-RateLimit-Rule` and `Retry-After`, puts *that* rule into cooldown for at least that
  long, and retries only when the request is safe to retry (see [Retry and idempotency](retry-and-idempotency.md)). A
  huge `Retry-After` (above `RetryConfig.max_retry_after`) is raised to you instead of slept through. There are no retry
  storms: the cooldown applies to every waiting task of that bot.

```python
# doctest: run
import asyncio

from AnarchyBots import AsyncAnarchyClient
from AnarchyBots.testing import FakeClock

clock = FakeClock()  # virtual time, so this demo returns at once instead of waiting 6 s


async def main() -> None:
    async with AsyncAnarchyClient(token=TOKEN, clock=clock) as bot:
        for n in range(6):  # a chat allows 3 in a row, then one every 2 seconds
            await bot.send_message(THREAD_ID, f"message {n}")
        stats = bot.rate_limit_stats()
        print(
            stats.acquired,
            "slots taken;",
            stats.waited,
            "calls had to wait;",
            f"{stats.waited_seconds:.0f}s waited",
        )
        print(
            sorted(stats.rules)
        )  # per-rule numbers: acquired, waited, waited_seconds, max_wait, server_429s


asyncio.run(main())
```

## Configuration

`ClientConfig.rate_limit` ([`RateLimitConfig`](configuration.md)):

| Field | Default | Meaning |
|---|---|---|
| `enabled` | `True` | turn the local limiter off (the server still answers `429`; the SDK still obeys it) |
| `max_wait` | `30.0` | the longest one call may wait for quota |
| `max_queue` | `1000` | the most waiting calls before `RateLimitQueueFullError` |
| `include_ip_rule` | `True` | also account `bot-api-ip` |
| `rule_overrides` | `{}` | per-rule `burst`, `refill_interval` (seconds per token), `window_cap` |

Overrides **do not raise the server's limits**: use them to leave headroom (for example, send at half the allowed rate)
or to follow an upstream change before a new SDK release.

```python
# doctest: run-async
from AnarchyBots import AsyncAnarchyClient, ClientConfig
from AnarchyBots.config import RateLimitConfig, RuleOverride

config = ClientConfig(
    rate_limit=RateLimitConfig(
        max_wait=10.0,
        rule_overrides={"bot-send": RuleOverride(burst=2, refill_interval=2.0)},  # leave headroom
    )
)
async with AsyncAnarchyClient(token=TOKEN, config=config) as bot:
    await bot.send_message(THREAD_ID, "sent at half the allowed rate")
```

## Several bots in one process

Each client has **its own** buckets (per-bot rules never mix between bots). The address quota `bot-api-ip` must be shared
by the bots that leave through the same address; share one `IPCoordinator`:

```python
# doctest: run-async
from AnarchyBots import AsyncAnarchyClient
from AnarchyBots.rate_limits import IPCoordinator

egress = IPCoordinator(name="office-nat")  # one per egress address, never a module-level global
async with (
    AsyncAnarchyClient(token=TOKEN, ip_coordinator=egress) as bot_a,
    AsyncAnarchyClient(token=COMMUNITY_TOKEN, ip_coordinator=egress) as bot_b,
):
    await bot_a.me()
    await bot_b.me()  # both draw on the same bot-api-ip bucket
```

`MultiBotManager.create_client(...)` ([reference](reference/multibot.md)) does this for you: every client it creates shares one
`IPCoordinator`.

!!! danger "Never use proxies to get around a limit"
    Spreading traffic over proxies or addresses to dodge `bot-api-ip` or any other rule is not supported and is against the
    spirit of the platform's rules. The SDK has **no proxy rotation** and enforces the quotas regardless of proxy
    configuration. A proxy may only be configured by a trusted administrator for deployment isolation
    ([Configuration](configuration.md)).

## Several workers of the same bot (distributed)

Workers that run the **same bot** (for example behind a queue) must share its buckets, otherwise each worker spends the
whole quota. Use the Redis backend (`pip install "AnarchyBots[redis]"`); reservations are one atomic Lua script, so
concurrent workers cannot over-spend:

```python
# doctest: skip
from AnarchyBots import AsyncAnarchyClient, ClientConfig

config = ClientConfig.distributed(
    "redis://redis:6379/0"
)  # storage.backend="redis" also selects the Redis limiter
bot = AsyncAnarchyClient(token=TOKEN, config=config)
```

Keys are namespaced by the bot (`<prefix>:rl:<bot>:<rule>[:<chat>]`). Anything else (another store, a custom algorithm)
plugs in through the `RateLimitBackend` protocol (`rate_limit_backend=`). The Redis scripts are tested against a Redis
emulator only: load-test them against your real Redis before relying on them.

## Don't forget

* The limiter counts what **this process** sends. If other code (another script, the app itself) uses the same bot token,
  the server's `429` will still catch you: the SDK handles it, but the quota is shared.
* The upstream recipe for polling is respected: a long poll that returns empty in under a second is followed by a 1-2 s
  pause, never a tight loop.
