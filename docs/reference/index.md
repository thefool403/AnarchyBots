# API reference

Generated from the docstrings of the installed package. Everything documented here is public; modules and names that start with
an underscore are internal ([Versioning](../versioning.md)).

| Page | Package | What it contains |
|---|---|---|
| [Clients](client.md) | `AnarchyBot.async_client`, `AnarchyBot.client`, `AnarchyBot.capabilities` | `AsyncAnarchyClient`, `AnarchyClient`, `BotCapabilities` |
| [REST resources](resources.md) | `AnarchyBot.resources` | one namespace per area, **with the endpoint-to-method table and upstream links** |
| [Models](models.md) | `AnarchyBot.models` | `Button`, `Embed`, `Message`, `BotIdentity`, `Profile`, ... |
| [Configuration](config.md) | `AnarchyBot.config` | `ClientConfig` and its sections |
| [Authentication](auth.md) | `AnarchyBot.auth` | `SecretToken`, credential providers |
| [Exceptions](exceptions.md) | `AnarchyBot.exceptions` | the hierarchy and one class per documented cause |
| [Events](events.md) | `AnarchyBot.events` | typed events, filters, dispatcher, poller |
| [Webhook](webhook.md) | `AnarchyBot.webhook` | verifier, receiver, router, framework adapters |
| [Commands](commands.md) | `AnarchyBot.commands` | the command framework |
| [Middleware](middleware.md) | `AnarchyBot.middleware` | request/response/event/command middleware |
| [Rate limits](rate-limits.md) | `AnarchyBot.rate_limits` | rules, limiter, backends |
| [Retry](retry.md) | `AnarchyBot.retry` | policy, idempotency tracker, circuit breaker |
| [Transport](transport.md) | `AnarchyBot.transport` | `RequestSpec`, transports, hooks |
| [Media](media.md) | `AnarchyBot.media` | sniffing, sources, processing, cache, URL guard |
| [Live](live.md) | `AnarchyBot.live` | room state machine, audio sources, manager |
| [Storage](storage.md) | `AnarchyBot.storage` | cursor/dedup/queue/state stores |
| [Observability](observability.md) | `AnarchyBot.observability` | logging, metrics, tracing |
| [Testing](testing.md) | `AnarchyBot.testing` | `FakeAnarchyServer`, `FakeClock`, signing |
| [Multi-bot](multibot.md) | `AnarchyBot.multibot` | `MultiBotManager`, `BotRegistry` |
| [CLI](cli.md) | `AnarchyBot.cli` | the `anarchy-bot` command |
| [Constants](constants.md) | `AnarchyBot.constants`, `AnarchyBot.utils` | upstream limits and helpers |

Upstream source of truth: <https://api.anarchyapps.org/developers/bots>. The machine-readable contract that this SDK was built
against lives in the repository's `contracts/` directory (see [Upstream contract](../upstream-contract.md)).
