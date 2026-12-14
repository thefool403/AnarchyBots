# REST API

`AsyncAnarchyClient` and `AnarchyClient` expose the same operations through the namespaces `bot.profile`,
`bot.messages`, `bot.threads`, `bot.media`, `bot.events`, `bot.webhooks` and `bot.live`, plus a few client-level
shortcuts. Everything below is the **SDK's** surface; the upstream reference is
<https://api.anarchyapps.org/developers/bots> and wins wherever they differ.

```python
from AnarchyBots import AsyncAnarchyClient, Button, Embed

async with AsyncAnarchyClient(token=TOKEN) as bot:
    identity = await bot.me()  # GET /me (call once at start-up)
    sent = await bot.messages.send("48213", "¿Seguimos?", buttons=[Button(id="si", label="Sí")])
```

* Identifiers (`thread_id`, `message_id`, `reply_to`) are **strings of digits**. An `int` is accepted and converted;
  they are never parsed as numbers, and anything that is not 1-32 digits is rejected locally before a request exists.
* Nothing is read from the environment. Pass `token=` or `credentials=`; see [configuration](configuration.md).
* `ValidationError` means "nothing was sent": every documented limit is checked locally first.

## Operations

| Upstream route | SDK method | Rate rule(s) |
|---|---|---|
| `GET /me` | `bot.me()`, `bot.capabilities()` | `bot-read` |
| `PATCH /me` | `bot.profile.update(...)`, `set_name`, `set_status`, `clear_status`, `set_command_prefix`, `set_bio`, `set_colors`, `set_cover_animation`, `remove_cover`, `profile.get()` (with `{}`) | `bot-profile` |
| `PUT /me/icon` | `bot.profile.set_icon(source)` | `bot-icon` |
| `PUT /me/cover` | `bot.profile.set_cover(source)` | `bot-icon` |
| `POST /me/gallery` | `bot.profile.add_gallery_image(source)`, `reorder_gallery`, `set_gallery_caption`, `remove_gallery_image` | `bot-icon` (+ `bot-profile` for the helpers) |
| `POST /media` | `bot.media.upload(source)` | `bot-media` |
| `GET /threads/:threadId` | `bot.threads.get(thread_id)` | `bot-read` |
| `GET /me` `threadList` | `bot.threads.list()` | `bot-read` |
| `POST /threads/:threadId/messages` | `bot.messages.send`, `reply`, `send_photo`, `send_embed` (and `bot.send_message`) | `bot-send`, `bot-thread` |
| `GET /threads/:threadId/messages/:messageId` | `bot.messages.get` | `bot-read` |
| `PATCH /threads/:threadId/messages/:messageId` | `bot.messages.edit`, `remove_buttons`, `edit_text_or_remove_buttons` | `bot-edit`, `bot-thread` |
| `DELETE /threads/:threadId/messages/:messageId` | `bot.messages.delete` | `bot-edit`, `bot-thread` |
| `GET /events` | `bot.events.poll`, `bot.events.stream` | `bot-events` |
| `POST /events/test` | `bot.events.test()`, `bot.webhooks.test()` | `bot-test` |
| `GET /webhook/failures` | `bot.webhooks.failures(limit)` | `bot-events` |
| `GET /live-rooms` | `bot.live.list_rooms()` | `bot-live` |
| `POST /live-rooms/:threadId/join` | `bot.live.join(thread_id)` | `bot-live` |
| `POST /live-rooms/:threadId/leave` | `bot.live.leave(thread_id)` | `bot-live` |

SDK-only conveniences (not native Anarchy features): `capabilities()`, `threads.list()` (a view of `GET /me`),
`webhooks.health()`, `edit_text_or_remove_buttons`, the gallery helpers, `media` caching, `events.stream()`.

## Sending messages

```python
await bot.messages.send(thread_id, "text")  # text
await bot.messages.send(thread_id, "pick", buttons=[("a", "A"), ("b", "B")])  # up to 5 buttons
await bot.messages.reply(thread_id, message_id, "pong")  # quote a message
await bot.messages.send_embed(thread_id, Embed(title="Now playing").add_field("Queue", "3 tracks"))
upload = await bot.media.upload(Path("podium.png"))
await bot.messages.send_photo(thread_id, upload)  # a photo goes alone
```

**Idempotency.** Every send carries an `Idempotency-Key`. The SDK generates **one key per logical send** and reuses it
(with the byte-identical body) for every retry; the server answers a repeat inside 10 minutes with the first message and
`Idempotent-Replayed: true`, surfaced as `sent.replayed`. If the outcome is unknown the SDK raises
`DeliveryUncertainError` instead of guessing; its `idempotency_key` lets you settle it safely:

```python
try:
    sent = await bot.messages.send(thread_id, "Ya empezó", idempotency_key="game-77-start")
except DeliveryUncertainError as exc:
    sent = await bot.messages.send(
        thread_id, "Ya empezó", idempotency_key=exc.idempotency_key
    )  # same send, no duplicate
```

Passing your own key (1-64 of `A-Z a-z 0-9 _ -`) also protects against a *program* restart. The server's guarantee lasts
10 minutes; the SDK refuses to retry a keyed send beyond that unless `RetryConfig.allow_retry_beyond_dedup=True`.

**Editing.** Only the bot's own messages. Text within 15 minutes, buttons any time, and buttons can only be *removed*:

```python
result = await bot.messages.edit_text_or_remove_buttons(thread_id, message_id, "Gana el equipo A")
if result.edit_window_closed:  # buttons were removed anyway
    await bot.messages.send(thread_id, "Gana el equipo A", reply_to=message_id)
```

## Reading and chats

`messages.get` returns a `ChatMessage` (`own`, `author.role`, ...). A bot cannot read history or member lists; anything
it could not have received as an event is `MessageNotFoundError`. `author.role` is `100` Agent, `101` leader, `102`
curator, `None` for non-members; a **button press carries no role**, so privileged interactions must fail closed.

`threads.list()` uses the identity cached by `me()` (documented cap: 200 chats). `GET /me` has a per-bot limit - do not
call `me(refresh)` in a loop; react to `thread.added` / `thread.removed` events instead.

## Events and webhooks (REST side)

`events.poll(after=..., wait=..., limit=..., types=...)` is one `GET /events` call; `events.stream()` is the full
polling loop (cursor persistence, jittered pause after fast empty pages, back-off, `invalid_cursor` recovery, `missed`
callback, stop on `invalid_token` / `webhook_mode`). Delivery is at-least-once: de-duplicate on `event_id`.
See [events](events.md) and [webhooks](webhooks.md). There is **no** REST call to set or remove a webhook; that is done
in the app or portal.

## Community live rooms

`bot.live.list_rooms()`, `join()` and `leave()` need a community bot. A bot known to be a developer bot gets a
`CapabilityError` *before* a request is spent; an unknown kind lets the server answer `NotCommunityBotError`. The grant
returned by `join()` is a credential valid for 60 s: connect at once, never log it, never reuse an expired one.
Audio is covered in [live rooms](live-audio.md).

## Errors

Every failure is an `AnarchyError`; server answers are `APIError` subclasses chosen by the stable `anarchy:error`
cause (never the numeric status, which repeats across causes), unknown causes become `UnknownAPIError`. See
[errors](errors.md). A malformed answer is a `ProtocolError` that names the offending *fields* only, never values.
