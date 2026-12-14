"""Embed bot: a rich card built with the ``Embed`` builder, an uploaded image, buttons and a photo.

What it shows
-------------
* The immutable-style ``Embed`` builder (every setter returns a NEW validated object) with every upstream
  limit checked locally BEFORE a request is sent: title <= 256, description <= 2000, up to 10 fields
  (name <= 100, value <= 500), author <= 100, footer <= 200, ``https`` links <= 512, ``#RRGGBB`` colour.
* The image of a card (or a photo-only message) must be a URL **this server gave you**: upload the bytes
  with ``bot.media.upload(...)`` (raw body, PNG/JPEG/WebP/GIF up to 512 KB) and pass the returned
  ``MediaUpload``. The SDK refuses any other URL (see image_upload_bot.py); it never fetches anything.
  ``media_cache=True`` reuses the URL for identical bytes, so a command used many times uploads once.
* Message shapes: text + embed + buttons, embed-only, photo-only. Apps that cannot draw an embed show a text
  summary that the server builds into ``content``.
* The image here is generated in memory (no file, no network) with the standard library.

Run
---
    python examples/embed_bot.py --demo
    ANARCHY_BOT_TOKEN=anb_... python examples/embed_bot.py      # then write !card / !embed / !photo in a chat

Security notes: token only from the environment. Rate rule ``bot-media`` allows 5 uploads in a burst, then
1 per 6 s (100/hour); the SDK waits for quota for you (bounded by ``RateLimitConfig.max_wait``).
"""

from __future__ import annotations

import struct
import zlib

from _demo_support import DemoWorld, main_guard, open_async, parse_demo_args, run_for

from AnarchyBots import AsyncAnarchyClient, Button, Embed
from AnarchyBots.commands import CommandContext
from AnarchyBots.exceptions import ValidationError
from AnarchyBots.testing import FakeClock


def make_png(
    width: int = 96, height: int = 54, rgb: tuple[int, int, int] = (88, 101, 242)
) -> bytes:
    """A small valid PNG (solid colour), built with ``struct`` + ``zlib`` only."""

    def chunk(tag: bytes, data: bytes) -> bytes:
        body = tag + data
        return (
            struct.pack(">I", len(data)) + body + struct.pack(">I", zlib.crc32(body) & 0xFFFFFFFF)
        )

    raw = b"".join(b"\x00" + bytes(rgb) * width for _ in range(height))
    header = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    return (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", header)
        + chunk(b"IDAT", zlib.compress(raw))
        + chunk(b"IEND", b"")
    )


def register(bot: AsyncAnarchyClient) -> None:
    @bot.command("card", description="A full card: text, embed with image and a button")
    async def card(ctx: CommandContext) -> None:
        image = await bot.media.upload(
            make_png()
        )  # POST /media: raw bytes in, a URL on this server out
        embed = (
            Embed(title="Match finished")
            .set_url("https://bot.example/matches/77")  # https only; tapping the title opens it
            .set_color("#5865F2")
            .set_description("Ana won the final round.")
            .set_author("Demo bot")
            .add_field(name="Points", value="12", inline=True)
            .add_field(name="Streak", value="3", inline=True)
            .set_footer("Round 3 of 3")
            .set_image(image)
        )
        await ctx.reply("Result:", embed=embed, buttons=[Button(id="again", label="Another match")])

    @bot.command("embed", description="An embed-only message (no text)")
    async def embed_only(ctx: CommandContext) -> None:
        await ctx.send(
            embed=Embed(title="Just a card").set_description("No text, no image, no buttons.")
        )

    @bot.command("photo", description="A photo-only message")
    async def photo(ctx: CommandContext) -> None:
        # A photo goes alone: with text, buttons or an embed the API answers invalid_request.
        await bot.messages.send_photo(
            ctx.thread_id, make_png(rgb=(34, 139, 34)), reply_to=ctx.message_id
        )


async def main(argv: list[str] | None = None) -> int:
    args = parse_demo_args(__doc__, argv=argv)
    extra = {"clock": FakeClock(), "media_cache": True} if args.demo else {"media_cache": True}
    async with open_async(
        args,
        will="answer !card / !embed / !photo in every chat the bot was added to",
        needs_thread=False,
        **extra,
    ) as session:
        bot, world = session.bot, session.demo
        register(bot)
        if world is None:
            await bot.run_polling()
            return 0
        return await _demo(bot, world)


async def _demo(bot: AsyncAnarchyClient, world: DemoWorld) -> int:
    # Local validation: an invalid card never reaches the network.
    try:
        Embed(title="x" * 300)
    except ValidationError as exc:
        print(f"local validation caught: field={exc.field!r} limit={exc.limit}")
    try:
        Embed(title="t").set_url("http://insecure.example")
    except ValidationError as exc:
        print(f"local validation caught: field={exc.field!r} (https only)")

    await bot.start_polling(after="0")
    try:
        for index, text in enumerate(["!card", "!card", "!embed", "!photo"], start=1):
            world.say(text)
            # (the second !card re-uses the cached upload: see the POST /media count below)
            if not await run_for(10.0, until=lambda n=index: len(world.bot_messages()) >= n):
                raise RuntimeError(f"no reply to {text}")
    finally:
        await bot.stop_polling()
    print("\n".join(world.transcript()))
    uploads = [r for r in world.server.requests if r.method == "POST" and r.path.endswith("/media")]
    shown = world.bot_messages()[0]
    print(
        f"POST /media requests: {len(uploads)} (media cache + a different photo); first card text for old apps:"
    )
    print((shown.content or "")[:200])
    return 0 if shown.embed and shown.buttons and uploads else 1


if __name__ == "__main__":
    main_guard(main)
