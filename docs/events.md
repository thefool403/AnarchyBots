# Events and polling

An Anarchy bot learns what happens in its chats through **events**. There are two delivery modes with the same events and the
same `eventId`; they are **exclusive** (a bot with a webhook that polls gets `409 webhook_mode`):

| | Polling (`GET /events`) | Webhook |
|---|---|---|
| Needs | nothing: works from a laptop, no public URL | a public `https` URL answering `2xx` within 5 s |
| SDK | this page: `events.poll()`, `events.stream()`, `bot.run_polling()` | [Webhooks](webhooks.md) |
| Switching | remove the webhook in the portal (or ACM) | set one in the portal; polling then answers 409 |

Everything on this page about **handling** events (typed events, filters, de-duplication, ordering) applies to both modes.

## The events

Every event carries `type`, `event_id`, `event_time`, `bot_id` and (except `ping`) `thread_id` and `ndc_id`. All thirteen documented
types have their own class in `AnarchyBots.events`; anything else becomes an `UnknownEvent` (upstream says new types and fields may
appear: ignore them, and so does the SDK).

| `type` | Class | Who receives it | Notable attributes |
|---|---|---|---|
| `message` | `MessageEvent` | developer: every text a person writes in its chats; community: what is directed at it (or all, with read-all) | `message` (`message_id`, `content`, `mentions`, `author.uid/nickname/role/level`), `trigger` (`command` / `mention` / `reply` / `None`), `command` (`name`, `args`, `text`: **already split with the bot's prefix by the server**) |
| `message.edited` | `MessageEditedEvent` | like `message` | same, plus `message.edited_time`. It looks like `message`: check `type` so an edited command does not run twice |
| `message.deleted` | `MessageDeletedEvent` | bots that read the whole chat | `message_id`. **Delete your copy** |
| `interaction` | `InteractionEvent` | someone pressed a button of the bot's message | `message_id`, `button_id`, `label`, `user` (**no role**) |
| `room.join` / `room.leave` / `room.speaker` | `RoomJoinEvent`, ... | community bots in a live room | `user`, `speaker` |
| `room.ready` | `RoomReadyEvent` | the bot may now publish audio | |
| `room.kicked` | `RoomKickedEvent` | the host removed the bot | `retry_after` (seconds) |
| `room.end` | `RoomEndEvent` | the room ended | |
| `thread.added` / `thread.removed` | `ThreadAddedEvent`, `ThreadRemovedEvent` | the bot was added to / removed from a chat | `thread.title` |
| `ping` | `PingEvent` | the webhook test (`events.test()`), no chat | |
| anything else | `UnknownEvent` | | `type`, `event_id`, the full `payload` |

What does **not** arrive as an event: messages of other bots, photos, voice notes and notices; a bot cannot read history.
A malformed *known* event is delivered as an `UnknownEvent` with a value-free `parse_error` rather than crashing the loop.

### Roles, and the fail-closed rule

`message.author.role` is the person's role in the community (`100` Agent, `101` leader, `102` curator, `None` if not a member).
`event.is_staff` is `True` only for those three numbers, and **`False` whenever the role is unknown**, for every event type
that has no author: in particular an `interaction` (a button press does not carry the role of whoever pressed it) is **never** staff.
Never derive a role from message text, mentions, arguments or button ids.

## One page: `events.poll()`

<!-- doctest-setup
server.say(thread, user, "!ping")
server.say(thread, user, "hello there")
-->
```python
# doctest: run
import asyncio

from AnarchyBots import AsyncAnarchyClient
from AnarchyBots.events import MessageEvent, UnknownEvent


async def main() -> None:
    async with AsyncAnarchyClient(token=TOKEN) as bot:
        page = await bot.events.poll(
            after="0", wait=0, types=["message"]
        )  # after="0": everything kept
        print("cursor", page.cursor, "| missed:", page.missed)
        for event in page.events:
            if isinstance(event, MessageEvent):
                print(
                    event.message.author.nickname,
                    "wrote",
                    event.message.content,
                    "| command:",
                    event.command,
                )
            elif isinstance(event, UnknownEvent):
                print("a type this SDK does not know:", event.type)  # ignore it, as upstream asks


asyncio.run(main())
```

`poll(after=, wait=, limit=, types=)` is `GET /events` once. Rules straight from upstream:

* **No `after`** starts at the newest event; **`after="0"`** returns everything kept; an `after` ahead of the queue is
  `400 invalid_cursor` (call again without it).
* `wait` is a long poll of 0-25 s; `limit` is up to 100 per page (50 by default); `types` filters by event type.
* `missed=True` means events were lost between your cursor and what came (they expired or exceeded the 1000-event cap).
* The queue keeps **24 h** and **1000 events**, and fills only while you poll: after 24 h without a call it stops
  keeping, and the next call wakes it (you will see `missed`). The very first call answers empty and starts the queue.

## A running loop: `events.stream()` and `run_polling()`

`bot.events.stream()` is the complete official polling behaviour as an iterator, so you do not write the loop yourself:

| Behaviour | What the SDK does |
|---|---|
| long polling | `wait=25` by default (`EventConfig.wait`) |
| cursor | persisted in the client's storage **only after the events of that page were handled**, so a restart "loses and repeats nothing" |
| `invalid_cursor` | drops the cursor and continues from the newest event (`on_invalid_cursor` is called, never silent) |
| `missed` | reported to `on_missed(MissedEvents)` and counted in `anarchy_events_missed_total` |
| empty answer in under 1 s | sleeps 1-2 s with jitter: **never a tight loop** |
| network / `429` / `5xx` | exponential back-off (1 s to 30 s), honouring `Retry-After` |
| `401 invalid_token`, `409 webhook_mode` | **terminal**: raised, never retried (waiting cannot fix them) |
| two pollers for one bot | refused (`PollerConflictError`) unless you provide a coordinated lease |

```python
# doctest: skip
async with contextlib.aclosing(bot.events.stream(types=["message", "interaction"])) as events:
    async for event in events:
        ...
```

Always close the generator when you leave the loop (`contextlib.aclosing`). Events of a page you did not finish are delivered again
by the next poll: that is at-least-once. The synchronous client has the same iterator, plus `should_stop` (checked between polls):

<!-- doctest-setup
server.say(thread, user, "!ping")
-->
```python
# doctest: run
from AnarchyBots import AnarchyClient

with AnarchyClient(token=TOKEN) as bot:
    seen: list[str] = []
    for event in bot.events.stream(
        after="0", wait=0, types=["message"], should_stop=lambda: bool(seen)
    ):
        seen.append(event.type)  # a blocking loop; stop it from a signal handler by flipping a flag
    print(seen)
```

For a long-running bot use the dispatcher instead of writing the loop: **`await bot.run_polling()`** runs the poller *and* feeds the
handlers you registered with `@bot.on(...)` / `@bot.command(...)`, then shuts down gracefully
([Quick start](quickstart.md#7-handlers-and-commands), [Docker](docker.md)).

## Handlers, filters and the dispatcher

`@bot.on(*types, filter=...)` registers a handler on the bot's own `EventDispatcher` (`bot.dispatcher`). Filters are small
composable predicates (`&`, `|`, `~`):

| Filter | Matches |
|---|---|
| `by_type("message", "interaction")` | those types |
| `by_thread("48213")` | one chat |
| `by_command("play", "p")` | a `message` whose parsed command has that name (`include_edited=True` to include edits) |
| `by_trigger("command", "mention")` | how the message reached a community bot |
| `by_button("pause")` | an `interaction` with that button id |
| `by_user(uid)` | events of one person |
| `staff_only()` | `message` events whose author is Agent/leader/curator |
| `predicate(fn)` | your own function of the event |

```python
# doctest: run
import asyncio

from AnarchyBots import AsyncAnarchyClient
from AnarchyBots.events import by_command, staff_only
from AnarchyBots.testing.factories import make_event


async def main() -> None:
    async with AsyncAnarchyClient(token=TOKEN) as bot:
        await bot.me()  # the verified bot id: a dispatcher only accepts events of its own bot
        announced: list[str] = []

        @bot.on("message", filter=by_command("announce") & staff_only())
        async def announce(event) -> None:
            announced.append(event.command.text)

        staff = make_event(
            "message",
            bot_id=bot.bot_id,
            command={"name": "announce", "args": [], "text": "maintenance at noon"},
        )
        guest = make_event(
            "message",
            bot_id=bot.bot_id,
            command={"name": "announce", "args": [], "text": "free pizza"},
        )
        guest["eventId"] = "00000000-0000-4000-8000-0000000000aa"
        guest["message"] = {
            **guest["message"],
            "author": {**guest["message"]["author"], "role": None},
        }  # not a member

        await bot.feed_event(staff)  # what the poller / webhook receiver does for each event
        await bot.feed_event(guest)
        await bot.dispatcher.wait_idle()
        print(announced)  # ['maintenance at noon']: the non-member was ignored


asyncio.run(main())
```

### Events from your own durable source (acknowledge after handling)

`bot.feed_event(event)` answers `"accepted"` as soon as the event is *queued*. A worker that consumes its own durable
source (a Redis stream, a database outbox) must acknowledge the source message only after the event was handled. Pass an
`EventCompletion` and wait for it:

```python
# doctest: nocheck
bot.configure_runtime(
    failure_policy="hold"
)  # before the first handler; failures then settle as "held"

completion = EventCompletion()
result = await bot.feed_event(wire_event, ack=completion)  # "accepted" | "duplicate" | "foreign"
if await completion.wait() == "done":
    await redis.xack(
        stream, group, message_id
    )  # handled (a duplicate or foreign event settles at once)
else:  # "held": a handler failed - retry later (the same event may be fed again) or dead-letter it
    ...
```

A handler that is cancelled by a shutdown never settles, so the source message stays unacknowledged and is re-delivered
(at-least-once). With the default `failure_policy="ack_and_report"` a failed event is reported to the error hooks and
settles as `"done"`. Per-chat order and the bounded queue apply as usual; the dedup window is in memory, so handlers still
have to be idempotent across restarts.

What the dispatcher does for you:

* **De-duplication** on `event_id`, bounded (`EventConfig.dedup_capacity`, `dedup_ttl`) and namespaced by bot, so the second delivery
  of the same event never reaches a handler (webhook retries, a replayed page).
* **Bounded memory**: a queue of `EventConfig.queue_size` events with an explicit overflow policy (`block` = back-pressure, the
  default; `raise`; `drop_oldest`), set with `bot.configure_runtime(overflow=...)` *before* registering handlers.
* **Concurrency and order**: up to `EventConfig.concurrency` handlers at once, and with `ordered_per_thread=True` (the default) the
  events of one chat are handled **in order** while different chats run in parallel. `room.*` (live-room) events of a chat travel on
  their **own** ordered lane, still in order among themselves, so a command handler that awaits a room join in that chat never sits in
  front of the `room.ready` it is waiting for. (Both lanes draw from the same `concurrency` slots: keep `concurrency >= 2`, the default is 8.)
* **Failures are isolated**: a handler that raises (or exceeds `handler_timeout`) is reported to the error hooks and metrics and
  never stops the bot. By default (`failure_policy="ack_and_report"`) the cursor still advances; `"hold"` keeps the failed event
  unacknowledged so it is redelivered.
* **Graceful stop**: `bot.stop_polling()` lets running handlers finish and saves the cursor; nothing is left as an orphan task.
* **Middleware** around every event ([Middleware](middleware.md)).

## Delivery is at-least-once: the honest contract

The SDK does **not** promise exactly-once processing and neither does Anarchy. What you get:

1. an event may arrive more than once (polling restarts, webhook retries after a timeout): the SDK de-duplicates on the
   **`event_id` of the parsed body** (never a header);
2. the polling cursor advances **only after** the events of the page were handled (`EventConfig.ack="after_handle"`, the default).
   `ack="on_enqueue"` acknowledges after a *durable* hand-off to a queue and is refused with the in-memory dispatcher;
3. therefore handlers must be **idempotent**: processing the same event twice must be harmless (use the `event_id` or a natural
   key as your own idempotency key).

If the process dies between handling an event and saving the cursor, that event is handled again after the restart: that is the
price of never losing one.

## Delete what you stored

Upstream: "what you already received is yours: when `message.deleted` arrives, delete your copy". The SDK stores **no** chat
content by default. If your application keeps any, register a purger; the dispatcher calls it for every `message.deleted`
**before** handlers run, and a failing purger is reported but never fatal:

```python
# doctest: run
import asyncio

from AnarchyBots import AsyncAnarchyClient
from AnarchyBots.testing.factories import make_event


class Archive:
    """Your own copy of chat text: delete it when upstream says the message is gone."""

    def __init__(self) -> None:
        self.by_message: dict[str, str] = {}

    async def purge(self, bot_id: str, thread_id: str, message_id: str) -> None:
        self.by_message.pop(message_id, None)


async def main() -> None:
    archive = Archive()
    async with AsyncAnarchyClient(token=TOKEN) as bot:
        await bot.me()
        bot.dispatcher.add_purger(archive)

        @bot.on("message")
        async def remember(event) -> None:
            archive.by_message[event.message.message_id] = event.message.content

        written = make_event("message", bot_id=bot.bot_id)
        await bot.feed_event(written)
        await bot.dispatcher.wait_idle()
        print("stored:", archive.by_message)

        gone = make_event(
            "message.deleted", bot_id=bot.bot_id, messageId=written["message"]["messageId"]
        )
        await bot.feed_event(gone)
        await bot.dispatcher.wait_idle()
        print("after message.deleted:", archive.by_message)


asyncio.run(main())
```

Upstream also blanks the event of a deleted message in your queue, but it does **not** undo an edit (you get `message.edited`
separately), a chat that moderation closes later, or a delete in the same instant as the send. Keep as little as you can and do
not build profiles of people.

## The polling worker's lifecycle

`await bot.run_polling()` is `start_polling()` + `wait_polling()` + a graceful stop when you cancel it. The pieces are public:

```python
# doctest: skip
poller = await bot.start_polling(
    wait=25, types=["message"]
)  # verifies the bot once (GET /me), then polls in the background
...
await (
    bot.wait_polling()
)  # re-raises the worker's terminal error, if any (cancelling this wait does not stop the worker)
await bot.stop_polling(
    timeout=30
)  # idempotent: running handlers finish (bounded), the cursor is saved, the dispatcher stays usable
```

Before the first poll the SDK checks the **verified** identity: a bot that reports `eventsMode == "webhook"` makes `start_polling()` raise
`WebhookModeError` *locally, without sending a poll* (switching the mode needs the Anarchy app/portal; there is no API for it). A worker
also stops with its error on `invalid_token` and on a `409 webhook_mode` answer; neither is ever retried. A second poller for the same bot
raises `PollerConflictError`, and with a storage shared between processes a *lease* (`client.storage.state`) keeps two processes from
polling one bot at the same time (the second waits as a hot standby under a [`MultiBotManager`](multi-bot.md)).

Observe the worker without touching its loop (hooks run in the worker; a hook that raises is logged and ignored):

```python
# doctest: skip
@bot.on_missed
def lost(
    missed,
):  # MissedEvents(previous_cursor, new_cursor, page_events): events were lost upstream, never silent
    alert(f"{missed.page_events} events arrived after a gap")


@bot.on_poll_error
def poll_failed(
    error,
):  # PollerError(exception, kind, delay, reason): a failed poll, cursor write or submit
    log.warning("poll failed: %s", error.reason)


@bot.on_error
def handler_failed(error):  # EventError(kind, event, exception, handler): never contains chat text
    log.warning("handler failed", extra={"event": error.event.event_id, "kind": error.kind})
```

## Webhook mode: `feed_webhook`

When the bot has a webhook, the same handlers receive events through your HTTP endpoint (full guide: [Webhooks](webhooks.md)):

```python
# doctest: skip
@app.post("/anarchy/hook")  # any framework
async def hook(request):
    result = await bot.feed_webhook(
        await request.body(), request.headers
    )  # the RAW body, before JSON parsing
    return Response(result.body, status_code=result.status, headers=dict(result.headers))
```

`feed_webhook(raw_body, headers, secrets=None)` verifies the HMAC-SHA256 signature over `<timestamp>.<raw body>`, de-duplicates on the
**verified** `eventId` and durably enqueues the event in `client.storage.queue`; a worker then runs your handlers out of band, so the
answer goes back in milliseconds (Anarchy waits 5 s and never retries a timeout). A `503` means the event could **not** be stored: it
is not acknowledged, and Anarchy retries. The secret comes from `secrets=[...]` or `ClientConfig.webhook.secrets`; rotate it with
`bot.runtime.webhook_receiver.verifier.replace_secrets([new, old])`. The bot identity is the **verified body**'s `botId`, never a header
or the URL. For a restart-proof queue configure SQLite or Redis storage; the default storage is in memory.

## The synchronous client

The dispatcher, the command framework and the webhook worker need an event loop, so they belong to `AsyncAnarchyClient`. The sync client
offers the iterator above and a blocking loop with the same acknowledgement rules:

```python
# doctest: skip
with AnarchyClient(token=TOKEN) as bot:
    bot.run_polling(
        handle, should_stop=stop.is_set, on_error=lambda event, exc: log.warning("failed: %s", exc)
    )
```

`run_polling(handler, *, wait, limit, types, after, persist_cursor, should_stop, on_error, raise_errors)` calls `handler(event)` for each
event, skips duplicates and other bots' events, and reports a handler that raised to `on_error` (the event is then acknowledged so one
poison event cannot stall the bot). `raise_errors=True` re-raises instead and leaves that page unacknowledged, so it is delivered again
after a restart. Like the async worker it refuses a webhook-mode bot with `WebhookModeError`. No threads and no `asyncio` are involved.

## Tuning

`ClientConfig.events` ([`EventConfig`](configuration.md)): `wait` (0-25), `limit` (1-100), `types`, idle pause (1-2 s, never
lower than the 1 s upstream asks for), error back-off (1-30 s), `queue_size`, `concurrency`, `ordered_per_thread`, de-duplication
size and lifetime, `ack`, `handler_timeout`.

## Observing it

Queue depth, processing latency, handler failures and missed events are available as metrics
([Logging and metrics](logging-and-metrics.md)); `bot.runtime_stats()` and `bot.dispatcher.stats()` give the counters on demand.
