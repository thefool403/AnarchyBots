# Distributed workers and Docker

The SDK works the same whether bots share a process, run in separate containers, or several workers serve
the same bot. Provisioning containers is **outside** the SDK: it only gives you correct, isolated building
blocks.

## Pattern 1: one container per bot (no manager needed)

One `AsyncAnarchyClient` per process *is* the isolation: separate credentials, pool, rate-limit state, cursor and
handlers by construction.

```python
# worker.py - the whole container
import asyncio, os
from AnarchyBots import AsyncAnarchyClient
from AnarchyBots.auth import EnvCredentialProvider
from AnarchyBots.config import ClientConfig


async def main() -> None:
    config = ClientConfig.docker_worker()
    async with AsyncAnarchyClient(
        credentials=EnvCredentialProvider("BOT_TOKEN"), config=config
    ) as bot:

        @bot.on("message")
        async def on_message(event): ...

        await bot.run_polling()


asyncio.run(main())
```

```yaml
# compose.yaml (sketch)
services:
  bot-a:
    build: .
    environment:
      BOT_TOKEN: ${BOT_A_TOKEN}        # from your orchestrator's secret store or an untracked .env file
    volumes:
      - bot_a_data:/data               # ClientConfig.docker_worker(): cursor, webhook de-dup + durable queue in /data/anarchy-bot.sqlite3
    stop_grace_period: 40s             # longer than the drain time; SIGTERM -> graceful stop
    restart: unless-stopped
volumes:
  bot_a_data: {}
```

* The token is read from the environment **only because you chose `EnvCredentialProvider`**; the SDK never reads
  the environment implicitly. Never bake tokens into images or commit them. For Docker/Kubernetes *file* secrets
  read the file yourself: `AsyncAnarchyClient(token=Path("/run/secrets/bot_a").read_text().strip())`.
* `docker stop` sends SIGTERM: cancel the main task (`loop.add_signal_handler(signal.SIGTERM, task.cancel)` on
  POSIX) - `run_polling()` then stops the worker with a bounded drain, flushes the cursor and closes the pool.
* `ClientConfig.docker_worker()` persists the polling cursor (and a webhook receiver's de-duplication marks and durable
  queue) in SQLite under `/data`: mount a volume there if a restart must not replay a page (the dispatcher's own
  de-duplication window is in memory, so keep handlers idempotent) (or use Redis through `ClientConfig.distributed(redis_url)`).

## Pattern 2: several workers for the same bot (hot standby)

Two processes polling one bot would split its queue. Give them a **shared** storage and let the lease decide:

```python
cfg = ClientConfig.distributed(
    redis_url="redis://redis:6379/0"
)  # storage + rate-limit backend on Redis
bot = AsyncAnarchyClient(token=TOKEN, config=cfg)
await bot.run_polling()  # lease=True by default
```

* The first poller takes a lease in `client.storage.state` (renewed every third of its TTL). A second one raises
  `PollerConflictError`; under a `MultiBotManager` that worker simply waits in **`standby`** and takes over as
  soon as the lease is released (graceful stop) or expires (crash).
* Both share the cursor, so the standby continues exactly where the active worker stopped.
* Rate-limit buckets live in the shared backend, namespaced by the verified bot id, so two workers do not
  double-spend the bot's quota. The address quota (`bot-api-ip`) is shared through an `IPCoordinator` with a
  shared backend if several processes sit behind one address.

!!! warning "What is and is not verified"
    The lease, cursor and standby logic is tested against the in-memory and SQLite storages and (via
    `fakeredis`) the Redis implementation. The Redis Lua scripts have **not** been run against a real Redis
    server in this repository's test-suite; run your own integration test before relying on them in production.

## Pattern 3: a webhook fleet

Webhook mode needs a public https endpoint that answers 2xx in under 5 s. Terminate TLS in front of your app, run
one `MultiBotManager` (or one `WebhookRouter`) behind it with a unique route per bot, and a **durable** shared
queue (SQLite/Redis) so an accepted event survives a crash:

1. `await manager.register_webhook(name, route, [secret])` per bot.
2. `result = await manager.webhook_router.handle(route, raw_body, headers)` in the HTTP handler; return
   `result.status` immediately.
3. Workers (`manager.start_all()`) drain the queue into each bot's dispatcher out of band.

Several app replicas may serve the same routes if they share the dedup store and the queue (de-duplication is an
atomic check-and-mark per verified `eventId`). Keep secrets in your secret store and rotate with
`receiver.verifier.replace_secrets([new, old])`. Whether a bot uses a webhook is set in the Anarchy app/portal -
there is no API to change it.

## Health and observability

* `manager.stats()` / `bot.runtime_stats()` give counters for readiness endpoints; a worker in `failed` means a
  terminal error for exactly that bot (`status.last_error_cause` is the stable `anarchy:error`).
* Plug `MetricsRecorder`/Prometheus/OpenTelemetry adapters into the clients (off by default); labels are bounded
  (no user, message or thread ids).
* Logs never contain tokens, signatures or message content.

## Checklist

* [ ] one token per bot, from a secret store; never in images, logs or repositories
* [ ] graceful stop on SIGTERM with a grace period longer than the drain time
* [ ] a durable `StorageConfig` if restarts must not replay events (and always make handlers idempotent)
* [ ] shared storage + lease for any bot served by more than one process
* [ ] one `IPCoordinator` per egress address; **no** proxy rotation to dodge limits
* [ ] webhook endpoints answer in < 5 s and verify the **raw** body
