# Retry and idempotency

The hard problem with retries is not *when to try again*, it is **not doing something twice**. Upstream is explicit:
after a `503` "the message may already be stored, and without a key the retry posts it twice". The SDK therefore
classifies every operation by how safe it is to repeat and retries accordingly.

## Safety classes

| Class | Operations | Retried on |
|---|---|---|
| `read` | `GET /me`, `GET /threads/:id`, `GET …/messages/:id`, `GET /events`, `GET /webhook/failures`, `GET /live-rooms` | network error, timeout, `429`, `500`, `502`, `503`, `504` |
| `idempotent` | `PATCH /me` with `{}` (profile read), `PATCH …/messages/:id` (edit / remove buttons), `DELETE …/messages/:id`, `POST …/leave` | same as `read` |
| `keyed` | `POST /threads/:id/messages` (carries an `Idempotency-Key`) | network error, timeout, `429`, `503`, with the **same key and byte-identical body** |
| `unsafe` | `PATCH /me` with changes, `PUT /me/icon`, `PUT /me/cover`, `POST /me/gallery`, `POST /media`, `POST /events/test`, `POST …/join` | **only** `429` and the documented `image_busy` (the server certainly did nothing) |

Never retried, whatever the class: `401` (a wrong token cannot start working by waiting), `400`, `403`, `404`, `409`,
`413`. A bare `503` on an `unsafe` request is retried only if you set `RetryConfig.retry_unsafe_on_503=True`
(it may duplicate the effect).

## Backoff

Delays are exponential with jitter, all configurable in [`RetryConfig`](configuration.md):

| Field | Default | |
|---|---|---|
| `max_attempts` | `3` | total attempts including the first (`1` disables retries) |
| `base_delay`, `multiplier`, `max_delay` | `0.5`, `2.0`, `30.0` | `min(max_delay, base_delay × multiplier^(n-1))` |
| `jitter` | `"full"` | `"none"`, `"full"` (uniform `0..d`) or `"equal"` (`d/2..d`) |
| `max_elapsed` | `60.0` | total time for one logical request, waits included |
| `max_retry_after` | `60.0` | a `Retry-After` above this is **raised**, not slept through |

`Retry-After` takes precedence over the computed backoff (plus a little jitter, at most 10 % and never below it, so
synchronized workers spread out). Rate-limit waits and retries use the same limiter, so every attempt is charged
([Rate limiting](rate-limiting.md)). Nothing sleeps forever: the sleeps respect `max_elapsed`, and cancelling the task
interrupts a sleep immediately.

Observe retries without touching the SDK, with a hook object that has any of `on_request`, `on_response`, `on_error`,
`on_retry` (they receive redacted, frozen views; no token, no body):

<!-- doctest-setup
server.fail_next("GET", "/me", status=503)
-->
```python
# doctest: run
import asyncio

from AnarchyBots import AsyncAnarchyClient
from AnarchyBots.testing import FakeClock


class RetryLogger:
    def on_retry(self, info) -> None:
        print(
            f"{info.request.endpoint}: retry #{info.next_attempt} in {info.delay:.1f}s ({info.reason})"
        )


async def main() -> None:
    clock = FakeClock()  # virtual time for the demo; use the default clock in production
    async with AsyncAnarchyClient(token=TOKEN, hooks=[RetryLogger()], clock=clock) as bot:
        await bot.me()


asyncio.run(main())
```

## Idempotent sends

`messages.send` / `send_message` / `send_photo` / `send_embed` generate **one** `Idempotency-Key` per logical send
(32 hex characters) *before the first attempt* and reuse it, with a byte-identical body, on every retry. The key is
**never regenerated because a request timed out**: that is exactly the case it exists for.

Upstream guarantee: the same key in the same chat within **10 minutes** returns the first message with
`Idempotent-Replayed: true` and posts nothing new. The SDK exposes it as `sent.replayed`.

<!-- doctest-setup
server.fail_next("POST", "/threads/*/messages", drop_response=True)
-->
```python
# doctest: run
import asyncio

from AnarchyBots import AsyncAnarchyClient
from AnarchyBots.testing import FakeClock


async def main() -> None:
    async with AsyncAnarchyClient(token=TOKEN, clock=FakeClock()) as bot:
        # The first attempt reaches the server, the answer is lost in transit (a connection reset)...
        sent = await bot.send_message(THREAD_ID, "Round 3 starts now")
        # ...yet the SDK retried with the same key, got the first message back and posted nothing twice.
        print(sent.message_id, "replayed:", sent.replayed)


asyncio.run(main())
```

* Bring your own key when the send belongs to something durable (`idempotency_key="order-42-started"`): 1-64 characters of
  `A-Z a-z 0-9 _ -` (`ValidationError` otherwise). Use a **new key for every new logical message**.
* The server only remembers a key for 10 minutes. The SDK refuses to retry a keyed send once the key is older than that and
  raises `DeliveryUncertainError` instead (`RetryConfig.allow_retry_beyond_dedup=True` overrides it and may duplicate).
* Edits and deletes are naturally repeatable (`DELETE` on a message that is already gone is `message_not_found`;
  `messages.delete(..., missing_ok=True)` treats it as success).

## When the outcome is unknown: `DeliveryUncertainError`

If a state-changing request fails **ambiguously** (the connection died after the bytes were sent, a timeout, a `500`)
and the SDK may not retry it, it does not guess. It raises
[`DeliveryUncertainError`](errors.md), chained to the original error, with `method`, `endpoint` and, for sends, the
`idempotency_key`.

Recover a **send** by asking again with the same key: the server returns the original if it exists, otherwise it posts:

<!-- doctest-setup
server.fail_next("POST", "/threads/*/messages", status=500)
-->
```python
# doctest: run
import asyncio

from AnarchyBots import AsyncAnarchyClient
from AnarchyBots.exceptions import DeliveryUncertainError


async def main() -> None:
    async with AsyncAnarchyClient(token=TOKEN) as bot:
        text = "Round 3 starts now"
        try:
            sent = await bot.send_message(THREAD_ID, text)
        except DeliveryUncertainError as exc:
            # We do not know whether it was posted. The same key makes asking again safe (within 10 minutes).
            sent = await bot.send_message(THREAD_ID, text, idempotency_key=exc.idempotency_key)
        print(sent.message_id, "replayed:", sent.replayed)


asyncio.run(main())
```

For operations **without** a server-side guarantee (uploads, profile changes, joins) there is nothing to replay: check
the state (`profile.get()`, `live.list_rooms()`) before deciding to repeat. The SDK never repeats them blindly.

Cancelling a task that awaits a state-changing call (a shutdown, a timeout) leaves the outcome equally unknown, and
`asyncio.CancelledError` always propagates untouched: pass an `idempotency_key` you control if you need to find out later.

## Circuit breaker (optional)

Off by default. When enabled it stops hammering a failing service, but **never hides a persistent failure**: while open,
every call raises `CircuitOpenError` whose `__cause__` is the last real failure.

```python
# doctest: run
from AnarchyBots import ClientConfig
from AnarchyBots.config import CircuitBreakerConfig, RetryConfig

config = ClientConfig(
    retry=RetryConfig(
        circuit_breaker=CircuitBreakerConfig(failure_threshold=5, recovery_timeout=30.0)
    )
)
```

After `recovery_timeout` seconds, `half_open_max_calls` probe requests are let through; a success closes the breaker.

## Polling retries

`events.stream()` has its own loop on top of this: errors back off exponentially up to 30 s, `invalid_cursor` drops the
cursor and continues from the newest event, and **`401 invalid_token` and `409 webhook_mode` stop the worker** because
waiting cannot fix them. See [Events and polling](events.md).
