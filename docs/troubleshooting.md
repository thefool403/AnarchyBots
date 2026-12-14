# Troubleshooting

## "My bot receives nothing"

The upstream checklist ([Receiving events](https://api.anarchyapps.org/developers/bots#eventos)), mapped to what the SDK
can tell you. The function below runs all the checks that need only your token; it is executed by the documentation tests,
so you can paste it into a script:

<!-- doctest-setup
server.say(thread, user, "!ping")
-->
```python
# doctest: run
import asyncio

from AnarchyBot import AsyncAnarchyClient
from AnarchyBot.exceptions import WebhookModeError


async def diagnose(bot: AsyncAnarchyClient) -> list[str]:
    findings: list[str] = []
    identity = await bot.me()  # GET /me (limited: do not call it in a loop)
    info = identity.bot
    findings.append(
        f"{info.name}: {info.kind} bot, events mode '{info.events_mode}', prefix '{info.command_prefix}'"
    )

    # 1. Is the chat in threadList?
    if identity.threads:
        findings.append(
            "in chats: " + ", ".join(f"{t.thread_id} ({t.title})" for t in identity.threads)
        )
    else:
        findings.append("NOT in any chat: a community leader must add the bot by its botId")

    # 2. Polling: does the bot have a webhook? (the two modes are exclusive)
    if info.events_mode == "polling":
        try:
            page = await bot.events.poll(after="0", wait=0)
            findings.append(
                f"polling works: {len(page.events)} event(s) kept, cursor {page.cursor}, missed={page.missed}"
            )
        except WebhookModeError:
            findings.append(
                "this bot has a webhook, so polling answers 409: remove the webhook or receive by webhook"
            )
    else:
        # 3. Webhook: paused? last failure? do you answer 2xx in under 5 s?
        health = identity.webhook
        if health is not None:
            findings.append(
                f"webhook paused={health.paused}, failure streak={health.failure_streak}, last failure: {health.last_failure_reason}"
            )
        failures = await bot.webhooks.failures(5)
        for failure in failures.failures:
            findings.append(
                f"failed delivery {failure.event_id}: {failure.reason} status={failure.status} attempts={failure.attempts}"
            )

    # 4. Community bot: only commands, mentions and replies reach it (unless the Agent granted read-all)
    if info.kind == "community" and not info.read_all_messages:
        findings.append(
            "community bot without read-all: only '!command', mentions and replies to the bot arrive"
        )
    return findings


async def main() -> None:
    async with AsyncAnarchyClient(token=TOKEN) as bot:
        for line in await diagnose(bot):
            print(line)


asyncio.run(main())
```

Then work through the rest of the upstream list:

| Check | How to see it with the SDK |
|---|---|
| Is the chat in `threadList` / is `eventsMode` what you expect? | `await bot.me()` → `identity.threads`, `identity.bot.events_mode`; `await bot.capabilities()` summarizes what this bot kind may do |
| Polling: do you call at least once every 24 h? | the queue **stops filling after 24 h without a call**; the next call wakes it and you will see `page.missed == True` (the SDK reports it through `on_missed` and the `anarchy_events_missed_total` metric) |
| Does the bot have no webhook? | `WebhookModeError` (`409 webhook_mode`) from `events.poll()`; the poller stops instead of retrying |
| Webhook: `paused`? `lastFailureReason`? | `await bot.webhooks.health()`; `await bot.webhooks.failures(20)` (delivery data only, never the event) |
| Do you answer `2xx` in under 5 s? | `await bot.webhooks.test()` sends a `ping` through the real delivery path and reports `via`, `ok`, `attempts`, `status`, `duration_ms` and, on failure, `reason` (`http_error`, `timeout`, `network`, `busy`, `url_rejected`) with `detail`. Limit: 20 test calls an hour |
| Community bot: prefix + a letter, a mention, or a reply? | the prefix must be followed by a letter (`!play`; `!!!` and `! hi` are not commands) |
| Did a person write it? | messages from bots, photos, voice notes and notices never arrive as events |

!!! tip "The CLI does the same without code"
    The `anarchy-bot doctor` command (see the [CLI guide](cli.md)) runs equivalent checks from a terminal, reads the token
    from the environment or a secure prompt, and never prints it. `anarchy-bot webhook-test` and `anarchy-bot webhook-failures`
    cover the webhook items. Diagnostics never send chat messages.

## Messages "send" but do not appear / are posted twice

* **Posted twice**: you retried a send without an `Idempotency-Key` yourself (curl, another script). The SDK's sends always carry one:
  see [Retry and idempotency](retry-and-idempotency.md). `DeliveryUncertainError` means "unknown": ask again with its `idempotency_key`.
* **`not_in_chat`**: the bot was removed from the chat (or a community bot is only present through the live room).
* **`invalid_content` / `message_too_long`**: 1-2000 characters; a photo or an embed may be sent *without* text (an empty text
  is still invalid).

## Errors you may meet

| You see | Meaning | Do |
|---|---|---|
| `ConfigurationError: the bot token ...` | the token is empty or contains whitespace/control characters (often a trailing newline from a file) | `.strip()` it when reading from a file |
| `InvalidTokenError` | wrong, rotated, deleted or banned bot | use the new token (`bot.replace_token(...)`); it is never retried |
| `RateLimitError` | the server limited you; `exc.rule` says which | see [Rate limiting](rate-limiting.md) |
| `RateLimitWaitTimeoutError` | the **local** limiter would have made you wait longer than `max_wait` | send less, or raise `RateLimitConfig.max_wait` |
| `RequestTimeoutError` (`exc.phase`) | connect / read / write / pool / total timeout | check connectivity; tune `HTTPConfig` |
| `NetworkError` (TLS) | certificate problem (corporate proxy, wrong clock) | fix the trust store; never disable verification in production |
| `ProtocolError` | not JSON, an unexpected redirect, an oversized body | usually a proxy or captive portal in the way |
| `MissingDependencyError` | a feature needs an extra | run the `pip install "anarchy-bot-sdk[...]"` in the message |
| `ClosedClientError` | used after `close()` | create the client once and keep it open |
| `CapabilityError` / `not_community_bot` | a developer bot tried to join a live room | live rooms are for community bots |
| `ValidationError` (`exc.field`) | a value breaks an upstream limit locally; nothing was sent | fix the value |

## See what the SDK is doing

Enable request logging and metrics ([Logging and metrics](logging-and-metrics.md)); the log lines name the endpoint template,
status, cause, attempt and latency, never the token or the chat text. `bot.rate_limit_stats()` and `bot.pool_stats()` answer
"am I being throttled?" and "is the pool exhausted?" without any setup.

## Still stuck?

Check the [known limitations](known-limitations.md): they list every place where the upstream documentation is silent or
ambiguous. When you report a bug, include the SDK and Python versions, the error class and `exc.cause`/`exc.endpoint`, and
**never** a token, webhook secret or signature.
