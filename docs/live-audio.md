# Community live rooms and audio

> **Community bots only.** Developer bots get `not_community_bot` (HTTP 403) from the live-room
> endpoints. Everything on this page is an **SDK convenience** layered over three documented endpoints:
> [`GET /live-rooms`][upstream], [`POST /live-rooms/:threadId/join`][upstream] and
> [`POST /live-rooms/:threadId/leave`][upstream]. The audio transport itself is
> [LiveKit](https://livekit.io/); Anarchy hands the bot a LiveKit *grant* and nothing else.

[upstream]: https://api.anarchyapps.org/developers/bots#comunidad

## What a bot can and cannot do in a room

| It can | It cannot (upstream rules the SDK also enforces by design) |
|---|---|
| Join up to **3 rooms** at once | Hear a room: the grant only lets it publish **a microphone**; it receives nobody's audio and sends no data. The SDK connects with `auto_subscribe=False` and exposes no recording or subscription API. |
| Publish one audio track per room | Rejoin a room **for 30 minutes** after the host or a co-host removes it |
| Receive that room's `room.*` events | Publish before Anarchy enables it (`room.ready`) |

Upstream is explicit that **you host and operate the bot and are responsible for holding the rights or
licences for whatever it plays**; Anarchy does not download, store or relay audio (see the
[terms](https://api.anarchyapps.org/tos), "Third-party bots"). The SDK ships **no music provider**.

## Installation

```bash
pip install "AnarchyBots[live]"        # adds LiveKit (module: livekit.rtc)
```

* The core REST client works **without** the extra. `import AnarchyBots.live` never imports LiveKit; only
  constructing `LiveKitAdapter` does, and a missing package raises `MissingDependencyError` with the exact
  command above *before any grant is requested*.
* **FFmpeg is optional and separate** (it is a program, not a Python package). It is only needed to decode
  anything other than 16-bit PCM WAV (MP3, FLAC, OGG, M4A ...) and to convert sample rate / channels.
  Install it with `winget install Gyan.FFmpeg` / `choco install ffmpeg` (Windows), `brew install ffmpeg`
  (macOS) or `apt install ffmpeg` (Debian/Ubuntu), or point `LiveConfig(ffmpeg_path=...)` at it.
* **Platforms.** LiveKit's Python SDK wraps a native (Rust) library distributed as prebuilt wheels. In this
  project `livekit` 1.3.0 was verified to resolve for CPython 3.12 and 3.14; check wheel availability for
  other interpreters and for musl-based images (Alpine) before relying on them, or use a Debian-based image.
  No sound card or audio server is needed: audio is generated in memory.

## The state machine

```
                       +-------------------------------------------------------------+
                       |  connection lost -> reconnect with a FRESH grant (bounded)  |
                       v                                                             |
DISCONNECTED --join--> JOINING --grant--> CONNECTING --connected--> WAITING_READY --room.ready--> READY <--> PLAYING
                          |                  |                          |                          |           |
                          +---- any failure --> FAILED                  |                          |           |
   any active state --room.kicked--> KICKED  (cooldown; rejoin refused)  |                          |           |
   any active state --room.end-----> ENDED                               +--------------------------+-----------+
   any active state --leave()------> LEAVING --> DISCONNECTED
```

| State | Meaning |
|---|---|
| `DISCONNECTED` | Not in the room. |
| `JOINING` | Requesting a grant (`POST .../join`). |
| `CONNECTING` | Connecting to LiveKit with the grant. |
| `WAITING_READY` | Connected but **unable to publish**; waiting for the documented `room.ready` event. No audio track exists yet. |
| `READY` | `room.ready` received and the audio track is published (`READY` always means an output exists). |
| `PLAYING` | A source is being played. |
| `LEAVING` | `leave()` in progress. |
| `KICKED` | Removed by the host. Rejoining is refused until the cooldown elapses. |
| `ENDED` | The room ended (`room.end`). No cooldown. |
| `FAILED` | A join or reconnect failed (the reason was raised/logged). A manual `join()` may retry. |

The transition table is explicit (`AnarchyBots.live.ALLOWED_TRANSITIONS`); anything else raises
`InvalidRoomTransitionError`. Listen with `session.add_state_listener(cb)`.

## Quick start

```python
import asyncio
from AnarchyBots import AsyncAnarchyClient
from AnarchyBots.events import EventDispatcher
from AnarchyBots.config import EventConfig
from AnarchyBots.live import LiveRoomManager


async def main() -> None:
    async with AsyncAnarchyClient(token=TOKEN) as client:
        me = await client.me()
        dispatcher = EventDispatcher(EventConfig(), bot_id=me.bot.bot_id)
        manager = LiveRoomManager(client.live, bot_id=me.bot.bot_id, bot_kind=me.bot.kind)
        manager.attach(dispatcher)  # routes room.* events to the right session

        # ... start your event poller / webhook receiver feeding `dispatcher` ...

        room = (await manager.list_rooms())[0]
        session = await manager.join(room.thread_id)  # returns once READY (after room.ready)
        playback = await session.play(session.file_source("welcome.wav"))
        await playback.wait()
        await manager.shutdown()  # leaves every room


asyncio.run(main())
```

The manager needs the `room.*` events. They arrive through the same polling or webhook pipeline as
every other event; register them with `manager.attach(dispatcher)` or call
`await manager.handle_event(event)` yourself. Without `room.ready` a join times out
(`RoomReadyTimeoutError` after `LiveConfig.ready_timeout`, 30 s) and the room is left again.

!!! note "Joining from inside a command handler"
    The dispatcher gives `room.*` events of a chat their own ordered lane, so a handler for a message of chat X may
    `await manager.join(thread_id)` directly: the `room.ready` that completes the join is handled concurrently instead of
    queueing behind the handler that waits for it. The handler occupies one `EventConfig.concurrency` slot while it waits
    (default 8; with `concurrency=1` the join would still wait for the timeout, so keep it at 2 or more).

## Grants

`POST .../join` returns `{url, token, identity}`, **valid for 60 seconds**. The SDK treats it as a
credential:

* its lifetime is measured on the monotonic clock from receipt and it is unusable `grant_safety_margin`
  (10 s) before expiry;
* it is **single-use** (`GrantLease.take` hands it out once; a second use or an expired grant raises
  `GrantExpiredError`);
* every reconnection asks the API for a **new** grant; an old one is never retried;
* the token is held in a `SecretStr`, revealed only to LiveKit, and never appears in `repr`, logs or errors;
* the **URL** from the answer is validated before the SDK dials it: it must be `wss://host[:port][/path]`
  (plain `ws://` only with `LiveKitAdapter(allow_insecure_ws=True)` for a local LiveKit server), with a host,
  no embedded credentials, no whitespace/control characters and at most 2048 characters
  (`RtcConnectionError` otherwise; the URL and token are never echoed).

## Readiness: nothing is published early

The bot joins unable to publish; Anarchy enables it within seconds and sends `room.ready`.
`LiveRoomSession` only calls `publish_audio` after it has accepted a `room.ready` for **this**
attempt:

* a `room.ready` seen before the connection attempt started is ignored (it cannot belong to it);
* a ready/kicked/end event older than the attempt (more than 30 s, `stale_event_tolerance`) is ignored;
* events for other rooms or other bots are ignored (`bot_id` and `thread_id` are both checked);
* once ready, publishing is retried up to 5 times, 0.5 s apart, because enabling can lag slightly.

Upstream drops `room.*` events beyond 20 in a row and then 1 per second (never `room.end`). A flood could in
theory drop `room.ready`; the join then fails with `RoomReadyTimeoutError` and can simply be retried.

## Being removed, and the room ending

`room.kicked` (or a `room_kicked` answer to a join) moves the session to `KICKED`, stops audio, disconnects,
makes a best-effort `POST .../leave` and starts the cooldown from the event's `retryAfter` (seconds; 1800 if
absent). Until it elapses `join()`/`rejoin()` raise `RejoinCooldownError` **without calling the API**, and no
automatic reconnection happens. The cooldown can only be *extended* by later events, never shortened (a
duplicate or spoofed `room.kicked` with a smaller value cannot unlock the room early).
`session.rejoin_available_in` tells how long is left.

`room.end` moves to `ENDED` (no cooldown); `rejoin()` works as soon as the room is live again.

## Connection loss

If LiveKit drops the connection the session leaves `READY`/`PLAYING` immediately, stops audio, releases the
old connection and reconnects with a **fresh grant**: up to `reconnect_attempts` (3) with exponential
back-off (1 s, 2 s, ... capped at 15 s; a `429` waits for its `Retry-After`). Bad credentials and other
non-transient errors fail at once; `room_kicked` and `room_not_found` end the loop in `KICKED` / `ENDED`.
Playback is **not** resumed automatically (watch the `READY` transition and start the next track).

## Audio

Every source yields **16-bit little-endian PCM** frames (`AudioFrame`) in the format of
`LiveConfig` (`sample_rate` 48 kHz, `channels` 1, `frame_ms` 20 by default). A source must match the
published track; a mismatch raises `AudioFormatError` and closes the source.

| Source | Use |
|---|---|
| `PCMSource(data, sample_rate=..)` | raw PCM in memory (bounded, 256 MiB) |
| `WavFileSource(path, ..)` | 16-bit PCM `.wav` that already matches; stdlib only, read off the event loop |
| `FFmpegSource(path, ..)` | any local audio file; FFmpeg converts format, rate and channels |
| `LocalFileSource(path, ..)` | picks WAV or FFmpeg automatically; `session.file_source(path)` builds one |
| `QueueSource(..)` | push PCM from your own decoder/TTS with back-pressure |
| `ToneSource`, `SilenceSource` | cues, keep-alives, tests |

`session.play(source)` replaces whatever is playing, returns a `Playback` (`await playback.wait()`), and
`session.pause()` / `resume()` / `stop_playback()` control it. For queues use `PlaybackQueue` +
`PlaylistRunner` (enqueue / skip / clear / loop `off|track|queue`, bounded size, callbacks). Each
`QueueItem` carries an `open()` callable that **you** supply: where audio comes from is entirely up to you.

### Safety of audio sources

* **Local files only.** URLs (`http:`, `file:`, `scheme://`...), UNC paths, Windows device names and
  alternate data streams are refused; the target must be a regular file (never a directory, FIFO or device).
  The SDK never downloads anything. Do **not** build items from a URL a chat member typed: map names to
  items from a list you control (the official music example does exactly that).
* Pass `base_dir=` whenever a file *name* comes from an untrusted party: the resolved path (symlinks
  followed) must stay inside it.
* File types are allow-listed (`.wav .mp3 .flac .ogg .oga .opus .m4a .aac .wma .webm .mka .aif .aiff
  .mp4`); playlist/manifest formats (`.m3u8`, `.ffconcat`, `.sdp`) are rejected. Because FFmpeg picks a
  demuxer by *content*, not by extension, `FFmpegSource` also refuses a file whose first block is a text
  manifest (`#EXTM3U`, `ffconcat`, SDP, PLS, XML/DASH, HTML) or plain multi-line text, even when it is named
  `track.mp3` (`AudioSourceError`, before FFmpeg starts). Current FFmpeg builds refuse such files themselves;
  this keeps the guarantee independent of the FFmpeg version you installed.
* FFmpeg runs with an **argument list** (no shell), `-nostdin`, `-protocol_whitelist file,pipe`, audio
  stream only, a per-frame stall timeout, bounded stderr, a scrubbed environment (no tokens/secrets) and is
  terminated then killed on close or cancellation. A file name that starts with `-` cannot become an option
  because the path passed to FFmpeg is always absolute.
* Residual risk: between validating a path and opening it, a local user who can swap files in your audio
  directory could substitute another file. Keep that directory private.

## Who may command the bot

The room events and button presses do not authorise anything. Decide who may issue music commands from
`message` events (`author.role`: 100 Agent, 101 leader, 102 curator; `None` for non-members) and **fail
closed**: a button press carries no role, so never make a privileged action depend on one.

## Testing without LiveKit

```python
from AnarchyBots.live import LiveRoomSession, MockLiveAPI, MockRtcAdapter

api = MockLiveAPI(bot_id=BOT_ID)  # hands out synthetic grants, scriptable failures
session = LiveRoomSession(BOT_ID, "48213", api, MockRtcAdapter, clock=FakeClock())
```

`MockRtcAdapter.calls` records the ordered adapter calls (assert that `"publish"` never precedes the
ready event), `simulate_disconnect()` triggers the reconnect path and `MockAudioSink` records frames.
Use `AnarchyBots.testing.clock.FakeClock` to make back-offs and cooldowns instantaneous.

## Errors

| Error | When |
|---|---|
| `CapabilityError` (`capability="live_rooms"`) | the bot is known not to be a community bot (raised before any request) |
| `RoomLimitError` | local cap (`max_rooms`, 3) reached; the server's `too_many_rooms` is also mapped |
| `RejoinCooldownError` | rejoin attempted inside the post-removal cooldown (`.remaining`) |
| `RoomReadyTimeoutError` | `room.ready` did not arrive in time |
| `RoomInterruptedError` | a kick/end/leave happened while joining |
| `RoomNotReadyError` | audio requested before `READY` |
| `GrantExpiredError` | a grant was expired or already used |
| `AudioFormatError` / `AudioSourceError` / `FFmpegError` / `FFmpegNotFoundError` | audio source problems |
| `InvalidRoomTransitionError` | a state-machine violation (a bug in the caller) |

All derive from `AnarchyBots.exceptions.LiveRoomError`.

## Known limits

* One audio track per room; no video publishing; no audio input (by design).
* Playback is not resumed after a reconnect.
* Redis-coordinated room caps across processes are not provided: the 3-room limit is enforced per bot
  inside one manager (and by the server across processes).
* Behaviour not specified upstream is recorded in [`known-limitations.md`](known-limitations.md).
