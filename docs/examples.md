# Examples

The `examples/` directory of the repository holds complete, runnable programs. Every example runs with
**zero setup** in `--demo` mode: an in-process fake Anarchy server (`AnarchyBot.testing.FakeAnarchyServer`)
with synthetic credentials plays the API, the example runs for a few seconds and exits `0`. Nothing leaves
your machine.

```bash
pip install anarchy-bot-sdk
python examples/polling_echo_bot.py --demo
```

!!! note "Unofficial SDK"
    `anarchy-bot-sdk` is not affiliated with or endorsed by Anarchy. The examples use only documented API
    behaviour; where the SDK adds something on top (retries, rate limiting, command parsing ...) the example
    says so. See [native vs SDK features](native-vs-sdk.md).

## Demo mode and real mode

| | `--demo` | real mode (no flag) |
|---|---|---|
| API | in-process `FakeAnarchyServer` | the real `https://api.anarchyapps.org/bot-api/v1` |
| Credentials | synthetic, generated per run | the `ANARCHY_BOT_TOKEN` environment variable |
| Chat | a scripted demo chat | an **explicit** `--thread-id` (or `ANARCHY_THREAD_ID`) |
| Messages | posted into the fake chat | posted only into that chat, after the example prints what it will do |

* The token is **never** a command-line argument (it would end up in shell history and process lists) and is
  never printed.
* Examples that post refuse to run in real mode without an explicit chat id. Use a **test bot** in a **test
  community**.
* The SDK itself never reads environment variables; only the example scripts do, explicitly.

## Index

| Example | What it shows | Extras |
|---|---|---|
| `basic_sync_bot.py` | the blocking `AnarchyClient`: identity, capabilities, send, read back, edit, delete | none |
| `basic_async_bot.py` | `AsyncAnarchyClient`, concurrent reads, the `Embed` and `Button` builders | none |
| `polling_echo_bot.py` | `@bot.on` handlers, long polling, idempotent replies derived from the event id, one-shot buttons | none |
| `ngrok_webhook_bot.py` | the webhook on your own phone/laptop through an ngrok URL (no VPS): setup steps, live console, log toggles; `--demo` uses a stand-in tunnel | `ngrok` (demo: `serve`) |
| `webhook_echo_bot.py` | a Starlette app: raw-body verification, durable enqueue, fast 2xx; a self-test with forged, stale and duplicate deliveries | `webhook` (+ `uvicorn` in real mode) |
| `multi_bot_polling.py` | `MultiBotManager`: several bots in one process, a shared address quota, failure isolation | none |
| `multi_bot_webhook/` | one ASGI app with a unique route per bot, per-bot secrets, a SaaS-style resolver and secret rotation | `webhook` |
| `command_bot.py` | `@bot.command`: groups, aliases, typed and quoted arguments, cooldowns, a staff-only command, help | none |
| `interactive_buttons.py` | button routing, one-shot and owner-only buttons, the edit-window fallback | none |
| `poll_bot.py` | one vote per person, closing a poll by removing its buttons, a results embed | none |
| `embed_bot.py` | rich embeds, an uploaded image, a photo message | `media` (optional) |
| `image_upload_bot.py` | every upload source, local validation, optional Pillow resizing, no URL fetching | `media` (optional) |
| `profile_manager.py` | profile, picture, cover and gallery management, quota-aware | none |
| `moderation_assistant.py` | warnings and staff notifications using only what the API allows (no fake moderation endpoints) | none |
| `community_live_bot.py` | a community bot joins a live room, waits for `room.ready`, publishes audio, handles kick and end | `live` |
| `local_audio_player.py` | a chat-controlled playlist of local audio files in a live room | `live` (+ FFmpeg for non-WAV files) |
| `redis_rate_limits.py` | rate limits shared by several workers through Redis | `redis` |
| `graceful_shutdown.py` | SIGTERM / SIGINT: stop polling, drain in-flight handlers, cancel tasks, close clients | none |
| `isolated_docker_worker/` | one bot per container: Docker secrets, a SQLite cursor volume, a health check, exit codes | none |
| `testing_custom_bot.py` | unit-testing your own bot with `FakeAnarchyServer` and `FakeClock` | none |

`examples/_demo_support.py` is the small helper the examples share (argument parsing, the demo world, the
token reader). It is not part of the SDK; copy what you need.

## Real-mode checklist

1. Create a bot in the app (*Settings > Developers*). Keep the token and the webhook secret out of the
   repository.
2. Create a **test community** with a public test chat and add the bot to it (a leader action in the app).
3. Export the token: `export ANARCHY_BOT_TOKEN=...` (PowerShell: `$env:ANARCHY_BOT_TOKEN = "..."`).
4. Run the example with `--thread-id <that chat>`.
5. A polling bot must have **no webhook**; a webhook bot must have one. The API cannot switch modes: use the
   app or portal.

## Where to read next

[Events and polling](events.md) · [Webhooks](webhooks.md) · [Commands](commands.md) ·
[Live audio](live-audio.md) · [Testing your bot](testing.md) · [Security](security.md)
