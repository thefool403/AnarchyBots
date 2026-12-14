"""Profile manager: read and update the bot's profile, picture, cover and gallery, quota-aware.

What it shows
-------------
* ``bot.profile.get()`` reads the profile (an empty ``PATCH /me``; it spends ``bot-profile`` quota, and
  ``GET /me`` does not include the profile).
* ONE ``bot.profile.update(...)`` call changes many fields at once (a single request): batching is the
  cheapest way to stay inside ``bot-profile`` (burst 5, then 1 per 6 s, 300/hour).
* **Omitted vs null.** A field you do not pass is not sent and does not change. ``None`` is sent as JSON
  ``null`` and CLEARS the field (status, bio, colours, cover animation). The demo proves both:
  ``set_colors(accent=...)`` leaves the background alone, ``set_colors(background=None)`` clears it.
* ``set_icon`` / ``set_cover`` / ``add_gallery_image`` upload RAW image bytes (PNG/JPEG/WebP/GIF, up to
  512 KB, validated locally first) and share the strict ``bot-icon`` rule (burst 3, then 1 per 60 s,
  10/hour). The gallery helpers (reorder, caption, remove) first read the profile (one more
  ``bot-profile`` call) because the API's ``gallery`` field is the COMPLETE new order.
* Upstream rules: names, bios and captions may not pose as staff or the Team; the BOT badge cannot be
  removed (never write the "BOT" line yourself); frame, name style and nameplate are chosen by the owner
  in the app, not by the token.
* At the end the example puts everything back (use ``--keep`` to leave the changes).

Run
---
    python examples/profile_manager.py --demo
    ANARCHY_BOT_TOKEN=anb_... python examples/profile_manager.py            # dry run: prints the plan only
    ANARCHY_BOT_TOKEN=anb_... python examples/profile_manager.py --apply    # really changes THIS bot's profile
    add --extended for the gallery tour (waits about a minute: bot-icon allows only 3 uploads in a burst)

Security notes: token only from the environment. Real mode never changes anything without ``--apply``,
changes the name/prefix/bio only with ``--full``, and restores the original values at the end unless
``--keep``. Use a TEST bot.
"""

from __future__ import annotations

import argparse
import struct
import zlib

from _demo_support import main_guard, open_async, parse_demo_args

from AnarchyBots import AsyncAnarchyClient
from AnarchyBots.config import ClientConfig, RateLimitConfig
from AnarchyBots.testing import FakeClock

PLAN = """\
Plan (quota in brackets: bot-profile = burst 5, 1 per 6 s; bot-icon = burst 3, 1 per 60 s):
  1. read the profile                                   [bot-profile x1]
  2. one update(): status, bio*, colours, animation, name*, prefix*   [bot-profile x1]   (* only with --full)
  3. set_colors(accent=...)  -> background is NOT touched   [bot-profile x1]
  4. set_colors(background=None) -> background is CLEARED   [bot-profile x1]
  5. upload icon, cover, one gallery image               [bot-icon x3]
  6. (--extended) second gallery image, reorder, caption, remove, remove cover   [bot-icon x1 + bot-profile x4..]
  7. restore the originals (unless --keep)               [bot-profile x1..2]
"""


def make_png(width: int, height: int, rgb: tuple[int, int, int]) -> bytes:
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


def _cli(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--apply", action="store_true", help="real mode: actually change this bot's profile"
    )
    parser.add_argument(
        "--full", action="store_true", help="also change name, command prefix and bio"
    )
    parser.add_argument(
        "--extended", action="store_true", help="gallery tour (waits ~1 minute for bot-icon quota)"
    )
    parser.add_argument(
        "--keep", action="store_true", help="do not restore the original profile at the end"
    )


def say(message: str) -> None:
    print(message, flush=True)


async def tour(bot: AsyncAnarchyClient, *, full: bool, extended: bool, keep: bool) -> bool:
    ok = True
    identity = (
        await bot.me()
    )  # GET /me (bot-read): the current name and prefix, to restore them later
    original_name = identity.bot.name
    original_prefix = identity.bot.command_prefix or "!"

    before = await bot.profile.get()  # 1
    say(
        f"1. read: bio={before.bio!r} accent={before.accent_color} background={before.background_color}"
    )

    changes: dict[str, object] = {
        "status": "Profile tour",
        "accent_color": "#5865F2",
        "background_color": "#112233",
        "cover_animation": "slow,blur",
    }
    if full:
        changes |= {
            "name": "Tour bot",
            "command_prefix": "$",
            "bio": "Hello, I am a demo bot.\n[B]Try[/B] $help",
        }
    result = await bot.profile.update(**changes)  # type: ignore[arg-type]  # 2: ONE request, many fields
    say(
        f"2. update: status={result.bot.status_text!r} accent={result.profile.accent_color} animation={result.profile.cover_animation}"
    )

    result = await bot.profile.set_colors(accent="#FF8800")  # 3: background omitted -> unchanged
    kept = result.profile.background_color == "#112233"
    say(f"3. accent changed, background untouched: {kept}")
    ok = ok and kept

    result = await bot.profile.set_colors(background=None)  # 4: None -> JSON null -> cleared
    cleared = result.profile.background_color is None
    say(f"4. background=None clears it: {cleared}")
    ok = ok and cleared

    await bot.profile.set_icon(make_png(64, 64, (88, 101, 242)))  # 5: bot-icon x3
    cover = await bot.profile.set_cover(make_png(160, 60, (30, 30, 60)))
    first = await bot.profile.add_gallery_image(make_png(48, 48, (200, 80, 80)))
    say(
        f"5. icon set, cover set ({cover.profile.cover is not None}), gallery image added: ref_id={first.added.ref_id if first.added else None}"
    )

    if extended:  # 6
        second = await bot.profile.add_gallery_image(make_png(48, 48, (80, 200, 80)))
        assert first.added is not None
        assert second.added is not None
        order = [second.added.ref_id, first.added.ref_id]
        result = await bot.profile.reorder_gallery(order)
        result = await bot.profile.set_gallery_caption(first.added.ref_id, "First image")
        result = await bot.profile.remove_gallery_image(second.added.ref_id)
        result = await bot.profile.remove_cover()
        say(
            f"6. gallery now {[g.ref_id for g in result.profile.gallery]}, cover removed: {result.profile.cover is None}"
        )
        ok = ok and result.profile.cover is None and len(result.profile.gallery) == 1

    if not keep:  # 7: restore (None clears; the name/prefix/bio only if we changed them)
        restore: dict[str, object] = {"status": None, "accent_color": None, "cover_animation": None}
        if full:
            restore |= {"name": original_name, "command_prefix": original_prefix, "bio": before.bio}
        result = await bot.profile.update(**restore)  # type: ignore[arg-type]
        if not extended:
            result = await bot.profile.remove_cover()
        say(
            f"7. restored: status={result.bot.status_text!r} accent={result.profile.accent_color} cover={result.profile.cover}"
        )
        ok = ok and result.bot.status_text is None and result.profile.accent_color is None

    stats = bot.rate_limit_stats()
    if stats is not None:
        spent = {name: rule.acquired for name, rule in stats.rules.items() if rule.acquired}
        say(f"quota spent by this run: {spent}; waited {stats.waited_seconds:.0f}s in total")
    return ok


async def main(argv: list[str] | None = None) -> int:
    args = parse_demo_args(__doc__, argv=argv, extra=_cli)
    if not args.demo and not args.apply:
        say(PLAN)
        say("Dry run: nothing was sent. Add --apply to change this bot's profile (use a TEST bot).")
        return 0
    # bot-icon refills 1 per 60 s after a burst of 3: let the limiter wait up to 90 s (the default cap is 30 s).
    extra: dict[str, object] = {"config": ClientConfig(rate_limit=RateLimitConfig(max_wait=90.0))}
    if args.demo:
        extra["clock"] = FakeClock()  # the fake quota waits are virtual: instant
    async with open_async(
        args, will="CHANGE this bot's profile (and restore it)", needs_thread=False, **extra
    ) as session:
        full, extended = args.full or bool(args.demo), args.extended or bool(args.demo)
        if not args.demo:
            say(PLAN)
        ok = await tour(session.bot, full=full, extended=extended, keep=args.keep)
    return 0 if ok else 1


if __name__ == "__main__":
    main_guard(main)
