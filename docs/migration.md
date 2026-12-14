# Migration guides

Moving to `anarchy-bot-sdk` from the official single-file clients, or from a hand-written `urllib` / `httpx` script.
Everything below is about the **SDK** (an unofficial package); the official files stay the reference for the API itself:
<https://api.anarchyapps.org/developers/bots#ejemplos>.

## From the official Python example (`echo_bot.py`)

The official example is deliberately tiny: standard library only, one retry, errors as `RuntimeError`. This is the same bot
(`!ping` answered with a button) written with each approach. The official file, trimmed:

```python
# doctest: skip
API = os.environ.get("ANARCHY_API", "https://api.anarchyapps.org").rstrip("/") + "/bot-api/v1"
TOKEN = os.environ["BOT_TOKEN"]


def call(method, path, body=None, headers=None):
    data = None if body is None else json.dumps(body).encode()
    h = {"Authorization": "Bot " + TOKEN, "Content-Type": "application/json", **(headers or {})}
    for attempt in range(2):
        req = urllib.request.Request(API + path, data=data, method=method, headers=h)
        try:
            with urllib.request.urlopen(req, timeout=40) as r:
                return json.load(r)
        except urllib.error.HTTPError as e:
            err = (
                json.load(e)
                if e.headers.get("Content-Type", "").startswith("application/json")
                else {}
            )
            if e.code in (429, 503) and attempt == 0:
                time.sleep(int(e.headers.get("Retry-After") or 1))
                continue
            raise RuntimeError(f"{e.code} {err.get('anarchy:error')}: {err.get('anarchy:message')}")


def main():
    cursor = None
    while True:
        started = time.time()
        q = "?wait=25" + (f"&after={cursor}" if cursor else "")
        try:
            page = call("GET", "/events" + q)
        except (RuntimeError, OSError) as e:
            print("error:", e)
            time.sleep(5)
            continue
        cursor = page["cursor"]
        for ev in page["eventList"]:
            if ev["type"] == "message" and (ev.get("command") or {}).get("name") == "ping":
                send(
                    ev["threadId"],
                    "pong",
                    replyMessageId=ev["message"]["messageId"],
                    buttons=[{"id": "again", "label": "Otra vez"}],
                )
            elif ev["type"] == "interaction" and ev["buttonId"] == "again":
                send(ev["threadId"], "pong, " + (ev["user"]["nickname"] or "tú"))
        if not page["eventList"] and time.time() - started < 1:
            time.sleep(1 + random.random())
```

With the SDK:

<!-- doctest-setup
server.say(thread, user, "!ping")
-->
```python
# doctest: run
import asyncio
import contextlib

from AnarchyBot import AsyncAnarchyClient, Button


async def main() -> None:
    async with AsyncAnarchyClient(
        token=TOKEN
    ) as bot:  # TOKEN = os.environ["BOT_TOKEN"] in your script
        async with contextlib.aclosing(bot.events.stream(after="0", wait=0)) as events:
            async for event in events:
                if event.type == "message" and event.command and event.command.name == "ping":
                    await bot.messages.send(
                        event.thread_id,
                        "pong",
                        reply_to=event.message.message_id,
                        buttons=[Button(id="again", label="Again")],
                    )
                    break  # demo only: a real bot keeps looping
                if event.type == "interaction" and event.button_id == "again":
                    await bot.messages.send(
                        event.thread_id, f"pong, {event.user.nickname or 'you'}"
                    )


asyncio.run(main())
```

What the SDK took off your hands (and what changed):

| In `echo_bot.py` you wrote | In the SDK |
|---|---|
| `call()` with one retry on 429/503 | a retry engine by request safety class, jittered backoff, `Retry-After` capped, circuit breaker optional ([Retry](retry-and-idempotency.md)) |
| `os.urandom(16).hex()` as the key, reused on the one in-call retry (the right idea) | the same, for up to `max_attempts`; the key's 10-minute lifetime is tracked; you may supply your own; `DeliveryUncertainError` carries the key so *you* can ask again after an ambiguous failure |
| `RuntimeError("404 not_found: ...")` | one exception class per documented cause (`MessageNotFoundError`), with `cause`, `field`, `retry_after`, `rule`, `endpoint` ([Errors](errors.md)) |
| the cursor in a variable (`cursor = page['cursor']`) | persisted in storage after handling, `invalid_cursor` recovery, `missed` reporting, single-poller guard |
| `time.sleep(1 + random.random())` when empty | built in, and the poller never loops tightly |
| dictionaries with camelCase keys | typed models with snake_case attributes (`event.message.message_id`), unknown fields kept in `.extras` |
| `verify()` for webhooks | `WebhookVerifier`, a receiver with dedup and a durable queue, Starlette/FastAPI/Flask integrations ([Webhooks](webhooks.md)) |
| no client-side rate limiting | the upstream rules as local token buckets ([Rate limiting](rate-limiting.md)) |

## From the official TypeScript client (`anarchy-bot.ts`)

| `createBot(token)` method | This SDK (both clients) |
|---|---|
| `me()` | `me()` |
| `thread(id)` | `threads.get(id)` (and `threads.list()` from `GET /me`) |
| `send(thread, text, {buttons, replyTo, idempotencyKey})` | `messages.send(thread, text, buttons=, reply_to=, idempotency_key=)` / `send_message(...)` |
| `uploadImage(bytes)` | `media.upload(source)` - bytes, `Path`, path string or binary file; checked locally first |
| `sendPhoto(thread, bytesOrUrl)` | `messages.send_photo(thread, source_or_upload)` (a URL is accepted only if it came from an upload) |
| `sendEmbed(thread, embed, {content, buttons, replyTo})` | `messages.send_embed(...)` or `send_message(..., embed=Embed(...))` |
| `message(thread, id)` | `messages.get(thread, id)` |
| `edit(thread, id, {content, removeButtons})` | `messages.edit(thread, id, content=, remove_buttons=)`; `messages.remove_buttons(...)`; `messages.edit_text_or_remove_buttons(...)` for the 15-minute fallback |
| `remove(thread, id)` → `false` if already gone | `messages.delete(thread, id, missing_ok=True)` → `False` if already gone (by default it raises `MessageNotFoundError`) |
| `testEvent()` | `webhooks.test()` / `events.test()` |
| `webhookFailures(limit)` | `webhooks.failures(limit)` |
| `updateProfile(patch)` / `updateProfileFull(patch)` | `profile.update(...)` (always returns bot + profile) and the single-purpose helpers `set_name`, `set_status`, `set_bio`, `set_colors`, ... |
| `getProfile()` (an empty `PATCH /me`) | `profile.get()` (same cost: it spends `bot-profile`) |
| `setIcon` / `setCover` / `removeCover` / `addGalleryImage` | `profile.set_icon` / `set_cover` / `remove_cover` / `add_gallery_image` |
| *(no helper for reorder/caption)* | `profile.reorder_gallery`, `set_gallery_caption`, `remove_gallery_image` |
| `liveRooms()` / `join(thread)` / `leave(thread)` | `live.list_rooms()` / `live.join(thread)` / `live.leave(thread)` |
| `events({after, wait, types})` (async generator) | `events.stream(after=, wait=, types=)` (async iterator; blocking iterator on the sync client) and `events.poll(...)` for one page |
| `verifyWebhook(raw, headers, secret)` → event or `null` | `WebhookVerifier([secret]).verify(raw, headers, expected_bot_id=...)` → `VerifiedDelivery`, or raises `WebhookVerificationError(reason=...)` |
| `AnarchyApiError` (`.status`, `.code`, `.error`, `.field`, `.retryAfter`) | `APIError` (`.http_status`, `.anarchy_status`, `.cause`, `.field`, `.retry_after`) - one subclass per cause |
| `maxRetries` (default 1; 429, 503 and network errors, **any** request) | `RetryConfig` - but state-changing requests without an idempotency guarantee are *not* blindly retried |
| `baseUrl`, `fetch`, `sleep` options | `HTTPConfig.base_url` (needs administrator approval), `httpx_transport=`, `clock=` |

Behavioural differences worth knowing:

* The TypeScript client retries once (`maxRetries`, default 1) on 429, 503 and network errors for **every** request. The SDK retries up to
  `max_attempts` (default 3) according to each request's safety class: reads and keyed sends freely, state changes without a server-side
  guarantee only when the server certainly did nothing, and it raises `DeliveryUncertainError` instead of guessing.
* A photo URL may only be one an upload returned; the TS client accepts any string and lets the server reject it. Use
  `media.trust_url()` for a URL you stored from an earlier run.
* IDs are always **strings** (`"48213"`); an `int` is accepted on input and converted, never the other way around.
* Everything is checked locally first (`ValidationError`) so a request that could never work is not sent or charged.

## From a hand-written `httpx` / `requests` script

1. Replace your session/headers boilerplate with one `AsyncAnarchyClient(token=...)` (or `AnarchyClient`), created **once** and
   closed with `async with`. Remove your `Authorization` header code.
2. Replace `r.json()["message"]["messageId"]`-style access with attributes: `sent.message_id`.
3. Delete your own retry loop. If you retried posts by hand, switch to `send_message(...)` and stop minting keys yourself
   (or pass `idempotency_key=` when you have a durable one).
4. Replace `if r.status_code == 404` and message-string checks with `except MessageNotFoundError` / `exc.cause`.
5. Move `time.sleep` pacing into the rate limiter (it already follows the upstream rules) and delete cursor files:
   configure `StorageConfig(backend="sqlite", ...)`.
6. Keep your business logic untouched: handlers receive `event` objects and call `bot.messages.*`.

## From another SDK or older versions of this one

`anarchy-bot-sdk` follows [Semantic Versioning](versioning.md): breaking changes only in a major version, announced in the
changelog (`CHANGELOG.md` in the repository) first, with a `DeprecationWarning`
for at least one minor release before removal. The upstream API has its own promise: `/bot-api/v1` only grows, and a
breaking `/bot-api/v2` would be announced with v1 kept for at least 90 days.
