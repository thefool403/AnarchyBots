"""Image upload bot: every upload source, local validation, optional Pillow resizing, and no URL fetching.

What it shows
-------------
* ``bot.media.upload(source)`` accepts ``bytes``, a ``pathlib.Path``, a path string and a binary file
  object. The upload is the documented RAW body (the image bytes), not multipart.
* Everything is validated locally BEFORE any request: real size (<= 512 KB, measured on the bytes, never
  on a header), the image signature (PNG/JPEG/WebP/GIF only; the extension or a declared MIME type never
  overrides what the bytes are) and the structure. Failures raise ``MediaError`` subclasses and send
  nothing (the demo proves it by counting requests).
* ``!shrink`` re-encodes an oversized image to fit 512 KB with Pillow, with decompression-bomb limits
  (optional extra: ``pip install "AnarchyBots[media]"``).
* **The SDK never fetches a URL.** ``!url https://...`` tries to send a chat-supplied URL as an image: the
  client refuses it (``UntrustedMediaUrlError``), because only URLs returned by ``POST /media`` are valid,
  and a bot that fetched what a chat member typed would let that member make your machine request
  anything (your router, your cloud's internal addresses).
* ``--file`` / ``--images-dir`` (real mode, set by the OPERATOR on the command line, never by chat text):
  the file must resolve inside the allowed directory (no ``..`` or symlink escapes), be a regular file,
  and look like an image.

Run
---
    python examples/image_upload_bot.py --demo
    ANARCHY_BOT_TOKEN=anb_... python examples/image_upload_bot.py --images-dir ./pics --file ./pics/logo.png
    # then in a chat: !logo  !sources  !svg  !huge  !url https://example.com/a.png  !shrink  !file

Security notes: token only from the environment. Uploads count toward ``bot-media`` (5 burst, then 1 per
6 s, 100/hour) and toward the daily upload budget of the bot owner's account.
"""

from __future__ import annotations

import argparse
import io
import random
import struct
import tempfile
import zlib
from pathlib import Path

from _demo_support import DemoWorld, main_guard, open_async, parse_demo_args, run_for

from AnarchyBots import AsyncAnarchyClient
from AnarchyBots.commands import CommandContext, Cooldown
from AnarchyBots.exceptions import MediaError, MissingDependencyError
from AnarchyBots.media import fit_image, read_media_source
from AnarchyBots.testing import FakeClock

PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"


def make_png(
    width: int,
    height: int,
    rgb: tuple[int, int, int] | None = None,
    *,
    noise_seed: int | None = None,
) -> bytes:
    """A valid PNG: solid colour, or incompressible noise when ``noise_seed`` is given."""

    def chunk(tag: bytes, data: bytes) -> bytes:
        body = tag + data
        return (
            struct.pack(">I", len(data)) + body + struct.pack(">I", zlib.crc32(body) & 0xFFFFFFFF)
        )

    if noise_seed is None:
        row = bytes(rgb or (88, 101, 242)) * width
        raw = b"".join(b"\x00" + row for _ in range(height))
    else:
        rng = random.Random(noise_seed)
        raw = b"".join(b"\x00" + rng.randbytes(width * 3) for _ in range(height))
    header = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    return (
        PNG_SIGNATURE
        + chunk(b"IHDR", header)
        + chunk(b"IDAT", zlib.compress(raw, 1))
        + chunk(b"IEND", b"")
    )


def _resolve(value: str | None) -> Path | None:
    """The operator's own command-line path, made absolute (never a path that came from chat)."""
    return Path(value).resolve() if value else None


def _cli(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--images-dir", help="directory uploads from --file must stay inside (real mode)"
    )
    parser.add_argument(
        "--file", help="an image file inside --images-dir that !file uploads (real mode)"
    )


def register(
    bot: AsyncAnarchyClient, *, images_dir: Path | None = None, file: Path | None = None
) -> None:
    uploads = Cooldown(1, 20, "bot")  # each upload spends bot-media quota: keep command spam cheap

    @bot.command(
        "logo",
        description="Upload a generated PNG (bytes) and send it as a photo",
        cooldown=uploads,
    )
    async def logo(ctx: CommandContext) -> None:
        await bot.messages.send_photo(ctx.thread_id, make_png(120, 60), reply_to=ctx.message_id)

    @bot.command(
        "sources",
        description="Upload the same pictures from bytes, a Path, a str path and a file object",
    )
    async def sources(ctx: CommandContext) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            green = Path(tmp) / "green.png"
            green.write_bytes(make_png(64, 64, (34, 139, 34)))
            with green.open("rb") as handle:
                results = [
                    await bot.media.upload(make_png(64, 64)),  # bytes
                    await bot.media.upload(green),  # pathlib.Path
                    await bot.media.upload(
                        str(green)
                    ),  # str path (same bytes: served from the cache)
                    await bot.media.upload(
                        io.BytesIO(make_png(64, 64))
                    ),  # file object (same bytes as #1)
                    await bot.media.upload(handle),  # an open binary file
                ]
        await ctx.reply(
            f"Uploaded {len(results)} sources; distinct URLs: {len({r.url for r in results})}"
        )

    @bot.command("svg", description="Show that a non-image (SVG/HTML) is rejected locally")
    async def svg(ctx: CommandContext) -> None:
        try:
            await bot.media.upload(
                b"<svg xmlns='http://www.w3.org/2000/svg'><script>1</script></svg>"
            )
        except MediaError as exc:
            await ctx.reply(f"Rejected locally: {type(exc).__name__}")

    @bot.command("huge", description="Show that a file over 512 KB is rejected locally")
    async def huge(ctx: CommandContext) -> None:
        try:
            await bot.media.upload(PNG_SIGNATURE + b"\x00" * (600 * 1024))
        except MediaError as exc:
            await ctx.reply(f"Rejected locally: {type(exc).__name__}")

    @bot.command("url", description="Show that chat-supplied URLs are never used")
    async def url(ctx: CommandContext, link: str) -> None:
        try:
            await bot.messages.send(ctx.thread_id, image=link)
        except MediaError as exc:
            await ctx.reply(f"I never fetch or forward URLs from chat ({type(exc).__name__}).")

    @bot.command(
        "shrink",
        description="Re-encode an oversized image to fit 512 KB (needs Pillow)",
        cooldown=uploads,
    )
    async def shrink(ctx: CommandContext) -> None:
        big = make_png(520, 520, noise_seed=7)  # ~800 KB of incompressible noise
        try:
            fitted = fit_image(big, max_bytes=512 * 1024)
        except MissingDependencyError as exc:
            await ctx.reply(str(exc))
            return
        await bot.messages.send_photo(ctx.thread_id, fitted.data, reply_to=ctx.message_id)
        await ctx.send(
            f"{len(big) // 1024} KB -> {len(fitted.data) // 1024} KB ({fitted.mime}, {fitted.width}x{fitted.height})"
        )

    @bot.command(
        "file",
        description="Upload the operator-configured file (confined to --images-dir)",
        cooldown=uploads,
    )
    async def upload_file(ctx: CommandContext) -> None:
        if file is None or images_dir is None:
            await ctx.reply("The operator did not configure --file and --images-dir.")
            return
        try:
            payload = read_media_source(
                file, base_dir=images_dir
            )  # confinement + size + signature checks
        except MediaError as exc:
            await ctx.reply(f"Refused: {type(exc).__name__}")
            return
        await bot.messages.send_photo(ctx.thread_id, payload.data, reply_to=ctx.message_id)


async def main(argv: list[str] | None = None) -> int:
    args = parse_demo_args(__doc__, argv=argv, extra=_cli)
    extra = {"clock": FakeClock(), "media_cache": True} if args.demo else {"media_cache": True}
    async with open_async(
        args,
        will="answer !logo / !sources / ... in every chat the bot was added to",
        needs_thread=False,
        **extra,
    ) as session:
        bot, world = session.bot, session.demo
        register(bot, images_dir=_resolve(args.images_dir), file=_resolve(args.file))
        if world is None:
            await bot.run_polling()
            return 0
        return await _demo(bot, world)


def _media_posts(world: DemoWorld) -> int:
    return sum(1 for r in world.server.requests if r.method == "POST" and r.path.endswith("/media"))


async def _demo(bot: AsyncAnarchyClient, world: DemoWorld) -> int:
    await bot.start_polling(after="0")
    snapshots: dict[str, int] = {}
    try:
        script = [
            "!logo",
            "!sources",
            "!svg",
            "!huge",
            "!url https://evil.example/x.png",
            "!shrink",
            "!file",
        ]
        for index, text in enumerate(script, start=1):
            if text == "!svg":
                snapshots["before"] = _media_posts(world)
            world.say(text)
            wanted = index + (1 if text == "!shrink" else 0)  # !shrink posts a photo and a caption
            if not await run_for(15.0, until=lambda n=wanted: len(world.bot_messages()) >= n):
                raise RuntimeError(f"no reply to {text}")
            if text.startswith("!url"):
                snapshots["after"] = _media_posts(world)
    finally:
        await bot.stop_polling()
    print(chr(10).join(world.transcript()))
    replies = [m.content or "" for m in world.bot_messages()]
    local_only = (
        replies[2].startswith("Rejected locally")
        and replies[3].startswith("Rejected locally")
        and "never fetch" in replies[4]
        and snapshots["before"] == snapshots["after"]
    )
    print(
        f"POST /media total: {_media_posts(world)}; svg/huge/url rejected without any request: {local_only}"
    )
    return 0 if local_only else 1


if __name__ == "__main__":
    main_guard(main)
