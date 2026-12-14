# Quick start

!!! warning "Unofficial SDK"
    `anarchy-bot-sdk` is a community project. It is **not affiliated with or endorsed by Anarchy**. The official
    reference is <https://api.anarchyapps.org/developers/bots> and always wins over this documentation.

Every example on this page is executed by the test-suite against an in-process fake of the Anarchy API
([`FakeAnarchyServer`](testing.md)), so the code is known to run. In the examples `TOKEN` is your bot token and
`THREAD_ID` the id of a chat your bot was added to (a string of digits such as `"48213"`).

## 1. Install

```bash
pip install anarchy-bot-sdk            # Python 3.11 - 3.14
```

Optional features live behind extras (`[webhook]`, `[redis]`, `[live]`, `[media]`, `[observability]`, `[cli]`);
see [Installation](installation.md).

## 2. Create a bot and keep its token safe

In the Anarchy app open **Settings › Developers** and create a bot. The token (`anb_…`) and the webhook secret
are shown **once**: store them in a secret manager or an environment variable, never in a repository. A community
leader then adds the bot to a public chat by its `botId`.

The SDK never reads the environment on its own. Read the variable yourself (or opt in with
[`EnvCredentialProvider`](authentication.md)):

```python
# doctest: skip
import os

TOKEN = os.environ["ANARCHY_BOT_TOKEN"]
```

## 3. Say hello (asynchronous)

```python
# doctest: run
import asyncio

from AnarchyBot import AsyncAnarchyClient


async def main() -> None:
    async with AsyncAnarchyClient(token=TOKEN) as bot:
        identity = await bot.me()
        print(f"{identity.bot.name} is in {len(identity.threads)} chat(s)")
        await bot.send_message(thread_id=THREAD_ID, content="Hello from Python!")


asyncio.run(main())
```

`bot.me()` is `GET /me`. It has its own rate limit (`bot-read`), so call it once at start-up, not before every send.
The client owns one connection pool: create it once per bot and share it between tasks.

## 4. The same, synchronously

```python
# doctest: run
from AnarchyBot import AnarchyClient

with AnarchyClient(token=TOKEN) as bot:
    identity = bot.me()
    bot.send_message(thread_id=THREAD_ID, content="Hello from Python!")
```

Both clients have the same methods and behaviour ([details](sync-and-async.md)). The synchronous client never
needs an event loop and never calls `asyncio.run`.

## 5. Buttons and cards

```python
# doctest: run
import asyncio

from AnarchyBot import AsyncAnarchyClient, Button, Embed


async def main() -> None:
    async with AsyncAnarchyClient(token=TOKEN) as bot:
        embed = (
            Embed(title="Music player")
            .set_description("Currently playing")
            .add_field(name="Queue", value="3 tracks")
            .set_footer("Anarchy Music Bot")
        )
        sent = await bot.send_message(
            thread_id=THREAD_ID,
            embed=embed,
            buttons=[Button(id="pause", label="Pause"), Button(id="skip", label="Skip")],
        )
        print("posted message", sent.message_id)


asyncio.run(main())
```

Every limit of the upstream API (2000 characters, 5 buttons, 10 embed fields, `https`-only links…) is checked
**before** a request is sent. See [Buttons and rich embeds](buttons-and-embeds.md).

## 6. Receive events by polling

A bot without a webhook receives its events by long polling: no server and no public URL needed. The SDK handles the
cursor, the idle pause and the retry back-off.

<!-- doctest-setup
server.say(thread, user, "!ping")
-->
```python
# doctest: run
import asyncio
import contextlib

from AnarchyBot import AsyncAnarchyClient, Button


async def main() -> None:
    async with AsyncAnarchyClient(token=TOKEN) as bot:
        await bot.me()
        # after="0" = everything the server kept; leave it out to start at the newest event
        async with contextlib.aclosing(bot.events.stream(after="0", wait=0)) as events:
            async for event in events:
                if event.type == "message" and event.command and event.command.name == "ping":
                    await bot.messages.send(
                        event.thread_id,
                        "pong",
                        reply_to=event.message.message_id,
                        buttons=[Button(id="again", label="Again")],
                    )
                    break  # this demo stops after one reply; a real bot keeps looping


asyncio.run(main())
```

Things to know (all documented upstream, all handled by the SDK):

* The queue only starts filling once you poll, keeps 24 h / 1000 events, and **stops filling after 24 h without a
  call**. A call with `wait=25` is a long poll; if it returns empty in under a second the SDK sleeps 1–2 s instead
  of hammering the server.
* Delivery is **at-least-once**: de-duplicate on `event.event_id` and make handlers idempotent. The SDK's
  dispatcher does this for you (see [Events and polling](events.md)).
* A bot with a webhook cannot poll (`409 webhook_mode`); the SDK treats that as terminal and does not retry.

## 7. Handlers and commands

For a bot that stays up, register handlers and let the SDK run the polling loop. `@bot.on(...)` takes event types (no type
= every event; unknown future types arrive as `UnknownEvent`), and `@bot.command(...)` is the command framework
([Commands](commands.md): aliases, groups, typed arguments, cooldowns, permissions):

<!-- doctest-setup
server.say(thread, user, "!ping")
-->
```python
# doctest: run
import asyncio

from AnarchyBot import AsyncAnarchyClient


async def main() -> None:
    async with AsyncAnarchyClient(token=TOKEN) as bot:
        answered = asyncio.Event()

        @bot.on("message")
        async def on_message(event) -> None:
            print("got:", event.message.content)

        @bot.command("ping")
        async def ping(ctx) -> None:
            await ctx.reply("Pong!")
            answered.set()

        # A real bot simply runs:  await bot.run_polling()   (until cancelled or a terminal error)
        poller = asyncio.create_task(bot.run_polling(after="0", wait=0))
        await asyncio.wait_for(answered.wait(), timeout=10)  # demo only
        await bot.stop_polling()  # graceful: running handlers finish, the cursor is saved
        await poller


asyncio.run(main())
```

Handlers run outside your polling loop with bounded concurrency, de-duplication on `event_id` and per-chat ordering;
a failing handler never stops the bot. Delivery is **at-least-once**, so keep handlers idempotent.

## 8. Handle errors

```python
# doctest: run
import asyncio

from AnarchyBot import AsyncAnarchyClient
from AnarchyBot.exceptions import MessageNotFoundError, RateLimitError


async def main() -> None:
    async with AsyncAnarchyClient(token=TOKEN) as bot:
        try:
            await bot.delete_message(THREAD_ID, "999999")
        except (
            MessageNotFoundError
        ) as exc:  # branch on the stable cause, never on the status number
            print(exc.cause, exc.http_status)
        except RateLimitError as exc:
            print("slow down for", exc.retry_after, "s")


asyncio.run(main())
```

Every documented error cause has its own exception class: see [Errors](errors.md).

## Where next?

| I want to… | Read |
|---|---|
| understand each operation | [REST API](rest-api.md), [Profile](profile.md), [Images](media.md) |
| keep a bot alive across restarts | [Rate limiting](rate-limiting.md), [Retry and idempotency](retry-and-idempotency.md) |
| understand events, polling and handlers | [Events and polling](events.md) |
| receive events by webhook | [Webhooks](webhooks.md) |
| build commands | [Commands](commands.md) |
| run it in production | [Docker](docker.md), [Security](security.md), [Configuration](configuration.md) |
| test my own bot | [Testing](testing.md) |
