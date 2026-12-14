"""Community live bot: join a live room, wait for ``room.ready``, publish audio, handle kick and end.

Community bots (created by the community Agent in ACM > Community bot) can join the community's live voice
and video rooms and publish audio. Developer bots cannot: ``GET /live-rooms`` answers ``not_community_bot``.

What it shows (the documented flow, with the SDK's room state machine)
---------------------------------------------------------------------
1. Capability check first: ``(await bot.capabilities()).can_join_live_rooms`` / ``LiveRoomManager`` raises
   ``CapabilityError`` for a developer bot BEFORE any request is sent.
2. ``manager.join(room)``: ``POST /live-rooms/:id/join`` gives a LiveKit grant valid for **60 seconds**, so it
   is used at once and never reused (a reconnect asks for a fresh one). States: DISCONNECTED -> JOINING ->
   CONNECTING -> WAITING_READY -> READY. The bot joins unable to publish; Anarchy enables it within seconds
   and sends the ``room.ready`` event. The SDK publishes NOTHING before that event.
3. ``session.play(source)`` (state PLAYING while it plays).
4. ``room.kicked``: the host removed the bot; it cannot return for 30 minutes (``retryAfter``). The session
   becomes KICKED and refuses to rejoin during the cooldown (``RejoinCooldownError``): no hammering.
5. ``room.end``: the room ended -> ENDED. The bot is in at most 3 rooms at a time.

The SDK subscribes to nobody's microphone and records nothing (the grant itself only allows publishing a
microphone). You host and operate the bot and answer for what it plays (upstream: "Third-party bots" in the
terms): hold the rights to any audio you publish.

Run
---
    python examples/community_live_bot.py --demo        # fake API + a mock audio connection (no LiveKit needed)
    pip install "AnarchyBots[live]"
    ANARCHY_BOT_TOKEN=anb_... python examples/community_live_bot.py --room-id 48213 --yes

Real mode needs a COMMUNITY bot token, an explicit ``--room-id`` of a live room in a TEST community, and
``--yes`` because it plays a short 440 Hz test tone to everyone in that room.

Security notes: token only from the environment; the LiveKit grant is a secret (never logged, hidden from
``repr``); no external audio is fetched.
"""

from __future__ import annotations

import argparse

from _demo_support import DemoWorld, main_guard, open_async, parse_demo_args, run_for

from AnarchyBots import AsyncAnarchyClient
from AnarchyBots.config import LiveConfig
from AnarchyBots.exceptions import CapabilityError, MissingDependencyError
from AnarchyBots.live import (
    LiveRoomManager,
    MockRtcAdapter,
    RejoinCooldownError,
    RoomState,
    ToneSource,
)
from AnarchyBots.testing import FakeClock

TONE_HZ = 440.0


def _cli(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--room-id", help="thread id of the live room to join (real mode)")
    parser.add_argument(
        "--yes",
        action="store_true",
        help="real mode: confirm that a test tone is played in the room",
    )


async def join_and_play(
    bot: AsyncAnarchyClient,
    manager: LiveRoomManager,
    room_id: str,
    config: LiveConfig,
    *,
    seconds: float,
) -> None:
    session = await manager.join(
        room_id
    )  # returns once the room is READY (room.ready received, output up)
    print(f"joined room {room_id}: {session.state.value}")
    tone = ToneSource(
        TONE_HZ,
        seconds,
        sample_rate=config.sample_rate,
        channels=config.channels,
        frame_ms=config.frame_ms,
        amplitude=0.1,
    )
    playback = await session.play(tone)
    print(f"playing: {session.state.value}")
    await playback.wait()
    print(f"finished: {session.state.value}")


async def main(argv: list[str] | None = None) -> int:
    args = parse_demo_args(__doc__, argv=argv, extra=_cli)
    if not args.demo and not (args.room_id and args.yes):
        raise SystemExit(
            "error: real mode needs --room-id <live room thread id> and --yes (a test tone is played there). Or use --demo."
        )
    config = LiveConfig()
    extra = {"clock": FakeClock()} if args.demo else {}
    demo_kwargs = {"kind": "community"} if args.demo else None
    async with open_async(
        args,
        will=f"join live room {args.room_id} and play a short test tone",
        needs_thread=False,
        demo_kwargs=demo_kwargs,
        **extra,
    ) as session:
        bot, world = session.bot, session.demo
        caps = await bot.capabilities()
        print(
            f"bot kind: {caps.kind}; can join live rooms: {caps.can_join_live_rooms}; max rooms: {caps.max_live_rooms}"
        )
        if not caps.can_join_live_rooms:
            print("This is not a community bot: live rooms are unavailable (Community bot > ACM).")
            return 0 if args.demo else 1
        identity = await bot.me()
        adapter_factory = (
            MockRtcAdapter if args.demo else None
        )  # None -> the real LiveKit adapter ([live] extra)
        manager = LiveRoomManager(
            bot.live,
            config,
            bot_id=identity.bot.bot_id,
            bot_kind=caps.kind,
            adapter_factory=adapter_factory,
        )
        manager.attach(
            bot.dispatcher
        )  # routes room.ready / room.kicked / room.end to the right session
        await bot.start_polling(after="0" if args.demo else None)
        try:
            if world is None:
                await join_and_play(bot, manager, str(args.room_id), config, seconds=2.0)
                return 0
            return await _demo(bot, manager, world, config)
        except MissingDependencyError as exc:
            print(exc)  # e.g. LiveKit is not installed
            return 1
        finally:
            await manager.shutdown()  # leaves every room, idempotent
            await bot.stop_polling()


async def _demo(
    bot: AsyncAnarchyClient, manager: LiveRoomManager, world: DemoWorld, config: LiveConfig
) -> int:
    room = world.server.add_live_room(thread=world.thread)
    await join_and_play(bot, manager, room.thread_id, config, seconds=0.4)
    session = manager.get(room.thread_id)
    assert session is not None

    # The host removes the bot: room.kicked arrives and the 30-minute rejoin cooldown starts.
    world.server.kick_bot(world.bot, room)
    if not await run_for(10.0, until=lambda: session.state is RoomState.KICKED):
        raise RuntimeError("the kick was not observed")
    print(
        f"kicked: {session.state.value}; rejoin allowed in about {session.rejoin_available_in / 60:.0f} minutes"
    )
    cooldown_respected = False
    try:
        await manager.join(room.thread_id)
    except RejoinCooldownError as exc:
        cooldown_respected = True
        print(f"rejoin refused locally (no request sent): {type(exc).__name__}")

    # A second room ends while the bot is in it.
    room2 = world.server.add_live_room(ndc_id=12, title="Music 2")
    world.server.add_bot_to_thread(world.bot, world.server.thread(room2.thread_id))
    session2 = await manager.join(room2.thread_id)
    world.server.end_room(room2)
    # ENDED is a short-lived state (the session then leaves server-side and settles in DISCONNECTED),
    # so read the recorded transitions rather than polling the current state.
    if not await run_for(
        10.0, until=lambda: any(t.new is RoomState.ENDED for t in session2.history)
    ):
        raise RuntimeError("room.end was not observed")
    print("room ended; states seen: " + " > ".join(t.new.value for t in session2.history))

    # A developer bot is refused before any request.
    developer_manager = LiveRoomManager(
        bot.live, config, bot_id=session.bot_id, bot_kind="developer"
    )
    try:
        await developer_manager.join(room.thread_id)
    except CapabilityError as exc:
        print(f"developer bot refused locally: {type(exc).__name__}")
        return 0 if cooldown_respected else 1
    return 1


if __name__ == "__main__":
    main_guard(main)
