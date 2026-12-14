# Examples

Complete, runnable programs for `anarchy-bot-sdk` (the **unofficial** SDK for the Anarchy Bot API v1).
Every example runs with **zero setup** in `--demo` mode: an in-process fake Anarchy server with synthetic
credentials plays the API, the example runs for a few seconds and exits `0`. Nothing leaves your machine.

```bash
pip install anarchy-bot-sdk          # core; extras are listed per example below
python examples/polling_echo_bot.py --demo
```

## Demo mode vs real mode

| | `--demo` | real mode (no flag) |
|---|---|---|
| API | in-process `FakeAnarchyServer` | the real `https://api.anarchyapps.org/bot-api/v1` |
| Credentials | synthetic, generated per run | `ANARCHY_BOT_TOKEN` environment variable |
| Chat | a scripted demo chat | **explicit** `--thread-id` (or `ANARCHY_THREAD_ID`) |
| Messages sent | into the fake chat | only into that chat, after printing what the example will do |

Rules every example follows: the token is **never** a command-line argument (it would land in shell history)
and is never printed; examples that post require an explicit chat id; use a **test bot in a test community**.
The SDK itself never reads the environment - only these example scripts do, explicitly.

## Index

| Example | Shows | Extras |
|---|---|---|
| `basic_sync_bot.py` | blocking `AnarchyClient`: identity, capabilities, send / read / edit / delete | - |
| `basic_async_bot.py` | `AsyncAnarchyClient`, concurrent reads, `Embed` + `Button` builders | - |
| `polling_echo_bot.py` | `@bot.on` handlers, long polling, idempotent replies, one-shot buttons | - |
| `webhook_echo_bot.py` | Starlette app: raw-body verification, durable enqueue, 2xx fast; self-test with forged / stale / duplicate deliveries | `webhook` (+ `uvicorn` for real mode) |
| `ngrok_webhook_bot.py` | run the webhook on your own phone/laptop with a public ngrok URL (no VPS): setup steps, live console with log toggles | `ngrok` (demo: `serve`) |
| `multi_bot_polling.py` | `MultiBotManager`: several bots in one process, shared quota, failure isolation | - |
| `multi_bot_webhook/` | one ASGI app, one unique route per bot, per-bot secrets, SaaS-style resolver and rotation | `webhook` |
| `command_bot.py` | `@bot.command`: groups, aliases, typed and quoted arguments, cooldowns, staff-only, help | - |
| `interactive_buttons.py` | button routing, one-shot / owner-only buttons, edit-window fallback | - |
| `poll_bot.py` | one vote per person, closing a poll by removing buttons, results embed | - |
| `embed_bot.py` | rich embeds, image upload, photo messages | `media` (optional) |
| `image_upload_bot.py` | every upload source, local validation, optional Pillow resizing, no URL fetching | `media` (optional) |
| `profile_manager.py` | profile, picture, cover, gallery; quota-aware | - |
| `moderation_assistant.py` | warnings + staff notifications using only what the API allows (no fake moderation endpoints) | - |
| `community_live_bot.py` | community bots: join a live room, wait for `room.ready`, publish audio, kick / end handling | `live` |
| `local_audio_player.py` | chat-controlled playlist of local audio files in a live room | `live` (+ FFmpeg for non-WAV) |
| `redis_rate_limits.py` | rate limits shared by several workers through Redis | `redis` |
| `graceful_shutdown.py` | SIGTERM / SIGINT: stop polling, drain in-flight handlers, cancel tasks, close clients | - |
| `isolated_docker_worker/` | one bot per container: Docker secrets, SQLite cursor volume, health check, exit codes | - |
| `testing_custom_bot.py` | unit-testing your own bot with `FakeAnarchyServer` + `FakeClock` | - |

`_demo_support.py` is the small helper the examples share (argument parsing, the demo world, the token reader).
It is not part of the SDK; copy what you need.

## Real-mode checklist

1. Create a bot in the app (*Settings > Developers*), keep the token and webhook secret out of the repo.
2. Create a **test community** and a public test chat; add the bot to it (leader action in the app).
3. `export ANARCHY_BOT_TOKEN=...` (PowerShell: `$env:ANARCHY_BOT_TOKEN = "..."`).
4. Run the example with `--thread-id <that chat>`.
5. A polling bot must have **no webhook**; a webhook bot must have one. The API cannot switch modes:
   use the app/portal.

See the guides in `docs/` (`events.md`, `webhooks.md`, `commands.md`, `live-audio.md`, `multi-bot.md`,
`distributed-workers.md`, `testing.md`) for the concepts behind each example.
