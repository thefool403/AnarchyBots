# Many bots in one process

`MultiBotManager` runs any number of bots in one asyncio application. Every bot stays **fully isolated**; the
manager only supervises, shares one address-level quota on purpose, and shuts everything down gracefully.
(The manager is an SDK convenience; Anarchy has no such concept. For independent processes you need no manager
at all - see [distributed-workers.md](distributed-workers.md).)

```python
import asyncio
from AnarchyBots.multibot import MultiBotManager


async def main(tokens: dict[str, str]) -> None:
    async with MultiBotManager() as bots:
        for name, token in tokens.items():
            bot = bots.create_client(
                name, token
            )  # own credentials, pool, limiter, cursor, handlers

            @bot.on("message")
            async def on_message(event, _name=name):
                print(_name, event.message.content)

        bots.start_all()  # verify + poll (or drain webhooks) per bot
        await bots.wait_ready()
        await asyncio.Event().wait()  # run until cancelled; leaving the block shuts down


asyncio.run(main(TOKENS))
```

## What is isolated, what is shared

| | per client (never shared) | shared only on purpose |
|---|---|---|
| credentials | token / provider | - |
| HTTP | connection pool, timeouts, hooks | one verifying **TLS context** (`tls_context=`; the manager shares one by default) |
| rate limits | per-bot and per-chat buckets | the **address** quota (`bot-api-ip`), via one `IPCoordinator` |
| events | cursor, de-duplication, dispatcher queue, handlers, commands, middleware | - |
| storage | its own in-memory storage (default) | an injected `Storage` (SQLite/Redis), namespaced by **verified bot id** |
| tasks / metrics | its own workers and metrics context | - |

There is no module-level mutable state anywhere in the SDK: two clients can only share what you pass to both.

!!! warning "Isolation boundary: state, not CPU"
    All bots of one manager share **one event loop**. A *synchronous* blocking call (a heavy computation, a
    blocking HTTP/DB driver) inside one bot's handler delays every other bot in that process. Keep handlers
    `async`, push CPU-bound work to `asyncio.to_thread`/a process pool, and run untrusted or heavy handlers in
    separate processes or containers (one process per bot is fully supported and is the strongest isolation).

### The shared address quota

Anarchy charges `bot-api-ip` (60 burst, 10/s, 20 000/h) to the **egress address**, before everything else. Bots
behind one address therefore share one quota that no single bot can see. Clients built with
`manager.create_client(...)` all use the manager's `IPCoordinator` (with its own in-memory backend), which grants
the quota **fairly (FIFO)** and bounds the wait (`RateLimitConfig.max_wait`). A client built elsewhere and added
with `manager.add(...)` uses whatever coordinator it was given: the manager warns, or raises with
`ManagerConfig(require_shared_ip=True)`.

!!! danger "Never use proxies or extra addresses to get around a quota"
    The server enforces every limit and the rules forbid circumventing them. The coordinator exists to
    *respect* a shared quota. There is no proxy rotation in this SDK.

Clients that share a bucket must agree on time: real clients share the process monotonic clock. (Tests that mix
several independent fake clocks over one shared bucket get nonsense - use one `FakeClock`.)

### One TLS context for the whole fleet

Every real `httpx` client otherwise builds its own TLS context, which parses the CA roots again
(about 0.2 s of CPU and 0.7 MB each: **21.7 s and +69.5 MB for 100 clients**, measured). `MultiBotManager` therefore builds **one**
verifying context lazily the first time a client with real sockets is created and hands it to every client it
creates (**0.043 s and +2.8 MB for the same 100 clients**). It is an attribute of that manager, never module
state; the SDK never closes, mutates or logs it.

```python
import ssl
from AnarchyBots.multibot import MultiBotManager

manager = MultiBotManager()  # builds and shares a default context
manager = MultiBotManager(tls_context=ssl.create_default_context())  # or bring your own
```

Rules: a supplied context must verify certificates and host names and refuse TLS older than 1.2 (weaker
ones need `NetworkConfig(admin_approved=True, allow_insecure_tls=True)`); a client whose config disables
verification, trusts another CA bundle or uses a different `http.http2` setting builds its own context
instead (httpcore sets the ALPN list on a context when it connects, so HTTP/1.1 and HTTP/2 clients must not
share one). A client you build yourself can take the same object: `AsyncAnarchyClient(token, tls_context=ctx)`.

## Identity: look bots up by what the server says

```python
await bots.verify_all()  # GET /me for each bot, bounded concurrency
client = bots.get_by_bot_id(bot_id)  # known only after verification; None otherwise
```

A bot is indexed by the id the **server** reported for its token - never by an id you claim. Two names that
verify to the same bot are refused (`DuplicateBotError`): they would split one event queue. Allow it only on
purpose with `ManagerConfig(allow_duplicate_identities=True)`.

## Workers

`bots.start(name)` / `start_all()` start one supervised worker per bot. The worker verifies the bot, picks the
delivery path from the **verified** `eventsMode` (polling: the poller; webhook: drain its durable queue), and
supervises it.

| state | meaning |
|---|---|
| `created` | registered, no worker yet |
| `starting` | verifying (`GET /me`, bounded by `startup_concurrency`) and starting delivery |
| `running` | polling (first poll answered) or draining its webhook queue |
| `standby` | another process holds this bot's polling lease; waiting to take over (**not** a failure) |
| `restarting` | crashed; backing off before the next attempt |
| `stopping` / `stopped` | graceful stop in progress / done |
| `failed` | terminal for **this bot only** |

**Failure policy** (`ManagerConfig`):

* *Terminal* errors end the worker in `failed` without retries: `invalid_token`, `webhook_mode`, configuration
  errors, a duplicate identity, any other 4xx the server will repeat (`429` excepted).
* *Anything else* (an unexpected crash, a lost lease) restarts with exponential back-off
  (`restart_initial_delay` × `restart_multiplier`, capped at `restart_max_delay`, ±`restart_jitter`), at most
  `max_restarts` times in a row; a worker that stayed up for `healthy_after` seconds starts over. Then `failed`
  (circuit open). `await bots.restart(name)` revives it with a fresh budget.
* *Transient* poll errors (429/5xx/network) never reach the supervisor: the poller backs off by itself.

One bot's crash, auth failure or slow handler never touches another bot's worker.

## Reporting

```python
@bots.on_error
async def report(name: str, bot_id: str | None, exc: BaseException) -> None: ...


bots.status(name)  # WorkerStatus: state, mode, restarts, last_error (redacted), handled, polls
bots.stats()  # ManagerStats: counts by state, per-bot statuses, ip_coordinator name
```

Snapshots contain counters and a short redacted error text - no chat content, no credentials.

## Bounded resources

`ManagerConfig(max_bots=1000, startup_concurrency=16, ...)`: registration beyond `max_bots` raises
`ManagerFullError`; start-up `GET /me` calls are limited so a 500-bot start does not hammer the shared quota;
each bot's queue and concurrency come from its own `EventConfig`.

## Webhook bots

```python
await bots.register_webhook("shop", "route-8f3a9c1e-77", [WEBHOOK_SECRET])  # verifies the bot first
bots.start("shop")  # drains its durable queue

# in your HTTP endpoint (any framework):
result = await bots.webhook_router.handle(route, raw_body, request.headers)
```

One unique route per bot. The router resolves a route to the **verified** bot id and the receiver rejects any
delivery whose *signed body* names another bot: a route or header is never identity. Receivers share the
manager's storage (de-duplication and the durable queue), namespaced per bot. See [webhooks.md](webhooks.md).

## Removing and shutting down

* `await bots.stop(name)` - stop one worker; its client stays registered and usable for REST calls.
* `await bots.remove(name)` - stop, drop its webhook routes, unregister, and close the client **if the manager
  created it** (`close=True/False` overrides).
* `await bots.shutdown(timeout=None)` (also `async with`) - stops all workers concurrently, closes the router and
  every owned client. Workers drain up to the deadline; whatever is still running is cancelled and awaited, so no
  task or connection outlives the call. Idempotent; cancelling the surrounding task triggers it too.

## What is verified

The test-suite runs **100 synthetic bots** on one fake server with the real client, transport and limiter and
asserts: no credential crossover (each request carries its own token; per-bot server-side request counts equal
the client's own attempts), no cursor/event/command-registry crossover, independent failures (revoked tokens,
raising handlers, crashing workers), independent stop/remove, fair pacing through the shared quota, no leaked
tasks and bounded handles/memory after shutdown, and cancellation mid-run. See `tests/integration/multibot/`.
