# anarchy-bot-sdk

!!! warning "Unofficial SDK"
    `anarchy-bot-sdk` is a community project. It is **not affiliated with, endorsed by or supported by Anarchy**. The official
    reference is <https://api.anarchyapps.org/developers/bots> and always takes precedence over this documentation.

An asynchronous-first, fully typed Python SDK for the **Anarchy Bot API v1**: send messages with buttons, photos and rich cards,
receive events by polling or signed webhooks, manage the bot's profile, and join community live rooms, with a rate limiter, a
retry/idempotency engine and testing tools included.

```python
# doctest: run
import asyncio

from AnarchyBot import AsyncAnarchyClient


async def main() -> None:
    async with AsyncAnarchyClient(token=TOKEN) as bot:  # TOKEN: your bot token
        identity = await bot.me()
        await bot.send_message(thread_id="48213", content="Hello from Python!")


asyncio.run(main())
```

## Start here

<div class="grid cards" markdown>

- **[Quick start](quickstart.md)**: from zero to a bot that answers `!ping`
- **[Installation](installation.md)**: extras, platform notes, FFmpeg
- **[Authentication](authentication.md)**: tokens, providers, rotation
- **[Migration](migration.md)**: coming from `echo_bot.py` or the TypeScript client

</div>

## Guides

| Topic | Page |
|---|---|
| Every REST operation | [REST API](rest-api.md), [Profile](profile.md), [Images](media.md), [Sync and async](sync-and-async.md) |
| Messages | [Buttons and embeds](buttons-and-embeds.md) |
| Reliability | [Errors](errors.md), [Rate limiting](rate-limiting.md), [Retry and idempotency](retry-and-idempotency.md) |
| Receiving events | [Events and polling](events.md), [Webhooks](webhooks.md) |
| Building a bot | [Commands](commands.md), [Middleware](middleware.md), [Live audio](live-audio.md) |
| Running it | [Configuration](configuration.md), [Docker](docker.md), [Logging and metrics](logging-and-metrics.md), [Security](security.md) |
| Quality | [Testing](testing.md), [Troubleshooting](troubleshooting.md) |
| The upstream contract | [Upstream contract](upstream-contract.md), [API coverage](api-coverage.md), [Known limitations](known-limitations.md), [Native vs SDK](native-vs-sdk.md), [Versioning](versioning.md) |
| Internals | [Architecture](architecture.md), [Security assessment](security-assessment.md), [API reference](reference/index.md) |

## What you can rely on

* **Every documented endpoint and event type** of `/bot-api/v1` (contract snapshot **2026-12-01**; latest upstream changelog
  entry **2026-11-29**: photos and embeds) is implemented, and anything new upstream adds is tolerated, never fatal.
* **Nothing is retried blindly.** A message send carries one idempotency key from its first attempt; an upload or profile change
  that may or may not have happened raises `DeliveryUncertainError` instead of being repeated.
* **Secrets stay secret.** Tokens, webhook secrets, signatures and LiveKit grants are redacted from `repr`, logs, metrics and
  exceptions, and never sent to any host but the configured API origin.
* **One bot, one client.** Nothing per-bot is stored at module level, so many bots (even hundreds) can live in one process or each
  in its own container.
* **Honest about limits.** [Known limitations](known-limitations.md) lists where the official docs are ambiguous (for example the
  `Content-Type` of raw image uploads), and what the SDK does about it.

Supported Python: **3.11, 3.12, 3.13, 3.14**.
