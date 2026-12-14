# Docker deployment

The SDK is designed so that **one bot = one process = one container** works perfectly: a client owns its credentials,
connection pool, rate-limit state, cursor and task lifecycle, with no shared module-level state. Provisioning containers
(Kubernetes, Compose, Nomad...) is your platform's job; this page shows the bot side.

## The worker

A polling worker needs no public URL, which makes it the simplest thing to containerize. It must (1) read its secrets from
the environment, (2) stop **cleanly** on `SIGTERM` (Docker sends it on `docker stop`), and (3) keep its cursor between
restarts.

```python
# doctest: run
import asyncio
import contextlib
import signal

from AnarchyBot import AsyncAnarchyClient, Button


async def run_worker(token: str, stop: asyncio.Event) -> None:
    async with AsyncAnarchyClient(token=token) as bot:  # closing the client closes the pool cleanly
        await bot.me()  # fails fast on a bad token

        @bot.command("ping")
        async def ping(ctx) -> None:
            await ctx.reply("pong", buttons=[Button(id="again", label="Again")])

        poller = asyncio.create_task(bot.run_polling(after="0", wait=0), name="poll-events")
        stopper = asyncio.create_task(stop.wait(), name="wait-for-stop")
        done, _ = await asyncio.wait({poller, stopper}, return_when=asyncio.FIRST_COMPLETED)
        stopper.cancel()
        await bot.stop_polling()  # graceful: running handlers finish, the cursor is saved
        await asyncio.gather(poller, stopper, return_exceptions=True)
        if poller in done and not poller.cancelled():
            poller.result()  # the loop itself failed (e.g. invalid token): raise it, do not hide it


async def main(token: str) -> None:
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGTERM, signal.SIGINT):
        with contextlib.suppress(NotImplementedError):  # Windows has no loop.add_signal_handler
            loop.add_signal_handler(sig, stop.set)
    await run_worker(token, stop)


# --- demo only: the real worker is just `asyncio.run(main(os.environ["ANARCHY_BOT_TOKEN"]))` ---
server.say(thread, user, "!ping")  # someone writes in the chat
stop_demo = asyncio.Event()


async def demo() -> None:
    asyncio.get_running_loop().call_later(0.5, stop_demo.set)  # stands in for docker stop (SIGTERM)
    await run_worker(TOKEN, stop_demo)


asyncio.run(demo())
print("worker stopped cleanly; messages in the chat:", len(thread.messages))
```

Why this shape:

* **Graceful stop**: `SIGTERM` sets an event; `stop_polling()` lets handlers that are running finish and saves the cursor, then
  the client closes its pool: nothing is left half-done. Design handlers to be idempotent anyway (delivery is at-least-once
  and the SDK de-duplicates on `eventId`). Without the decorators you can iterate `bot.events.stream()` yourself instead.
* **No lost events on restart**: persist the cursor (below). After a restart the worker continues from it: "you lose and
  repeat nothing", as upstream puts it.
* **Fail fast**: a rejected token (`401`) or a webhook-configured bot (`409`) stops the loop with an exception instead of
  retrying forever; let the container exit non-zero and let your orchestrator alert.

## Persisting the cursor

The default storage is in memory, so a restart starts from the newest event. Use SQLite on a mounted volume (one file
per bot, namespaced by the verified bot id) or Redis:

```python
# doctest: skip
from AnarchyBot import AsyncAnarchyClient, ClientConfig, StorageConfig

config = ClientConfig.docker_worker()  # SQLite at /data/anarchy-bot.sqlite3, INFO logs, modest pool
# ...or choose the path yourself:
config = ClientConfig(storage=StorageConfig(backend="sqlite", sqlite_path="/data/anarchy.sqlite"))
bot = AsyncAnarchyClient(token=TOKEN, config=config)
```

`ClientConfig.docker_worker()` is a ready-made preset for exactly this scenario (modest pool, `INFO` logging, bounded
queues, cursor and de-duplication in SQLite at `/data/anarchy-bot.sqlite3`: mount a volume there or the cursor is lost with
the container); see [Configuration](configuration.md#3-independent-docker-bot-worker). Cursors and de-duplication ids contain **no
chat content or personal data**.

## Dockerfile

```dockerfile
FROM python:3.12-slim AS base
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 PIP_NO_CACHE_DIR=1

# non-root user; the only writable place is /data
RUN useradd --create-home --uid 10001 bot && mkdir /data && chown bot /data
WORKDIR /app
COPY requirements.txt .
RUN pip install -r requirements.txt            # contains: anarchy-bot-sdk==<pinned version>
COPY worker.py .
USER bot
VOLUME ["/data"]

# The token is NOT baked into the image: it arrives as an environment variable or a mounted secret.
CMD ["python", "worker.py"]
```

Pin the SDK version (`anarchy-bot-sdk==0.2.0`) and rebuild images on dependency updates. Never copy `.env` files into
an image (the repository's `.gitignore` and your `.dockerignore` should both exclude them).

## One container per bot (Compose)

```yaml
services:
  bot-music:
    build: .
    init: true                       # forwards SIGTERM and reaps zombies
    stop_grace_period: 30s
    restart: unless-stopped
    read_only: true
    tmpfs: [/tmp]
    volumes: ["music-data:/data"]
    environment:
      ANARCHY_BOT_TOKEN_FILE: /run/secrets/music_token   # read it in worker.py (see below)
    secrets: [music_token]
  bot-moderation:
    build: .
    init: true
    stop_grace_period: 30s
    restart: unless-stopped
    read_only: true
    tmpfs: [/tmp]
    volumes: ["moderation-data:/data"]
    environment:
      ANARCHY_BOT_TOKEN_FILE: /run/secrets/moderation_token
    secrets: [moderation_token]

secrets:
  music_token: { file: ./secrets/music_token.txt }          # git-ignored
  moderation_token: { file: ./secrets/moderation_token.txt }
volumes:
  music-data: {}
  moderation-data: {}
```

Each container has its own token, its own SQLite file, its own connection pool and its own rate-limit state, so one bot
crashing, being rate-limited or being banned cannot affect another. Remember the one **shared** thing upstream defines:
`bot-api-ip` is per address, so containers leaving through the same IP share that quota. If you run many bots from one
address, coordinate them with the Redis backend (see [Rate limiting](rate-limiting.md)); do not use proxies to get around it.

Reading a token from a mounted secret file (instead of an environment variable) keeps it out of `docker inspect`:

```python
# doctest: skip
import os
from pathlib import Path

token_file = os.environ.get("ANARCHY_BOT_TOKEN_FILE")
token = (
    Path(token_file).read_text(encoding="utf-8").strip()
    if token_file
    else os.environ["ANARCHY_BOT_TOKEN"]
)
```

## Health checks

A polling bot has no HTTP port. Write a heartbeat file from inside the event loop and let Docker check its age; this proves
the loop is alive and not stuck:

```python
# doctest: skip
async def heartbeat(path: str = "/tmp/heartbeat", every: float = 15.0) -> None:
    while True:
        Path(path).write_text(str(time.time()), encoding="utf-8")
        await asyncio.sleep(every)
```

```dockerfile
HEALTHCHECK --interval=30s --timeout=5s --start-period=20s --retries=3 \
  CMD python -c "import os,sys,time; sys.exit(0 if time.time()-os.path.getmtime('/tmp/heartbeat') < 60 else 1)"
```

A heartbeat does **not** prove the bot is receiving events. For that, alert on the metrics instead
(`anarchy_api_errors_total{cause="invalid_token"}`, `anarchy_events_missed_total`; see [Logging and metrics](logging-and-metrics.md))
and, for webhook bots, on `webhooks.health()` (`paused`, `failure_streak`).

## Webhook containers

A webhook bot is the same container plus an HTTP port behind your TLS terminator. Delivery needs a public `https` URL
(no localhost, no private addresses, no redirects), and Anarchy waits only **5 seconds** for your `2xx`. Verify, enqueue durably, answer, and do the
work afterwards: see [Webhooks](webhooks.md). Switching a bot between polling and webhook is done in the Anarchy app or portal, not
through the API.

## Checklist

- [ ] one container per bot, non-root, read-only filesystem except `/data`
- [ ] token and webhook secret from a secret store, never in the image or the repository
- [ ] `init: true` / `tini`, `stop_grace_period`, handler for `SIGTERM`
- [ ] cursor on a volume (SQLite) or Redis; handlers idempotent
- [ ] `restart: unless-stopped`, but alert on a worker that exits repeatedly (invalid token, `webhook_mode`)
- [ ] SDK version pinned; logs to stdout with redaction on (the default)
