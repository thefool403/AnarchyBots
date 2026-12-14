# Webhooks

> **Native vs SDK.** Everything in "What Anarchy does" is documented upstream
> (<https://api.anarchyapps.org/developers/bots#eventos>, retrieved 2026-12-01). Everything in
> "What the SDK adds" is a convenience of this unofficial package, not an Anarchy feature.

A bot receives events either by **polling** (`GET /events`) or by **webhook** (Anarchy `POST`s each event
to your public `https` URL). The two modes are exclusive: a bot with a webhook that polls gets
`409 webhook_mode`.

!!! tip "No server? Run it on your own device"
    A laptop or phone has no public address, but a tunnel can give it one: see
    [Run on your own device (ngrok)](ngrok.md) (`anarchy-bot serve --tunnel ngrok`).

!!! warning "Changing the delivery mode is not an API operation"
    There is **no documented API** to set or remove a bot's webhook URL. Switch modes in the app or
    the developer portal (*Settings › Developers*, or ACM for community bots). The SDK cannot do it for
    you, and `AnarchyClient.webhooks` only *inspects* (`failures()`, `test()`, `health()`).

## What Anarchy does

| Fact | Value |
|---|---|
| Request | `POST` with the event JSON and the headers `X-Anarchy-Bot-Timestamp` (seconds), `X-Anarchy-Bot-Signature: v1=<hex>`, `X-Anarchy-Bot-Event-Id`, `X-Anarchy-Bot-Attempt` |
| Signature | `HMAC-SHA256(secret, "<timestamp>.<raw body>")`, hex, over the **raw** bytes |
| Your answer | any `2xx` within **5 s**; the answer body is not read |
| Freshness | reject anything older than **5 minutes** |
| Retries | up to **3** attempts in total on a network error or `5xx`, with short waits |
| Not retried | `4xx` answers and **timeouts** (your server may have processed it) |
| Duplicates | possible: de-duplicate on the `eventId` of the **verified body** |
| `…-Event-Id`, `…-Attempt` | outside the signature: **for logs only** |
| Drops | with 4 deliveries already in flight the extras are dropped; `room.*` beyond 20 in a row and 1/s are dropped (never `room.end`); dropped events are not retried |
| Pause | 10 failures in a row pause the webhook for 60 s, then one probe delivery; events during the pause are neither retried nor kept |
| Test | `POST /events/test` sends a `ping` (even while paused) and reports how it went; `GET /webhook/failures` lists failures of the last 24 h |

## What the SDK adds

Pipeline (all of it in `AnarchyBots.webhook`, framework independent):

```
HTTP request ──► WebhookVerifier ──► dedup (eventId of the verified body) ──► durable EventQueue ──► 200
                  (HMAC, freshness,        DedupStore.seen()                   put() must raise
                   size, bot identity)                                         on failure → 503
                                                                                      │
                                                  WebhookWorker ◄─────────────────────┘
                                                  (out of band) ──► EventDispatcher ──► your handlers
```

* **Verify first, parse later.** The body is JSON-parsed only after the signature verified, with size and
  depth limits. Unauthenticated bytes never reach a parser.
* **Respond after durable acceptance, not after handling.** Slow handlers run in a `WebhookWorker`.
* **Never acknowledge what was not stored.** If `EventQueue.put` raises, the answer is `503` (upstream
  retries on 5xx) and the de-duplication mark is removed so the retry is accepted, not swallowed.
* **Per-bot isolation.** Each receiver owns its verifier (secrets), in-flight table, and namespaces its
  dedup marks and queue items by the verified bot id.

### Verification rules (stricter than the reference code, never looser)

`WebhookVerifier.verify(raw_body, headers, expected_bot_id=...)` reproduces the upstream algorithm exactly and
additionally enforces:

| Check | Rule | `reason` |
|---|---|---|
| Body size | checked **before** any hashing (`max_body_bytes`, default 256 KiB) | `body_too_large` |
| Headers present | timestamp and signature, case-insensitive names | `missing_header` |
| No duplicates | a security header sent twice is rejected, never "first wins" | `duplicate_header` |
| Timestamp | 1–12 ASCII digits only (no sign, spaces, floats, Unicode digits) | `bad_timestamp` |
| Freshness | `now − ts ≤ tolerance` (≤ 300 s) | `stale_timestamp` |
| Future skew | `ts − now ≤ tolerance` (the reference uses `abs()`) | `future_timestamp` |
| Signature shape | exactly `v1=` + 64 **lower-case** hex characters; one value; length checked **before** the constant-time compare | `bad_signature_format` |
| Signature value | `hmac.compare_digest`, evaluated against **every** active secret (no early exit) | `bad_signature` |
| Body JSON | only after the signature verified; ≤ 32 levels deep; no `NaN`/`Infinity`; must be an object with a valid `type`, `eventId` and `botId` | `bad_body` |
| Bot identity | the verified body's `botId` must equal the bot this endpoint serves | `bot_mismatch` |

Messages never contain header values, signatures, secrets or body content. Upper-case hex is rejected
because the reference implementation compares case-sensitively against lower-case hex (the upstream text
does not discuss case; this is the strict reading, recorded in `docs/known-limitations.md`).

### HTTP status mapping

| Situation | Status | Body |
|---|---|---|
| Accepted, or an already accepted duplicate | `200` | `{"ok":true}` |
| Any authenticity failure (all `reason`s above except the next two) | `401` | `{"error":"unauthorized"}` — identical bytes for every reason |
| Body too large (declared **or** actually read) | `413` | `{"error":"payload_too_large"}` |
| Authentic but malformed body (`bad_body`) | `400` | `{"error":"invalid_request"}` |
| `require_https_proxy_header` and `X-Forwarded-Proto` is not exactly `https` | `400` | `{"error":"invalid_request"}` |
| `require_json_content_type` and the content type is not JSON | `415` | `{"error":"unsupported_media_type"}` |
| Unknown route | `404` | `{"error":"not_found"}` (after the same signature work as a bad signature) |
| Could not durably accept (queue/dedup/resolver down, receiver closed) | `503` | `{"error":"unavailable"}` |

The detailed `reason` is available in `WebhookResult.reason` for your logs and metrics; it is never sent to
the caller.

## Quick start: one bot

```python
import os

from AnarchyBots.config import EventConfig
from AnarchyBots.events import EventDispatcher
from AnarchyBots.storage import SqliteStorage
from AnarchyBots.webhook import WebhookRouter, WebhookWorker
from AnarchyBots.webhook.starlette_app import (
    create_webhook_app,
)  # pip install "AnarchyBots[webhook]"

BOT_ID = "6f1c2b9e-3d4a-4e5f-8a7b-1c2d3e4f5a6b"  # from GET /me, never from a header
SECRET = os.environ["ANARCHY_WEBHOOK_SECRET"]  # shown once when the bot was created
ROUTE = os.environ["WEBHOOK_ROUTE"]  # a long random path segment

storage = SqliteStorage("anarchy.sqlite")  # durable queue + dedup (not MemoryStorage in production)
router = WebhookRouter(dedup=storage.dedup, queue=storage.queue)
router.register(ROUTE, bot_id=BOT_ID, secrets=[SECRET])
app = create_webhook_app(router)  # POST /webhooks/{route}  → uvicorn module:app

dispatcher = EventDispatcher(EventConfig(), bot_id=BOT_ID)


@dispatcher.on("message")
async def on_message(event): ...  # slow work is fine here: not in the HTTP path


worker = WebhookWorker(
    storage.queue, BOT_ID, dispatcher
)  # run alongside the app (lifespan / separate process)
```

Register `https://your.host/webhooks/<ROUTE>` as the webhook in the portal. The route is only a lookup key:
**identity comes from the signed body**, never from the URL or a header.

!!! note "Route tokens"
    Use 8–128 URL-safe characters; prefer 32+ random ones (`secrets.token_urlsafe(32)`). A guessable
    route does not weaken verification (the signature still gates everything) but makes probing easier.
    Unknown routes answer `404` and known routes with a bad signature `401`, so the *status code* reveals which
    routes exist (response *timing* is equalised with a decoy verifier). Put a rate-limiting reverse proxy in
    front of a public receiver.

!!! warning "`require_https_proxy_header` is not authentication"
    It checks `X-Forwarded-Proto: https`, a header any client can send when the receiver is reachable directly.
    It guards against *misconfiguration* behind a TLS-terminating proxy that overwrites the header; it does not
    prove transport security. Signature verification is what authenticates a delivery.

### FastAPI and Flask

```python
# FastAPI  (pip install "AnarchyBots[fastapi]")
from fastapi import FastAPI
from AnarchyBots.webhook.fastapi_router import create_api_router

app = FastAPI()
app.include_router(create_api_router(router), prefix="/webhooks")  # POST /webhooks/{route}

# Flask  (pip install "AnarchyBots[flask]")  - blocking: registered routes only
from flask import Flask
from AnarchyBots.webhook.flask_blueprint import create_blueprint

app = Flask(__name__)
app.register_blueprint(create_blueprint(router), url_prefix="/webhooks")
```

Never declare a Pydantic/JSON body model on a webhook endpoint: the signature covers the **raw bytes**, and
re-serialised JSON will not verify. The integrations read the raw stream with a size guard that works while
streaming (a lying or missing `Content-Length` cannot make the server buffer more than the limit).

Module names end in `_app`/`_router`/`_blueprint` on purpose, so nothing inside the package shadows the
framework it imports.

## Handling events out of band

`WebhookWorker` leases batches from the durable queue and submits each event to an `EventDispatcher` (any
`EventSink` works):

* an item is **acked only after the dispatcher resolved it** (handled, or deliberately dropped by its failure
  policy); with `failure_policy="hold"` a failed event stays un-acked and returns after
  `visibility_timeout`;
* an item that cannot be parsed ("poison") is acked, counted and passed to `on_poison` (e.g. a dead-letter
  store) instead of looping forever;
* an item still being handled when its lease expires is **not** submitted twice;
* fetching stops at `max_in_flight`; an empty queue backs off (`idle_min`…`idle_max`); errors back off
  exponentially; the loop never spins;
* `stop(timeout)` stops fetching, lets in-flight events finish, flushes acks. Anything unfinished is
  redelivered later.

Choose `visibility_timeout` larger than your slowest handler.

## Guarantees and honest limits

Delivery is **at-least-once**. The SDK does not and cannot offer exactly-once.

* A **concurrent duplicate** (same `eventId` while the first is still being stored) is coalesced in-process: it
  waits for the first's outcome and answers `200` if it was stored, `503` if not. Across processes the
  shared `DedupStore` provides the atomic claim.
* A **client disconnect** cannot half-commit: mark-and-enqueue runs in a shielded task.
* A **process crash between the dedup mark and the enqueue** can lose that single event: Anarchy does not
  retry a timeout or a reset it never saw answered. Use a local, fast `EventQueue` (SQLite/Redis on the same
  host) to keep that window tiny.
* If un-marking after a failed enqueue itself fails, the id is remembered in memory (bounded, 1 024 ids) so the
  retry is still accepted; a process restart forgets it.
* **Replays** of a captured, validly signed delivery are answered `200` as duplicates while the dedup mark lives
  (`dedup_ttl ≥ 2 × tolerance` is enforced; default 1 h) and rejected as stale afterwards.
* Verified events can contain chat text. The queue holds them until acked or until retention expires (24 h by
  default). This is the one place the SDK persists content: purge on `message.deleted` via
  `EventDispatcher.add_purger(...)`, and keep nothing longer than you need.

## Multi-bot routing

One endpoint, many bots. Each bot has its own route, its own secret(s), its own receiver:

```python
router = WebhookRouter(dedup=storage.dedup, queue=storage.queue)
for bot in bots:  # known at start-up
    router.register(bot.route, bot_id=bot.bot_id, secrets=[bot.webhook_secret])

router.remove(old_route)  # safe while serving
await router.aremove(other_route)  # ...and wait for its in-flight commits
```

Security properties (tested with 100 synthetic bots):

* a delivery signed with bot A's secret posted to bot B's route fails the signature check;
* bot A's secret cannot be used to inject events *claiming* to be bot B (`bot_mismatch`);
* identical `eventId`s of different bots never collide (namespaced by verified bot id);
* a leaked route lets an attacker reach the endpoint, nothing more.

### SaaS: resolving secrets from your database

```python
from AnarchyBots.webhook import BotWebhookConfig, WebhookRouter


async def resolve(route: str) -> BotWebhookConfig | None:
    row = await db.fetch_bot_by_route(route)  # your tenant table
    return BotWebhookConfig(row.bot_id, (row.secret_current, row.secret_previous)) if row else None


router = WebhookRouter(dedup=dedup, queue=queue, resolver=resolve, cache_ttl=60)
```

* results are cached for `cache_ttl` seconds, so a secret rotation in the database takes effect within that
  window (receiver state — dedup marks, in-flight table — survives the refresh);
* concurrent lookups of one route are coalesced into a single database call;
* unknown routes are negatively cached for 5 s (bounded), so garbage routes cannot hammer the database;
* a resolver exception answers `503` (Anarchy retries on 5xx) and caches nothing;
* the cache is bounded by `max_routes`;
* Flask is blocking and serves **registered routes only**.

Unknown routes answer `404` **after** the same size/header/timestamp/HMAC work a bad signature on a real route
costs (a decoy verifier with a random secret), so response time does not reveal which routes exist.

### One container per bot

Nothing special is needed: one process, one `WebhookRouter` with a single route (or a bare
`WebhookReceiver`), one queue file/Redis namespace. Isolation then comes from the container boundary as well.

## Secret rotation

The upstream portal issues a new secret and the old one stops signing (consult the portal for the exact
behaviour; the docs only say the secret is shown once). To avoid a gap while the switch propagates:

```python
verifier = router.get(route).verifier  # or your own WebhookVerifier
verifier.rotate(NEW_SECRET)  # new primary, previous secret still accepted
...  # watch VerifiedDelivery.secret_index / metrics
verifier.rotate(NEW_SECRET, keep_previous=0)  # drop the old one once nothing is signed with it
```

* every delivery is checked against **all** active secrets (at most 16: `MAX_SECRETS`), with no early exit;
* `VerifiedDelivery.secret_index` tells you which secret signed it (`0` = newest);
* `replace_secrets([...])` swaps the whole list atomically and refuses an empty one.

## Durable queue adapters

Any object implementing `AnarchyBots.storage.EventQueue` works. The one hard rule: **`put` must raise when the
event was not stored** — never swallow a failure, never "best effort".

| Adapter | Use for |
|---|---|
| `MemoryStorage` | tests and development only: lost on restart |
| `SqliteStorage(path)` | single host, durable, zero dependencies |
| `RedisStorage(url)` (`[redis]` extra) | several workers / hosts sharing one queue |
| your own | SQS, Postgres, Kafka…: implement `put/get/ack/nack/size` (+ `_sync` twins for Flask) |

Queue items are the **exact verified bytes** of the request body.

## Testing

```python
from AnarchyBots.testing import FakeClock
from AnarchyBots.testing.signing import sign_webhook

body = b'{"type":"ping","eventId":"e-1","botId":"...","eventTime":"2026-11-11T12:00:00.000Z"}'
headers = sign_webhook(body, SECRET, timestamp=1796040000)
result = await receiver.handle(
    body, headers
)  # receiver built with clock=FakeClock(wall_start=1796040000)
assert result.action == "accepted"
```

Test with a real framework by calling the ASGI app through `httpx.ASGITransport`; the repository's own tests do
exactly that (`tests/integration/webhook`). `reference_verify` in `AnarchyBots.testing.signing` is a literal
port of the upstream reference `verify`, usable as an independent oracle.

## Troubleshooting ("my bot receives nothing")

1. `GET /me` → is the chat in `threadList`? Is `eventsMode` `"webhook"`? Look at `webhook.paused`,
   `failureStreak`, `lastFailureReason`.
2. `POST /events/test` (`client.webhooks.test()`): does a `ping` reach you? `reason` says `http_error`,
   `timeout`, `network`, `busy` or `url_rejected` (the URL must be https, public, no credentials, no redirects).
3. Do you answer `2xx` in under 5 s? Anything slow belongs in the worker.
4. `GET /webhook/failures` (`client.webhooks.failures()`) lists the failed deliveries of the last 24 h.
5. Your receiver logs `webhook.rejected reason=…` at DEBUG (and WARNING for `bad_body` / `bot_mismatch`):
   `bad_signature` = wrong secret, or a proxy changed the body bytes (re-encoding, re-compression, a body
   parser in front of you); `stale_timestamp`/`future_timestamp` = your server clock is off by more than 5
   minutes; `bad_body` = the signature was fine but the body is not an event object (check what your proxy
   forwards); `bot_mismatch` = the route is registered under the wrong `bot_id`.
6. Community bot: only commands, mentions and replies arrive unless the Agent granted read-all.
