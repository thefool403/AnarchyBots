<div align="center">

<img src="https://raw.githubusercontent.com/thefool403/anarchybot/main/docs/assets/banner.svg" alt="Anarchy Bot SDK: Async-first, fully typed, secure by default" width="100%">

**Build Anarchy bots in Python, and run them on your own phone or laptop with a public ngrok URL. No VPS needed.**

[![CI](https://github.com/thefool403/anarchybot/actions/workflows/ci.yml/badge.svg)](https://github.com/thefool403/anarchybot/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/license-MIT-green.svg)](https://github.com/thefool403/anarchybot/blob/main/LICENSE)
[![Python 3.11 - 3.14](https://img.shields.io/badge/python-3.11%20%7C%203.12%20%7C%203.13%20%7C%203.14-blue.svg)](https://www.python.org/downloads/)
[![Typed: mypy and pyright strict](https://img.shields.io/badge/typed-mypy%20%26%20pyright%20strict-informational.svg)](https://github.com/thefool403/anarchybot/blob/main/pyproject.toml)

<a href="https://discord.gg/MMsv3MesK"><img src="https://raw.githubusercontent.com/thefool403/anarchybot/main/docs/assets/discord-card.svg" alt="Join our Discord community: ask questions, share what you build and follow every release. discord.gg/MMsv3MesK" width="100%"></a>

<img src="https://raw.githubusercontent.com/thefool403/anarchybot/main/docs/assets/info-cards.svg" alt="Async and sync clients, fully typed, polling or verified webhooks, and a public ngrok URL so a bot can run on your own device without a VPS" width="100%">


<a href="https://discord.gg/MMsv3MesK"><img alt="Join the Discord" src="https://img.shields.io/badge/Discord-Join%20us-5865F2?style=for-the-badge&logo=discord&logoColor=white"></a>
<a href="https://github.com/thefool403/anarchybot"><img alt="GitHub: thefool403/anarchybot" src="https://img.shields.io/badge/GitHub-anarchybot-181717?style=for-the-badge&logo=github&logoColor=white"></a>
<a href="https://github.com/thefool403/anarchybot/blob/main/docs/quickstart.md"><img alt="Read the documentation" src="https://img.shields.io/badge/Docs-read-0ea5e9?style=for-the-badge&logo=readthedocs&logoColor=white"></a>

[Install](#install) ·
[Quick start](#quick-start) ·
[Run on your own device (ngrok)](#run-your-bot-on-your-own-device-no-vps) ·
[Command line](#command-line-tool) ·
[Documentation](#documentation) ·
[Report a bug](https://github.com/thefool403/anarchybot/issues) ·
[Community](#community)

</div>

> **Unofficial.** This is a community-built Python SDK for the Anarchy Bot API v1. It is **not affiliated with, endorsed by or
> supported by Anarchy**. The official reference is <https://api.anarchyapps.org/developers/bots>; if it and this package
> ever disagree, the official documentation is right.

## Why this SDK

An asynchronous-first, fully typed SDK for building bots on [Anarchy](https://api.anarchyapps.org/developers/bots): messages
with buttons, photos and rich embeds, polling and webhooks, profile management and community live-room audio, with a rate
limiter, a retry/idempotency engine and test tooling included. It covers **every documented endpoint and event** of
`/bot-api/v1` (contract snapshot 2026-12-01, latest upstream changelog entry 2026-11-29).

| | |
|---|---|
| **Async and sync** | `AsyncAnarchyClient` and an equivalent `AnarchyClient`, no `asyncio.run` tricks |
| **Runs anywhere** | Python **3.11 - 3.14** on Windows, Linux and macOS; core dependencies are only `httpx` and `pydantic` v2 |
| **No server needed** | long polling needs no public URL, and `anarchy-bot serve --tunnel ngrok` gives a bot on your own device a public webhook URL |
| **Secure by default** | redacted tokens, verified webhooks, no redirects, chat text treated as untrusted input |
| **Reliable** | client-side rate limiter, safe retries with idempotency keys, one exception class per documented error cause |
| **Isolated** | one client per bot: credentials, connection pool, rate-limit state and cursor are never shared |
| **Tested** | strict `mypy` and `pyright`, over 98 % test coverage (95 % enforced in CI), and a full fake of the API (`FakeAnarchyServer`) for your own tests |

## Install

```bash
pip install AnarchyBots
```

The package is called **`AnarchyBots`** on PyPI, and in your code you import it as **`AnarchyBots`**:

```python
# doctest: nocheck
from AnarchyBots import AsyncAnarchyClient
```

### Updates and community

Every run of `anarchy-bot` in a terminal ends with the link to our Discord, and tells you when a newer version is on PyPI
(checked at most once a day, only in a terminal; turn it off with `ANARCHYBOTS_NO_UPDATE_CHECK=1`).

```bash
anarchy-bot update               # install the newest version (asks first; --yes to skip, --check to only look)
anarchy-bot serve --auto-update  # on start, install bug-fix releases (0.3.0 to 0.3.1) by itself, then restart
```

Automatic updates are off unless you ask for them, and they only install bug-fix releases. Bigger updates are announced and
never installed on their own, because they can change how your bot behaves.

> Want the newest unreleased code? Install it straight from GitHub:
> `pip install "git+https://github.com/thefool403/anarchybot.git"`.

Optional features are separate extras, so the core stays small. A missing extra never breaks `import AnarchyBots`.

| Extra | Install | For |
|---|---|---|
| **`ngrok`** | `pip install "AnarchyBots[ngrok]"` | **run a bot on your own device with a public URL** ([guide](#run-your-bot-on-your-own-device-no-vps)) |
| `serve` | `pip install "AnarchyBots[serve]"` | the local webhook server with live console, when you bring your own public URL |
| `webhook` / `fastapi` / `flask` | `pip install "AnarchyBots[webhook]"` | webhook receivers for Starlette, FastAPI or Flask |
| `redis` | `pip install "AnarchyBots[redis]"` | shared rate limits and storage for several workers |
| `media` | `pip install "AnarchyBots[media]"` | resize images before upload (Pillow) |
| `live` | `pip install "AnarchyBots[live]"` | community live-room audio |
| `observability` | `pip install "AnarchyBots[observability]"` | Prometheus and OpenTelemetry metrics |
| `cli`, `http2`, `socks` | `pip install "AnarchyBots[cli]"` | nicer terminal tables, HTTP/2, an approved SOCKS5 proxy |
| `all` | `pip install "AnarchyBots[all]"` | everything above |

See [Installation](https://github.com/thefool403/anarchybot/blob/main/docs/installation.md) for details.

## Quick start

Create a bot in the Anarchy app (**Settings › Developers**), keep its token in an environment variable (it is shown once), and
ask a community leader to add the bot to a public chat. `TOKEN` below is that token.

**Send a message** (async):

```python
# doctest: run
import asyncio

from AnarchyBots import AsyncAnarchyClient


async def main() -> None:
    async with AsyncAnarchyClient(token=TOKEN) as bot:
        identity = await bot.me()
        await bot.send_message(thread_id="48213", content="Hello from Python!")


asyncio.run(main())
```

The same with the **synchronous** client:

```python
# doctest: run
from AnarchyBots import AnarchyClient

with AnarchyClient(token=TOKEN) as bot:
    identity = bot.me()
    bot.send_message(thread_id="48213", content="Hello from Python!")
```

**Buttons and cards:**

```python
# doctest: run
import asyncio

from AnarchyBots import AsyncAnarchyClient, Button, Embed


async def main() -> None:
    async with AsyncAnarchyClient(token=TOKEN) as bot:
        embed = (
            Embed(title="Music player")
            .set_description("Currently playing")
            .add_field(name="Queue", value="3 tracks")
            .set_footer("Anarchy Music Bot")
        )
        await bot.send_message(
            thread_id="48213",
            embed=embed,
            buttons=[Button(id="pause", label="Pause"), Button(id="skip", label="Skip")],
        )


asyncio.run(main())
```

**React to events and commands** (long polling: no server, no public URL):

<!-- doctest-setup
server.say(thread, user, "!ping")
-->
```python
# doctest: run
import asyncio

from AnarchyBots import AsyncAnarchyClient


async def main() -> None:
    async with AsyncAnarchyClient(token=TOKEN) as bot:
        answered = asyncio.Event()

        @bot.on("message")
        async def on_message(event) -> None:
            print(event.message.content)

        @bot.command("ping")
        async def ping(ctx) -> None:
            await ctx.reply("Pong!")
            answered.set()

        # In a real bot: await bot.run_polling()   (runs until cancelled)
        poller = asyncio.create_task(bot.run_polling(after="0", wait=0))
        await asyncio.wait_for(answered.wait(), timeout=10)
        await bot.stop_polling()
        await poller


asyncio.run(main())
```

All the examples above are executed by this repository's test-suite against an in-process fake of the API
([`FakeAnarchyServer`](https://github.com/thefool403/anarchybot/blob/main/docs/testing.md)).

## Run your bot on your own device (no VPS)

Anarchy delivers webhooks to a **public https address**. A phone, laptop or home PC does not have one, so you would normally
rent a server. With a tunnel you do not have to: [ngrok](https://ngrok.com) gives the program on your own device a public
`https://...ngrok-free.app` URL, and this SDK does everything else: starts the local server, opens the tunnel, verifies every
delivery, runs your handlers, and shows a live console with the setup steps.

```text
 Anarchy  ──https──▶  ngrok public URL  ──secure tunnel──▶  YOUR device  ──▶  your bot code
                                                       (anarchy-bot serve)
```

> The bot is online **only while the program runs**. Close the window or let the phone sleep and it stops answering.
> Use it for development, personal bots, demos and small communities. A bot that must always be on belongs on a server.

### What you need

| You need | Where to get it |
|---|---|
| Bot token | Anarchy app › your bot › **Settings › Developers** |
| Webhook secret | shown once when the bot was created (**Settings › Developers** lets you rotate it) |
| ngrok authtoken | free account at [dashboard.ngrok.com/signup](https://dashboard.ngrok.com/signup), then [your authtoken](https://dashboard.ngrok.com/get-started/your-authtoken) |
| Python 3.11+ | [python.org](https://www.python.org/downloads/) (on Android use [Termux](https://termux.dev)) |

### Step 1: install

```bash
pip install "AnarchyBots[ngrok]"
```

### Step 2: set your three secrets

Secrets are read **only** from environment variables (or a hidden prompt) and are never printed. The program refuses them as
command-line arguments, because those end up in your shell history. Set them in the window you will run it in:

| Where you are | Command (replace `paste-here` with your value) |
|---|---|
| Windows PowerShell | `$env:ANARCHY_BOT_TOKEN = "paste-here"` |
| Windows cmd | `set ANARCHY_BOT_TOKEN=paste-here` |
| Linux, macOS, Android Termux | `export ANARCHY_BOT_TOKEN="paste-here"` |

Do the same for `ANARCHY_WEBHOOK_SECRET` and `NGROK_AUTHTOKEN`. Prefer to type them when asked? Add `--prompt-secrets` and the
program asks for every missing one, with the typing hidden.

### Step 3: start it

```bash
anarchy-bot serve --tunnel ngrok
```

Leave out `--tunnel` on a terminal and it asks whether you want ngrok or your own public URL. If any secret is missing it lists
**everything** that is missing, where to get it and how to set it, then exits. Otherwise you see the checklist and **your public
URL** (this is real output of the program; your address will differ):

```text
Starting ngrok (the first run downloads it; this can take a minute)...

================================================================
 Anarchy Bot SDK 0.3.2 - webhook server
================================================================
SETUP CHECKLIST
  [ok] Bot token and webhook secret loaded (never printed)
  [ok] Local server listening on http://127.0.0.1:8080/hook
  [ok] Public tunnel online (ngrok)

YOUR PUBLIC WEBHOOK URL (copy exactly):
  https://abcd-12-34.ngrok-free.app/hook

DO THESE STEPS NOW
  1. Open the Anarchy app > your bot > Settings > Developers > Webhook URL.
     Paste the URL above and save. (There is no API for this; it is done in the app.)
  2. The webhook secret in that screen must be the SAME one you gave this program.
  3. Type  test  below and press Enter: a ping goes through the tunnel to this device.
     You should see  <- POST /hook 200 accepted  and then  handled ping.
  4. Done. Keep this window open: the bot is online only while this program runs.
     If you restart it, check whether the URL changed; if it did, paste the new one.

Questions or ideas? Join our Discord: https://discord.gg/MMsv3MesK

Type  help  for commands (logs on/off, test, status, quit). Ctrl+C stops everything.
----------------------------------------------------------------
```

These steps are printed on every start and cannot be switched off.

### Step 4: paste the URL into the Anarchy app

Open the bot's **Settings › Developers**, paste the URL exactly (including `/hook`) as the **Webhook URL** and save. Anarchy has no
API for this step. A bot receives events by webhook **or** by polling, never both.

### Step 5: check it with `test`

Type `test` in the console. Anarchy sends a ping through the tunnel to your device:

```text
00:34:27  WEBHOOK <- POST /hook 200 accepted id=0cb1e29c (2 ms)
00:34:27  EVENT   handled ping
test OK: delivered (HTTP 200, 41 ms). Your setup works.
```

### The live console

Every webhook, handled event and API request is one line, with your device's local time. Chat text is **never** printed unless you
start with `--show-content`. Type these in the same window while the bot runs:

| Command | What it does |
|---|---|
| `logs off` / `logs on` | hide or show **all** log lines (setup messages and results always stay) |
| `logs api off` | hide one kind: `webhook`, `events` or `api` (`on` brings it back); `logs` shows what is on |
| `status` | counters: webhooks accepted / duplicate / rejected, events handled, API calls, uptime |
| `test` | send a ping through the tunnel (`POST /events/test`) |
| `url` | print the public URL and the setup steps again |
| `help` · `quit` | list the commands · stop everything and close the tunnel (`Ctrl+C` does the same) |

```text
00:34:27  WEBHOOK <- POST /hook 200 accepted id=8e81973e (0 ms)
00:34:27  API     -> POST /threads/:threadId/messages 200 (84 ms)
00:34:27  EVENT   handled message thread=48213 cmd=ping
```

Handy options: `--port 9000`, `--ngrok-domain my-bot.ngrok-free.app` (same URL on every run), `--ngrok-region eu`,
`--ngrok-bin /path/to/ngrok` (use an ngrok you already installed), `--logs api` (start with only some logs), `--show-content`.

### Use it in your own bot code

`anarchy-bot serve` only logs events. To run **your** handlers behind the tunnel, use the same engine from Python
(runnable demo: [`examples/ngrok_webhook_bot.py`](https://github.com/thefool403/anarchybot/blob/main/examples/ngrok_webhook_bot.py)):

```python
import asyncio
import os
import sys

from AnarchyBots import AsyncAnarchyClient
from AnarchyBots.webhook.serve import ServeConsole, serve_webhook
from AnarchyBots.webhook.tunnel import NgrokTunnel

SECRET = os.environ["ANARCHY_WEBHOOK_SECRET"]
NGROK = os.environ["NGROK_AUTHTOKEN"]
console = ServeConsole(secrets=[SECRET, NGROK])  # the live console; scrubs secrets from every line


async def main() -> None:
    # hooks=[...] makes your API requests show up in the console log
    async with AsyncAnarchyClient(
        os.environ["ANARCHY_BOT_TOKEN"], hooks=[console.transport_hooks]
    ) as bot:

        @bot.on("message")
        async def on_message(event) -> None:
            if event.command and event.command.name == "ping":
                await bot.send_message(
                    event.thread_id, "pong", idempotency_key=f"pong-{event.event_id}"
                )

        await serve_webhook(
            bot,
            secrets=[SECRET],
            tunnel=NgrokTunnel(authtoken=NGROK, on_log=console.tunnel_log),
            console=console,
            command_input=sys.stdin,  # lets you type `logs off`, `test`, `quit`
        )


asyncio.run(main())
```

Delivery is at-least-once, so keep handlers idempotent (the `idempotency_key` above does that).

<details>
<summary><b>Phones, the free plan and security notes</b></summary>

- **Android:** install Termux, `pkg install python`, then follow the steps above. Keep the device awake (Termux notification ›
  *Acquire wakelock*) and exempt Termux from battery optimisation. This route is **untested** on a real phone by the maintainers.
  iPhone and iPad are not practical: iOS does not keep a server running in the background.
- **ngrok free plan:** the first run downloads the ngrok program (pass `--ngrok-bin` to use your own). Without `--ngrok-domain`
  the public address can change on each run; then paste the new one into the app. The free plan has monthly limits and one
  agent online at a time: see [ngrok's limits](https://ngrok.com/docs/pricing-limits/free-plan-limits).
- **Security:** only `POST /hook` and `GET /healthz` are served, on `127.0.0.1`. Every delivery is verified (HMAC-SHA256, replay
  window, de-duplication, size limit) before it is queued, so a forged request gets `401`. Keep the webhook secret secret and
  do not share ngrok's local inspector page: it shows request bodies.

</details>

Full guide with troubleshooting for every message:
**[Run on your own device (ngrok)](https://github.com/thefool403/anarchybot/blob/main/docs/ngrok.md)**.

## Command-line tool

`anarchy-bot` (also `python -m AnarchyBots`) is a developer CLI. It reads the token from `ANARCHY_BOT_TOKEN`, never from arguments,
never prints secrets, hides chat text by default, and never sends chat messages.

| Command | What it does |
|---|---|
| `anarchy-bot serve --tunnel ngrok` | run the webhook on this device with a public URL and a live console |
| `anarchy-bot update` | check PyPI for a newer version and install it |
| `anarchy-bot doctor` | offline checks, then one read-only `GET /me` |
| `anarchy-bot me` · `threads` · `capabilities` | show the bot, its chats and what it may do |
| `anarchy-bot events --follow` | read events by polling |
| `anarchy-bot webhook-test --yes` | send a ping (`POST /events/test`) and report how the delivery went |
| `anarchy-bot webhook-failures` | deliveries that failed in the last 24 hours |
| `anarchy-bot validate-config FILE` | check a TOML/JSON configuration file offline |

See the [CLI reference](https://github.com/thefool403/anarchybot/blob/main/docs/cli.md).

## What is in the box

| Area | What you get |
|---|---|
| **REST** | every documented operation, async and sync: `GET/PATCH /me`, `PUT /me/icon`, `PUT /me/cover`, `POST /me/gallery`, `POST /media`, `GET /threads/:id`, messages (send, read, edit, delete), `GET /events`, `POST /events/test`, `GET /webhook/failures`, and the live-room routes. Namespaces `bot.profile`, `bot.messages`, `bot.threads`, `bot.media`, `bot.events`, `bot.webhooks`, `bot.live` ([API coverage](https://github.com/thefool403/anarchybot/blob/main/docs/api-coverage.md)) |
| **Reliability** | client-side rate limiter from the upstream rule table (per bot, per chat, shared per address) with an optional Redis backend; retry engine with backoff and jitter that only retries what is safe; one idempotency key per logical send; `DeliveryUncertainError` instead of guessing; optional circuit breaker |
| **Events** | typed events for all 13 upstream types plus a forward-compatible `UnknownEvent`; polling with persisted cursor, recovery, `missed` reporting and de-duplication; a dispatcher with filters, bounded queues, per-chat ordering and graceful shutdown |
| **Webhooks** | secure verification and a receiver (replay protection, durable-queue acknowledgement, secret rotation, multi-bot routing, Starlette / FastAPI / Flask adapters), plus `anarchy-bot serve` for your own device |
| **Building blocks** | command framework (aliases, groups, typed arguments, cooldowns, role permissions, button routing) and middleware; validated, immutable `Button` / `Embed` builders; secure media pipeline (signature sniffing, size checks, optional Pillow resizing, a guard that never forwards arbitrary URLs) |
| **Live rooms** | state machine, LiveKit connection, local-file / PCM / FFmpeg audio sources (`[live]` extra; no music provider included) |
| **Operations** | multi-bot manager, opt-in logging, Prometheus and OpenTelemetry metrics with bounded label cardinality |
| **Testing** | `AnarchyBots.testing`: `FakeAnarchyServer`, `FakeClock`, webhook signing helpers |

**Not included, on purpose:** SaaS billing, websites, AI providers or databases; private or undocumented endpoints; any way around
rate limits; automatic proxy rotation; recording or listening to room audio; a music provider; native slash commands (Anarchy
has none: the optional `/` parsing in the command framework is application-level text parsing).

See [native vs SDK features](https://github.com/thefool403/anarchybot/blob/main/docs/native-vs-sdk.md) for exactly which behaviour belongs to Anarchy and which to this package, and
[known limitations](https://github.com/thefool403/anarchybot/blob/main/docs/known-limitations.md) for the places where the upstream documentation is silent or ambiguous.

## Security in one paragraph

The token is a password: it is held in a redacting `SecretToken`, never put in a URL, never logged, never sent to another host
(redirects are disabled), and never read from the environment unless you ask. Webhooks are verified against the **raw** body with
HMAC-SHA256, a constant-time comparison and a freshness window, and de-duplicated on the verified `eventId`. Chat text is
untrusted input: the SDK never fetches a URL a person typed, and `author.role` is the only identity signal (a button press has none,
so privileged buttons fail closed). Read [Security](https://github.com/thefool403/anarchybot/blob/main/docs/security.md) before going to production, and report vulnerabilities privately as described in
[SECURITY.md](https://github.com/thefool403/anarchybot/blob/main/SECURITY.md).

## Documentation

| Getting started | Building a bot | Operating |
|---|---|---|
| [Quick start](https://github.com/thefool403/anarchybot/blob/main/docs/quickstart.md) | [Events and polling](https://github.com/thefool403/anarchybot/blob/main/docs/events.md) | [Docker](https://github.com/thefool403/anarchybot/blob/main/docs/docker.md) |
| [Authentication](https://github.com/thefool403/anarchybot/blob/main/docs/authentication.md) | [Webhooks](https://github.com/thefool403/anarchybot/blob/main/docs/webhooks.md) | [Logging and metrics](https://github.com/thefool403/anarchybot/blob/main/docs/logging-and-metrics.md) |
| [Configuration](https://github.com/thefool403/anarchybot/blob/main/docs/configuration.md) | [**Run on your own device (ngrok)**](https://github.com/thefool403/anarchybot/blob/main/docs/ngrok.md) | [Security](https://github.com/thefool403/anarchybot/blob/main/docs/security.md) |
| [REST API](https://github.com/thefool403/anarchybot/blob/main/docs/rest-api.md) | [Commands](https://github.com/thefool403/anarchybot/blob/main/docs/commands.md) | [Command-line tool](https://github.com/thefool403/anarchybot/blob/main/docs/cli.md) |
| [Errors](https://github.com/thefool403/anarchybot/blob/main/docs/errors.md) | [Buttons and embeds](https://github.com/thefool403/anarchybot/blob/main/docs/buttons-and-embeds.md) | [Troubleshooting](https://github.com/thefool403/anarchybot/blob/main/docs/troubleshooting.md) |
| [Rate limiting](https://github.com/thefool403/anarchybot/blob/main/docs/rate-limiting.md) | [Images](https://github.com/thefool403/anarchybot/blob/main/docs/media.md) · [Profile](https://github.com/thefool403/anarchybot/blob/main/docs/profile.md) | [Testing your bot](https://github.com/thefool403/anarchybot/blob/main/docs/testing.md) |
| [Retry and idempotency](https://github.com/thefool403/anarchybot/blob/main/docs/retry-and-idempotency.md) | [Live audio](https://github.com/thefool403/anarchybot/blob/main/docs/live-audio.md) | [Migration](https://github.com/thefool403/anarchybot/blob/main/docs/migration.md) |

Build the documentation site locally with `uv sync --group docs && uv run mkdocs serve`.

## Development

```bash
uv sync --group dev
uv run pytest                     # unit, contract, integration, security
uv run ruff check . && uv run mypy && uv run pyright
```

## Community

- Discord: <https://discord.gg/MMsv3MesK>
- GitHub: <https://github.com/thefool403/anarchybot> (issues and pull requests welcome)
- Maintainer: [@thefool403](https://github.com/thefool403)

## License

MIT, see [LICENSE](https://github.com/thefool403/anarchybot/blob/main/LICENSE). *Anarchy* and its API belong to their owners; this project is independent and not affiliated with them.
