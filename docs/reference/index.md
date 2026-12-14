# API reference

Generated from the docstrings of the installed package. Everything documented here is public; modules and names that start with
an underscore are internal ([Versioning](../versioning.md)).

| Page | Package | What it contains |
|---|---|---|
| [Clients](client.md) | `AnarchyBots.async_client`, `AnarchyBots.client`, `AnarchyBots.capabilities` | `AsyncAnarchyClient`, `AnarchyClient`, `BotCapabilities` |
| [REST resources](resources.md) | `AnarchyBots.resources` | one namespace per area, **with the endpoint-to-method table and upstream links** |
| [Models](models.md) | `AnarchyBots.models` | `Button`, `Embed`, `Message`, `BotIdentity`, `Profile`, ... |
| [Configuration](config.md) | `AnarchyBots.config` | `ClientConfig` and its sections |
| [Authentication](auth.md) | `AnarchyBots.auth` | `SecretToken`, credential providers |
| [Exceptions](exceptions.md) | `AnarchyBots.exceptions` | the hierarchy and one class per documented cause |
| [Events](events.md) | `AnarchyBots.events` | typed events, filters, dispatcher, poller |
| [Webhook](webhook.md) | `AnarchyBots.webhook` | verifier, receiver, router, framework adapters |
| [Commands](commands.md) | `AnarchyBots.commands` | the command framework |
| [Middleware](middleware.md) | `AnarchyBots.middleware` | request/response/event/command middleware |
| [Rate limits](rate-limits.md) | `AnarchyBots.rate_limits` | rules, limiter, backends |
| [Retry](retry.md) | `AnarchyBots.retry` | policy, idempotency tracker, circuit breaker |
| [Transport](transport.md) | `AnarchyBots.transport` | `RequestSpec`, transports, hooks |
| [Media](media.md) | `AnarchyBots.media` | sniffing, sources, processing, cache, URL guard |
| [Live](live.md) | `AnarchyBots.live` | room state machine, audio sources, manager |
| [Storage](storage.md) | `AnarchyBots.storage` | cursor/dedup/queue/state stores |
| [Observability](observability.md) | `AnarchyBots.observability` | logging, metrics, tracing |
| [Testing](testing.md) | `AnarchyBots.testing` | `FakeAnarchyServer`, `FakeClock`, signing |
| [Multi-bot](multibot.md) | `AnarchyBots.multibot` | `MultiBotManager`, `BotRegistry` |
| [CLI](cli.md) | `AnarchyBots.cli` | the `anarchy-bot` command |
| [Constants](constants.md) | `AnarchyBots.constants`, `AnarchyBots.utils` | upstream limits and helpers |

Upstream source of truth: <https://api.anarchyapps.org/developers/bots>. The machine-readable contract that this SDK was built
against lives in the repository's `contracts/` directory (see [Upstream contract](../upstream-contract.md)).
