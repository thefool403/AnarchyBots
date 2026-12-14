# Buttons and rich embeds

Upstream ([Sending messages](https://api.anarchyapps.org/developers/bots#mensajes)) supports exactly these message
shapes, and this SDK builds exactly these - no invented components, **no dropdowns, no modals, no native slash commands**:

| Shape | How |
|---|---|
| text (+ buttons, + quote) | `send_message(thread, "text", buttons=[...], reply_to=message_id)` |
| photo (alone) | `messages.send_photo(thread, source)` |
| card (embed) with optional text and buttons | `send_message(thread, embed=Embed(...), content=..., buttons=[...])` |

`Button` and `Embed` are both **validated builders** and the wire models: what you build is what is sent, and every
upstream limit is checked **locally, before a request is made** (nothing is charged against your rate limits for a
value that could never work).

## Buttons

```python
# doctest: run
from AnarchyBots import Button, ValidationError

yes = Button(id="vote_yes", label="Yes")
assert Button.coerce(("vote_no", "No")) == Button(
    id="vote_no", label="No"
)  # a (id, label) pair works anywhere

try:
    Button(id="has space", label="Nope")
except ValidationError as exc:
    print(exc.field, "-", exc)
```

* up to **5** buttons per message; `id`: 1-32 characters of letters, digits, `_` and `-`; `label`: up to 40 characters;
* a tap arrives as an `interaction` event carrying `button_id` and `label` (**not** the role of who pressed it, see below);
* buttons can only be **removed**, never added or relabelled. For new buttons, send a new message; that is how a poll is closed.

## Rich embeds

```python
# doctest: run
from AnarchyBots import Embed, ValidationError

embed = (
    Embed(title="Music player")
    .set_description("Currently playing")
    .set_color("#5865F2")
    .add_field(name="Queue", value="3 tracks", inline=True)
    .add_field(name="Volume", value="80 %", inline=True)
    .set_footer("Anarchy Music Bot")
)
print(embed.to_wire())  # exactly the JSON the API receives

try:
    embed.set_url("http://insecure.example")  # only https
except ValidationError as exc:
    print(exc.field, "-", exc)
```

Builders are **immutable**: every `set_*` / `add_*` returns a *new*, validated `Embed`, so one base embed can be reused
safely from many tasks.

| Part | Limit |
|---|---|
| `title` | 256 characters |
| `description` | 2000 characters (line breaks allowed) |
| `url` | `https` only, 512 characters (tapping the title opens it) |
| `color` | `#RRGGBB` (also accepts an `int`) |
| `author.name` | 100 characters |
| `footer.text` | 200 characters |
| `fields` | up to 10; `name` 100, `value` 500; `inline=True` places fields side by side |
| `image` | an image **hosted by Anarchy**: the URL returned by an upload (see below) |
| whole embed | needs at least a `title`, a `description`, a field or an `image` |

The server also refuses a title, author or footer that poses as the Team or staff (`invalid_embed`); that check is
upstream's and cannot be done locally.

Upstream cleans every text, and apps that cannot draw the card show a text summary that the **server** writes into
`content` (up to 2000 characters). In a stored message the card lives in `extensions.bot.embed` and your own text in
`extensions.bot.text`.

## Images in embeds and photo messages

Images are **never fetched from a URL**. You upload the bytes once (`POST /media`, PNG/JPEG/WebP/GIF up to 512 KB) and
use the returned URL; the SDK only lets a URL obtained that way into a message (see [Images](media.md)).

```python
# doctest: run
import asyncio

from AnarchyBots import AsyncAnarchyClient, Embed
from AnarchyBots.testing.factories import make_png  # a tiny valid PNG; use your own bytes or a Path


async def main() -> None:
    async with AsyncAnarchyClient(token=TOKEN) as bot:
        upload = await bot.upload_media(
            make_png()
        )  # bytes, a pathlib.Path, a str path or a binary file
        await bot.messages.send_photo(
            THREAD_ID, upload
        )  # a photo goes alone: no text, buttons or embed
        card = (
            Embed(title="Result").set_description("Ana won").set_image(upload)
        )  # one upload, many sends
        await bot.send_message(THREAD_ID, "Final:", embed=card)  # text + embed
        await bot.send_message(THREAD_ID, embed=card)  # embed only


asyncio.run(main())
```

## Replies, editing and removing buttons

```python
# doctest: run
import asyncio

from AnarchyBots import AsyncAnarchyClient, Button


async def main() -> None:
    async with AsyncAnarchyClient(token=TOKEN) as bot:
        poll = await bot.send_message(
            THREAD_ID,
            "Who wins?",
            buttons=[
                Button(id="a", label="Team A"),
                Button(id="b", label="Team B"),
                Button(id="skip", label="Skip"),
            ],
        )
        await bot.messages.reply(THREAD_ID, poll.message_id, "Votes are open")  # quotes the poll
        await bot.messages.remove_buttons(
            THREAD_ID, poll.message_id, ids=["skip"]
        )  # selective removal

        # Close the poll: show the result *and* remove the buttons. Text is editable for 15 minutes only,
        # removing buttons always works, so the helper tells you when you must post a new message instead.
        result = await bot.messages.edit_text_or_remove_buttons(
            THREAD_ID, poll.message_id, "Closed: Team A wins"
        )
        if result.edit_window_closed:
            await bot.send_message(THREAD_ID, "Closed: Team A wins", reply_to=poll.message_id)


asyncio.run(main())
```

* `messages.remove_buttons(thread, message)` removes **all** buttons, `ids=[...]` only the named ones. Both work at any time.
* The text of a **photo** or an **embed** can never be edited (`not_editable`); send another message.
* `reply_to` is a quote: the full quote comes back only if the bot was allowed to read that message, otherwise just the
  `replyMessageId`.

## Handling a button press

An `interaction` event says *which button* of *which message* was pressed and *who* (`uid`, `nickname`). It does **not**
carry that person's community role. Never authorize on a button id (anyone can press a button, and an id is just a
string you chose); authorize on something **you** stored out of band, e.g. "who created this poll":

```python
# doctest: run-async
import contextlib

from AnarchyBots import AsyncAnarchyClient, Button

async with AsyncAnarchyClient(token=TOKEN) as bot:
    sent = await bot.send_message(
        THREAD_ID, "Close the poll?", buttons=[Button(id="close", label="Close")]
    )
    owners = {
        sent.message_id: "uid-of-whoever-created-the-poll"
    }  # YOUR record, never derived from chat text

    server.press_button(thread, sent.message_id, "close", user)  # (the fake server simulates a tap)
    async with contextlib.aclosing(bot.events.stream(after="0", wait=0)) as events:
        async for event in events:
            if event.type != "interaction":
                continue
            if event.button_id == "close" and event.user.uid == owners.get(event.message_id):
                await bot.messages.remove_buttons(event.thread_id, event.message_id)
            else:
                print("ignored a press by", event.user.nickname)  # fail closed
            break
```

The [command framework](commands.md) has this built in (`InteractionAuthorizer`), and fails closed when it cannot
establish who may press a button.
