# Run your bot on your own device (ngrok, no VPS)

Anarchy delivers webhooks to a **public https address**. Your laptop, home PC or phone has no public address,
so normally you would rent a server. With a **tunnel** you do not have to: [ngrok](https://ngrok.com) gives the
program running on your own device a public `https://...ngrok-free.app` address, and Anarchy talks to it there.

```text
 Anarchy  ──https──▶  ngrok (public URL)  ──tunnel──▶  YOUR device: anarchy-bot serve  ──▶  your bot code
```

The SDK does the plumbing: it starts a small local server, opens the tunnel, verifies every delivery
(HMAC signature, replay window, de-duplication), hands the events to your handlers and shows a live console.

!!! note "What this is not"
    The bot is online **only while the program runs**. Close the terminal, put the phone to sleep, lose the
    internet: the bot stops answering. For a bot that must always be on, use a server. This feature is for
    development, personal bots, demos and small communities.

## What you need (once)

| You need | Where to get it |
|---|---|
| **Bot token** | Anarchy app > your bot > *Settings > Developers* (rotate it there if you lost it) |
| **Webhook secret** | shown once when the bot was created; *Settings > Developers* lets you rotate it |
| **ngrok authtoken** | free account at <https://dashboard.ngrok.com/signup>, then <https://dashboard.ngrok.com/get-started/your-authtoken> |
| Python 3.11 or newer | <https://www.python.org/downloads/> (on Android: Termux, see below) |

The token, the webhook secret and the authtoken are **secrets**. The SDK reads them only from environment
variables (or a hidden prompt) and never prints them. It refuses them as command-line arguments, because
those end up in your shell history.

## Setup, step by step

### 1. Install

```bash
pip install "AnarchyBots[ngrok]"
```

This adds Starlette and uvicorn (the local server) and pyngrok (starts ngrok). If you bring your own public
URL and do not want ngrok, `pip install "AnarchyBots[serve]"` is enough.

### 2. Set the three secrets (same window you will run it in)

| Where you are | Command (replace `paste-here` with your value) |
|---|---|
| Windows PowerShell | `$env:ANARCHY_BOT_TOKEN = "paste-here"` |
| Windows cmd | `set ANARCHY_BOT_TOKEN=paste-here` |
| Linux, macOS, Android Termux | `export ANARCHY_BOT_TOKEN="paste-here"` |

Do the same for `ANARCHY_WEBHOOK_SECRET` and `NGROK_AUTHTOKEN`. They last only for that window. Prefer typing
them when asked? Add `--prompt-secrets` and the program asks for each missing one, with the typing hidden.

### 3. Start it

```bash
anarchy-bot serve --tunnel ngrok
```

Leave out `--tunnel` on a terminal and it **asks you** whether to use ngrok or your own public URL. If any
secret is missing it lists everything that is missing with where to get it and how to set it, then exits.

You will see the checklist and your public URL:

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

This guide is printed on every start and cannot be switched off, so the steps are always in front of you.
(The address above is an example; yours is different.)

### 4. Paste the URL into the Anarchy app

Open the bot's *Settings > Developers* in the Anarchy app, paste the URL **exactly** (including `/hook`) as
the webhook URL and save. Anarchy has no API for this step, and a bot is either on webhook delivery **or** on
polling: setting a webhook switches off polling for that bot.

### 5. Check it works

Type `test` in the console and press Enter. Anarchy sends a `ping` through the tunnel and the console shows:

```text
00:34:27  WEBHOOK <- POST /hook 200 accepted id=0cb1e29c (2 ms)
00:34:27  EVENT   handled ping
test OK: delivered (HTTP 200, 41 ms). Your setup works.
```

If something is off, the console says what and how to fix it (see [Troubleshooting](#troubleshooting)).

## The live console

Everything the bot does is shown as one line. Times are your device's local time.

| Tag | Meaning | Example |
|---|---|---|
| `WEBHOOK` | a delivery arrived from Anarchy | `<- POST /hook 200 accepted id=8e81973e (0 ms)` |
| `EVENT` | one of your handlers received an event | `handled message thread=48213 cmd=ping` |
| `API` | your bot called the Anarchy API | `-> POST /threads/:threadId/messages 200 (84 ms)` |
| `TUNNEL` | warnings from ngrok itself | `[tunnel warning] ...` |

A rejected delivery shows its reason (`401 rejected reason=bad_signature`), a retried API call shows
`- retrying in 2.0 s`. **Chat text is never printed** unless you start with `--show-content`.

### Turning logs on and off

Type these in the same window while it runs:

| Command | What it does |
|---|---|
| `logs off` / `logs on` | hide / show **all** log lines (setup messages and results always stay) |
| `logs api off` | hide one kind: `webhook`, `events` or `api` (`on` brings it back) |
| `logs` | show which logs are on |
| `status` | counters: webhooks accepted / duplicate / rejected, events, API calls, uptime |
| `url` | print the public URL and the setup steps again |
| `test` | send a ping through the tunnel (`POST /events/test`; limited by Anarchy to 2 in a row, then 1 per 30 s) |
| `help` | list the commands |
| `quit` | stop everything and close the tunnel (`Ctrl+C` does the same) |

Start with some logs off using `--logs` (`--logs api`, `--logs webhook,events`, `--logs none`).

## Useful options

| Option | Meaning |
|---|---|
| `--tunnel ngrok` / `--tunnel none` | use ngrok, or print the local address and use your own public https URL |
| `--port 9000` | local port (default `8080`; the program tells you if it is taken) |
| `--path /hook` | URL path of the endpoint |
| `--ngrok-domain my-bot.ngrok-free.app` | your own ngrok domain, so the URL is the same on every run |
| `--ngrok-region eu` | ngrok region (`us eu ap au sa jp in`) |
| `--ngrok-bin /path/to/ngrok` | use an ngrok you already installed instead of downloading one |
| `--token-env`, `--webhook-secret-env`, `--ngrok-token-env` | read a secret from a differently named variable |
| `--prompt-secrets` | ask (hidden) for missing secrets instead of reading variables |
| `--logs LIST`, `--show-content` | log kinds at start; show chat text in the log |
| `--auto-update` | on start, install a bug-fix release (0.3.0 to 0.3.1) and start again; bigger updates are only announced |

## In your own bot code

`anarchy-bot serve` runs a bot that only logs. To run **your** handlers behind the tunnel, use the same
engine from Python (see `examples/ngrok_webhook_bot.py`):

```python
import asyncio, os, sys
from AnarchyBots import AsyncAnarchyClient
from AnarchyBots.webhook.serve import ServeConsole, serve_webhook
from AnarchyBots.webhook.tunnel import NgrokTunnel

console = ServeConsole(
    secrets=[os.environ["ANARCHY_WEBHOOK_SECRET"], os.environ["NGROK_AUTHTOKEN"]]
)


async def main() -> None:
    async with AsyncAnarchyClient(
        os.environ["ANARCHY_BOT_TOKEN"], hooks=[console.transport_hooks]
    ) as bot:

        @bot.on("message")
        async def on_message(event):
            if event.command and event.command.name == "ping":
                await bot.send_message(
                    event.thread_id, "pong", idempotency_key=f"pong-{event.event_id}"
                )

        await serve_webhook(
            bot,
            secrets=[os.environ["ANARCHY_WEBHOOK_SECRET"]],
            tunnel=NgrokTunnel(authtoken=os.environ["NGROK_AUTHTOKEN"], on_log=console.tunnel_log),
            console=console,
            command_input=sys.stdin,  # lets you type `logs off`, `test`, `quit`
        )


asyncio.run(main())
```

`hooks=[console.transport_hooks]` is what makes API requests appear in the log; leave it out and only
webhooks and events are logged. Delivery is at-least-once, so keep handlers idempotent (as above).

## Using it on a phone

* **Android:** install [Termux](https://termux.dev), then `pkg install python`, `pip install "AnarchyBots[ngrok]"`
  and follow the steps above. Keep the screen/CPU awake (Termux notification > *Acquire wakelock*) and exempt
  Termux from battery optimisation, or Android will freeze the bot. If ngrok will not start on your phone,
  install an ngrok build that works there and pass its path with `--ngrok-bin`.
* **iPhone / iPad:** not practical: iOS does not let an app keep a server running in the background.
* A **laptop or home PC** is the most reliable choice: keep it awake and on the network.

!!! warning "Not tested on a phone"
    The SDK and its tunnel adapter are tested on Windows with a stand-in tunnel, and the tunnel code
    runs against a faked `pyngrok`. The Android route above follows how Termux and ngrok normally behave, but
    it has not been run on a real phone by the maintainers. Report what you find.

## The ngrok address and the free plan

* The first run **downloads the ngrok program** from ngrok (one time). To avoid that, install ngrok
  yourself and pass `--ngrok-bin`.
* Without `--ngrok-domain` the public address may **change on each run**; then paste the new URL into the
  Anarchy app again. ngrok's free plan includes a dev domain (see the *Domains* page of your ngrok
  dashboard); pass it with `--ngrok-domain` to keep one address.
* The free plan has limits (for example a monthly request/bandwidth allowance and one agent online at a time):
  see [ngrok's current limits](https://ngrok.com/docs/pricing-limits/free-plan-limits). A busy bot may hit them.
* You need an ngrok account; ngrok's terms apply to your use of their service.

## Security

* Only `POST {path}` (default `/hook`) and `GET /healthz` are served. Every delivery is verified
  (HMAC-SHA256 over timestamp and raw body, constant-time compare, freshness window, bot identity from the
  verified body, de-duplication, size limit) before anything is queued; forged requests get `401`.
* Anyone can find a public ngrok URL, so the signature check is the protection. Keep the webhook secret
  secret; if it leaks, rotate it in *Settings > Developers*.
* The local server listens on `127.0.0.1` only (a warning appears if you choose another address), so the
  tunnel program is the only thing that can reach it.
* Secrets are scrubbed from everything printed. The ngrok authtoken is also passed to the ngrok program
  (as pyngrok does), so other users of the **same computer** could see it in the process list.
* ngrok's local *inspector* (a web page on your own machine, address shown at start) records request
  bodies, including chat events. Do not share its screen.

## Troubleshooting

| What you see | Meaning and fix |
|---|---|
| `SETUP REQUIRED - these are missing` | the listed variables are not set in **this** window: set them (step 2) or add `--prompt-secrets` |
| `ngrok rejected the authtoken` (`ERR_NGROK_4018`) | wrong, revoked or mistyped authtoken: copy it again from <https://dashboard.ngrok.com/get-started/your-authtoken> |
| `ngrok allows only one running agent` (`ERR_NGROK_108`) | the free plan allows one ngrok agent online: stop the other one (maybe on another device) or end its session from the *Agents* page of your ngrok dashboard |
| `that ngrok domain is already online` (`ERR_NGROK_334`) | the same domain is used by another tunnel: stop it or use a different domain |
| `could not download or reach ngrok` | no internet, or a firewall blocks the download: check the connection or use `--ngrok-bin` |
| `port 8080 is already in use` | another program uses it: close it or run with `--port 8081` |
| `test` says `NOT sent to a URL` | the bot has no webhook URL saved yet: do step 4, then `test` again |
| `test FAILED: http_error` / `network` / `timeout` | Anarchy could not reach you, or you answered too slowly: is this program still running, is the pasted URL exactly the printed one, did the ngrok address change? |
| `401 rejected reason=bad_signature` | the webhook secret here differs from the one in the app: rotate it and set the new value |
| `401 rejected reason=stale_timestamp` | the device clock is wrong: turn on automatic date and time |
| nothing appears when someone writes to the bot | polling is on, not the webhook: save the URL in the app (step 4); check the bot is in that chat |
| `ModuleNotFoundError` / `MissingDependencyError` | install the extra: `pip install "AnarchyBots[ngrok]"` |

Run `anarchy-bot doctor` to see which optional parts are installed, and `anarchy-bot webhook-failures` for
deliveries Anarchy could not make in the last 24 hours.
