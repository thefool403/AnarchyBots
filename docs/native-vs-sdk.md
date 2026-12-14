# Native Anarchy features vs SDK conveniences

This SDK adds a lot on top of the HTTP API. It is useful to know which behaviour **belongs to Anarchy** (documented upstream, the
same from any language) and which is **provided by this package** (and so is absent if you talk to the API directly or use another
client). The upstream reference is <https://api.anarchyapps.org/developers/bots>; where it and this SDK differ, upstream wins.

## Native to Anarchy

| Feature | Upstream behaviour |
|---|---|
| Authentication | `Authorization: Bot anb_…`; `401 invalid_token` for every bad-token case |
| Endpoints | the 17 documented routes of `/bot-api/v1` (see [API coverage](api-coverage.md)) |
| Errors | `anarchy:error` stable causes, `anarchy:field`, `anarchy:statuscode` that repeats across causes |
| Rate limits | 11 rules, `429` with `Retry-After` and `X-RateLimit-Rule`; **charged before any work**, also on refused or replayed requests |
| Idempotency | `Idempotency-Key` (1-64 chars, 10-minute window), `Idempotent-Replayed: true` |
| Events | the 13 event types, `eventId`, cursor, long polling (0-25 s), `missed`, 24 h / 1000-event queue |
| Webhook delivery | HMAC-SHA256 signature, 5 s answer deadline, 3 attempts on network/5xx, pause after 10 failures, 4 in flight |
| Command parsing for community bots | the **server** splits `!play lofi` using the bot's prefix and tells you `trigger` and `command` |
| Roles in events | `author.role` (100 Agent / 101 leader / 102 curator, `null` for non-members) and `author.level` |
| Message rules | 1-2000 characters, 5 buttons, 15-minute edit window, buttons can only be removed |
| Photos and embeds | `POST /media` then `image` / `embed`; an image must be hosted by Anarchy |
| Profile | bio, colours, cover animation, gallery (`refId`), always the `🤖 BOT` mark |
| Live rooms | the LiveKit **grant** (`url`, `token`, `identity`), 60 s lifetime, `room.*` events, 3 rooms, 30-minute kick cooldown |
| Moderation | staff can remove a bot; the Agent revokes a community bot; the Team can ban any bot |

## Provided by this SDK (not by Anarchy)

| Convenience | Where | Note |
|---|---|---|
| Async **and** sync clients, typed models, snake_case names | [Sync and async](sync-and-async.md) | upstream only defines JSON |
| Local validation of every limit (`ValidationError`) | [Buttons and embeds](buttons-and-embeds.md) | saves a wasted, charged request |
| Client-side **rate limiter** (token buckets, fairness, distributed Redis backend) | [Rate limiting](rate-limiting.md) | the server stays authoritative |
| **Retry engine**, backoff, circuit breaker, `DeliveryUncertainError` | [Retry](retry-and-idempotency.md) | upstream gives rules; the SDK applies them |
| Automatic **idempotency keys**, one per logical send | [Retry](retry-and-idempotency.md) | upstream only offers the header |
| Per-cause **exception classes** | [Errors](errors.md) | |
| **Cursor persistence**, `invalid_cursor` recovery, never-tight-loop polling, single-poller guard | [Events](events.md) | upstream describes the recipe |
| Event **de-duplication**, filters, dispatcher, ordered per-chat handling, deletion hooks | [Events](events.md) | at-least-once is upstream's guarantee; the SDK never claims exactly-once |
| **Webhook receiver**: verification, replay protection, durable-queue ack, multi-bot routing, Starlette/FastAPI/Flask adapters | [Webhooks](webhooks.md) | upstream gives the algorithm |
| **Command framework**: aliases, groups, typed arguments, cooldowns, permission policies, help | [Commands](commands.md) | built on the server's `command` split |
| **Slash `/` and backslash `\` parsing** | [Commands](commands.md) | **application-level text parsing only**. It is *not* native slash-command registration: Anarchy has none, and `/` is not even an allowed command prefix |
| Button-interaction routing and authorizers | [Commands](commands.md) | upstream only tells you the button id and who pressed |
| **Middleware** | [Middleware](middleware.md) | |
| **Media pipeline**: sniffing, size checks, optional Pillow resizing, per-bot cache, URL guard | [Images](media.md) | upstream validates server-side |
| Gallery helpers (reorder, caption, remove), `edit_text_or_remove_buttons` | [Profile](profile.md) | composed from the documented calls |
| **Live-room manager**: state machine, grant expiry, LiveKit connection, audio sources, FFmpeg decoding, playlists | [Live audio](live-audio.md) | upstream provides only the grant and events; **no music provider** is included |
| **Multi-bot manager**: supervised per-bot workers, one shared address quota, bounded resources, graceful shutdown | [Reference: multi-bot](reference/multibot.md) | each bot stays fully isolated; one bot's failure never ends another |
| Logging, metrics, tracing | [Logging and metrics](logging-and-metrics.md) | off by default |
| Config presets, `ClientConfig.from_env()` | [Configuration](configuration.md) | opt-in |
| `FakeAnarchyServer`, `FakeClock`, signing helpers | [Testing](testing.md) | |
| CLI (`anarchy-bot`) | [CLI](cli.md) | read-only diagnostics by default |

## Not possible at all (neither Anarchy nor this SDK)

Upstream says a bot **cannot**: be in private chats or groups, send or receive direct messages, send media other than images,
read a chat's history, see the member list, or hear a room's audio. Consequently the SDK offers no such feature, and it has no
modals, dropdowns, native slash commands, bot-token creation, or API to switch between polling and webhook (that is done in the
Anarchy app or portal). The SDK does not use private or undocumented endpoints and has no way to bypass rate limits or device
checks.
