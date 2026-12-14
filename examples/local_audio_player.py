"""Local audio player: a chat-controlled playlist of LOCAL files in a live room (provider-agnostic).

Commands: ``!join`` ``!play <name>`` ``!pause`` ``!resume`` ``!skip`` ``!queue`` ``!stop`` ``!leave``.

What it shows
-------------
* A community bot in a live room publishing audio from local files through the SDK's player: a bounded
  ``PlaybackQueue`` (enqueue / skip / clear / loop) driven by a ``PlaylistRunner`` and a ``LiveRoomSession``
  (``play`` / ``pause`` / ``resume`` / ``stop_playback``). There is NO music provider in the SDK: you turn
  names into audio sources yourself (here: your own folder of files).
* **Names come from your own list.** ``!play intro`` looks ``intro`` up in a fixed library built from the
  operator's directory; chat text is never a path or a URL (upstream: "Take names from your own list").
  Files are opened with ``base_dir`` confinement (no ``..``/symlink escapes), only regular local files, and
  WAV is decoded with the standard library. Other formats need FFmpeg (``ffmpeg`` on PATH or
  ``LiveConfig(ffmpeg_path=...)``); the SDK runs it as an argument list (no shell), with a protocol
  whitelist, so it can only read that local file.
* Publishing starts only after ``room.ready`` (``LiveRoomManager.join`` returns once the room is READY).
* **Joining takes seconds** (``LiveRoomManager.join`` returns once ``room.ready`` has arrived). ``room.*`` events travel on
  their own per-chat lane, so a command handler MAY ``await manager.join()`` directly; this example still replies at once and
  runs the join in a background task so the chat gets an immediate answer. (The handler would occupy one
  ``EventConfig.concurrency`` slot while waiting; keep ``concurrency >= 2``, the default is 8.)
* You answer for what the bot plays (rights/licences): only publish audio you may use.

Run
---
    python examples/local_audio_player.py --demo     # generates three tiny WAV files; mock audio connection
    pip install "AnarchyBots[live]"
    ANARCHY_BOT_TOKEN=anb_... python examples/local_audio_player.py --room-id 48213 \\
        --base-dir ./music --yes       # every .wav (or any file FFmpeg can read) in ./music becomes a name

Real mode needs a COMMUNITY bot token, the room's thread id and ``--yes`` (it will publish audio in that
room). Use a TEST community.
"""

from __future__ import annotations

import argparse
import asyncio
import math
import struct
import tempfile
import wave
from pathlib import Path

from _demo_support import DemoWorld, main_guard, open_async, parse_demo_args, run_for

from AnarchyBots import AsyncAnarchyClient
from AnarchyBots.commands import CommandContext
from AnarchyBots.config import LiveConfig
from AnarchyBots.exceptions import AnarchyError, MissingDependencyError
from AnarchyBots.live import (
    FFmpegNotFoundError,
    LiveRoomManager,
    LiveRoomSession,
    MockRtcAdapter,
    PlaybackQueue,
    PlaylistRunner,
    QueueItem,
)
from AnarchyBots.testing import FakeClock

AUDIO_SUFFIXES = {".wav", ".mp3", ".ogg", ".flac", ".m4a", ".opus"}


def write_wav(path: Path, hz: float, seconds: float, *, rate: int = 48_000) -> None:
    """A mono 16-bit sine tone as a WAV file (stdlib only)."""
    frames = b"".join(
        struct.pack("<h", int(0.15 * 32767 * math.sin(2 * math.pi * hz * n / rate)))
        for n in range(int(rate * seconds))
    )
    with wave.open(str(path), "wb") as out:
        out.setnchannels(1)
        out.setsampwidth(2)
        out.setframerate(rate)
        out.writeframes(frames)


class Player:
    """The bot's playlist state: one room, one queue, one runner (all per instance, no globals)."""

    def __init__(
        self,
        bot: AsyncAnarchyClient,
        manager: LiveRoomManager,
        library: dict[str, Path],
        base_dir: Path,
        room_id: str,
    ) -> None:
        self.bot, self.manager, self.library, self.base_dir, self.room_id = (
            bot,
            manager,
            library,
            base_dir,
            room_id,
        )
        self.queue = PlaybackQueue(max_size=20)
        self.session: LiveRoomSession | None = None
        self.runner: PlaylistRunner | None = None
        self.now_playing: str | None = None
        self._tasks: set[asyncio.Task[None]] = set()  # strong references to background work

    def spawn(self, coro) -> None:  # type: ignore[no-untyped-def]
        task = asyncio.create_task(coro)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def aclose(self) -> None:
        for task in list(self._tasks):
            task.cancel()
        await asyncio.gather(*self._tasks, return_exceptions=True)

    def _require(self) -> LiveRoomSession:
        if self.session is None:
            raise RuntimeError("not in the room: use !join first")
        return self.session

    async def join(self) -> None:
        self.session = await self.manager.join(self.room_id)
        self.runner = PlaylistRunner(
            self.queue,
            self.session,  # a LiveRoomSession is a playback controller (play / stop_playback)
            on_start=self._started,
            on_end=lambda item, result: setattr(self, "now_playing", None),
        )
        self.runner.start()

    def _started(self, item: QueueItem) -> None:
        self.now_playing = item.title

    def enqueue(self, name: str) -> int:
        path = self.library.get(name.lower())
        if path is None:  # the ONLY way to pick a file: a name from the operator's own list
            raise KeyError(name)
        session = self._require()
        return self.queue.enqueue(
            QueueItem(
                open=lambda: session.file_source(path, base_dir=self.base_dir), title=name.lower()
            )
        )

    async def leave(self) -> None:
        if self.runner is not None:
            await self.runner.stop()
        await self.manager.leave(self.room_id)


def register(bot: AsyncAnarchyClient, player: Player) -> None:
    async def join_and_announce(ctx: CommandContext) -> None:
        try:
            await player.join()
        except AnarchyError as exc:
            await ctx.send(f"Could not join: {type(exc).__name__}")
            return
        await ctx.send("Joined the room. Library: " + ", ".join(sorted(player.library)))

    @bot.command("join", description="Join the live room")
    async def join(ctx: CommandContext) -> None:
        await ctx.reply("Joining... (this waits for room.ready, so it runs in the background)")
        player.spawn(
            join_and_announce(ctx)
        )  # never await room.ready inside a handler of the same chat

    @bot.command("play", description="Queue a track by name from the library")
    async def play(ctx: CommandContext, name: str) -> None:
        try:
            position = player.enqueue(name)
        except KeyError:
            await ctx.reply("Unknown track. Library: " + ", ".join(sorted(player.library)))
            return
        except RuntimeError as exc:
            await ctx.reply(str(exc))
            return
        await ctx.reply(f"Queued {name.lower()} (position {position}).")

    @bot.command("pause", description="Pause playback")
    async def pause(ctx: CommandContext) -> None:
        player._require().pause()
        await ctx.reply("Paused.")

    @bot.command("resume", description="Resume playback")
    async def resume(ctx: CommandContext) -> None:
        player._require().resume()
        await ctx.reply("Resumed.")

    @bot.command("skip", description="Skip the current track")
    async def skip(ctx: CommandContext) -> None:
        if player.runner is not None:
            await player.runner.skip()
        await ctx.reply("Skipped.")

    @bot.command("queue", description="Show what is playing and queued")
    async def show_queue(ctx: CommandContext) -> None:
        waiting = ", ".join(item.title or "?" for item in player.queue.items) or "nothing"
        await ctx.reply(f"Now: {player.now_playing or 'nothing'}. Next: {waiting}.")

    @bot.command("stop", description="Clear the queue and stop playing")
    async def stop(ctx: CommandContext) -> None:
        if player.runner is not None:
            await player.runner.clear(stop_current=True)
        await ctx.reply("Stopped.")

    @bot.command("leave", description="Leave the room")
    async def leave(ctx: CommandContext) -> None:
        await player.leave()
        await ctx.reply("Left the room.")


def _cli(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--room-id", help="thread id of the live room (real mode)")
    parser.add_argument(
        "--base-dir",
        help="directory with your audio files (real mode); file names become track names",
    )
    parser.add_argument(
        "--yes",
        action="store_true",
        help="real mode: confirm that audio will be published in the room",
    )


def _resolve(value: str) -> Path:
    """The operator's own command-line directory, made absolute (never a path that came from chat)."""
    return Path(value).resolve()


def build_library(base_dir: Path) -> dict[str, Path]:
    return {
        p.stem.lower(): p
        for p in sorted(base_dir.iterdir())
        if p.is_file() and p.suffix.lower() in AUDIO_SUFFIXES
    }


async def main(argv: list[str] | None = None) -> int:
    args = parse_demo_args(__doc__, argv=argv, extra=_cli)
    if not args.demo and not (args.room_id and args.base_dir and args.yes):
        raise SystemExit(
            "error: real mode needs --room-id, --base-dir and --yes (audio is published in that room). Or use --demo."
        )
    extra = {"clock": FakeClock()} if args.demo else {}
    demo_kwargs = {"kind": "community"} if args.demo else None
    async with open_async(
        args,
        will=f"publish audio from {args.base_dir} in live room {args.room_id}",
        needs_thread=False,
        demo_kwargs=demo_kwargs,
        **extra,
    ) as session:
        bot, world = session.bot, session.demo
        caps = await bot.capabilities()
        if not caps.can_join_live_rooms:
            print("This is not a community bot: live rooms are unavailable.")
            return 1
        identity = await bot.me()
        config = LiveConfig()
        manager = LiveRoomManager(
            bot.live,
            config,
            bot_id=identity.bot.bot_id,
            bot_kind=caps.kind,
            adapter_factory=MockRtcAdapter if args.demo else None,
        )
        manager.attach(bot.dispatcher)
        player_ref: list[Player] = []
        try:
            if world is not None:
                with tempfile.TemporaryDirectory() as tmp:
                    base = Path(tmp)
                    for name, hz in (("intro", 330.0), ("theme", 440.0), ("outro", 550.0)):
                        write_wav(base / f"{name}.wav", hz, 0.7)
                    room = world.server.add_live_room(thread=world.thread)
                    player = Player(bot, manager, build_library(base), base, room.thread_id)
                    register(bot, player)
                    player_ref.append(player)
                    return await _demo(bot, world, player)
            base = _resolve(args.base_dir)
            player = Player(bot, manager, build_library(base), base, str(args.room_id))
            register(bot, player)
            player_ref.append(player)
            print(f"library: {', '.join(sorted(player.library)) or '(no audio files found)'}")
            await bot.run_polling()
            return 0
        except (FFmpegNotFoundError, MissingDependencyError) as exc:
            print(f"cannot play this audio here: {exc}")
            return 1
        finally:
            await manager.shutdown()
            if player_ref:
                await player_ref[0].aclose()


async def _demo(bot: AsyncAnarchyClient, world: DemoWorld, player: Player) -> int:
    await bot.start_polling(after="0")
    sent = 0

    async def command(text: str, *, replies: int = 1) -> None:
        nonlocal sent
        world.say(text)
        sent += replies
        if not await run_for(15.0, until=lambda: len(world.bot_messages()) >= sent):
            raise RuntimeError(f"no reply to {text}")

    try:
        await command("!join", replies=2)  # "Joining..." now, "Joined" when room.ready arrived
        for name in ("intro", "theme", "outro"):
            await command(f"!play {name}")
        await command(
            "!play ../../etc/passwd"
        )  # chat text is never a path: not in the library -> refused
        if not await run_for(10.0, until=lambda: player.now_playing == "intro"):
            raise RuntimeError("playback did not start")
        await command("!pause")
        paused = (
            player.session.player.state.value if player.session and player.session.player else "?"
        )
        await command("!resume")
        await command("!skip")  # intro -> theme
        if not await run_for(10.0, until=lambda: player.now_playing == "theme"):
            raise RuntimeError("skip did not move to the next track")
        await command("!queue")
        await run_for(
            10.0, until=lambda: player.now_playing is None and len(player.queue) == 0
        )  # theme + outro play out
        await command("!leave")
    finally:
        await bot.stop_polling()
    print(chr(10).join(world.transcript()))
    unknown_refused = any("Unknown track" in (m.content or "") for m in world.bot_messages())
    print(f"player state while paused: {paused}; path from chat refused: {unknown_refused}")
    ok = unknown_refused and paused.lower() == "paused"
    return 0 if ok else 1


if __name__ == "__main__":
    main_guard(main)
