# Command-line interface

`anarchy-bot` is a small, **read-only-by-default** developer tool for checking that your bot, token, chats,
event delivery and configuration are healthy. It is part of the **unofficial** `AnarchyBots`; the official
API reference is <https://api.anarchyapps.org/developers/bots>.

```bash
pip install AnarchyBots            # the CLI works with the core install
pip install "AnarchyBots[cli]"     # optional: nicer tables on a colour terminal (adds `rich`)

anarchy-bot --version
python -m AnarchyBots --version        # same program
```

The CLI is built on the standard library (`argparse`); `rich` is only used for table rendering when it is
installed **and** stdout is a colour-capable terminal. Everywhere else the output is plain, aligned text.

## Design rules (what the CLI will and will not do)

| Rule | Details |
|------|---------|
| **Never sends chat messages** | There is no `send`/`edit`/`delete`/`join` command. Diagnostics cannot post into a production community. |
| **Commands with an external effect** | `webhook-test` calls `POST /events/test`. It says what will happen first and needs `--yes` (or an interactive `y`). `serve` starts a local server and, with `--tunnel ngrok`, a public tunnel; it sends nothing itself, and its console `test` command sends the same ping when you type it. |
| **No secrets on the command line** | The parser defines no `--token`/`--secret`/`--password`/`--api-key` option. If you pass one anyway the CLI refuses **before** parsing, and never echoes the value. |
| **Secrets never printed** | The token, webhook secrets/signatures, LiveKit-style grants and proxy credentials are scrubbed from every line of stdout and stderr, including errors and `--debug` tracebacks. |
| **Untrusted text is neutralised** | Chat text, nicknames, titles, command names and ids come from other people. Control characters and bidirectional overrides are shown as visible escapes (`\x1b`, `\u202e`), so a hostile message cannot drive your terminal. |
| **Chat content hidden by default** | `events` shows event metadata only. `--show-content` also shows message text and nicknames. |
| **Webhook URLs are masked** | Only `scheme://host` is shown (`https://hooks.example.org/...`): a webhook route may contain a secret path token. |
| **No implicit network redirection** | The CLI never reads `ANARCHY_API` (or any variable that could point your token at another server). A different origin needs `--base-url` **and** `--admin-approved-network`. |

## Authentication

The token comes from an environment variable or a hidden prompt, nothing else.

bash / zsh:

```bash
export ANARCHY_BOT_TOKEN="anb_..."      # shown once when the bot was created
anarchy-bot me
```

PowerShell:

```powershell
$env:ANARCHY_BOT_TOKEN = "anb_..."
anarchy-bot me
```

* `--token-env NAME` reads another variable (useful when one machine runs several bots:
  `anarchy-bot --token-env DJ_BOT_TOKEN me`). `NAME` must look like an environment variable name.
* `--prompt-token` asks for the token with hidden input. It needs an interactive terminal (stdin must be a TTY)
  and takes precedence over the environment.
* A missing token is a usage error (exit status 2). A token with whitespace or control characters is rejected
  (exit status 1) and is never echoed.

Why no `--token`? Command-line arguments end up in shell history, process listings (`ps`, Task Manager) and CI
logs. Use your secret store to inject the environment variable (Docker/Kubernetes secrets, CI secret variables).

## Global options

They are accepted **before or after** the sub-command (`anarchy-bot --json me` equals `anarchy-bot me --json`).

| Option | Meaning |
|--------|---------|
| `--json` | Machine-readable JSON on stdout (ASCII-only, indented; `events --follow` prints JSON Lines). Errors go to stderr (as one JSON object). |
| `--no-color` | Never use colour or `rich` tables (also honoured: the `NO_COLOR` environment variable). |
| `--debug` | On errors, also print a **redacted** traceback to stderr. |
| `--config FILE` | A `.toml` or `.json` file with [`ClientConfig`](configuration.md) settings (see below). |
| `--timeout SECONDS` | Total time budget for each API call, retries included (default from the config: 120 s). For long polling it is raised automatically so it never cuts a legitimate `--wait`. |
| `--token-env NAME` | Environment variable that holds the token (default `ANARCHY_BOT_TOKEN`). |
| `--prompt-token` | Ask for the token on a terminal (hidden input). |
| `--base-url URL` | A different API origin (e.g. a local mock server). Requires `--admin-approved-network`. |
| `--admin-approved-network` | You, the administrator, approve the custom network settings (`--base-url`, or settings in `--config`). |
| `--allow-insecure-http` | Allow plain `http://` for `--base-url` (local mock servers only). Requires `--base-url`. |

`--version` and `--help` are top-level only.

## Exit status

| Status | Meaning |
|--------|---------|
| `0` | Success (for `doctor`: no check failed; for `webhook-test`: the delivery succeeded; for `serve`: stopped normally). |
| `1` | Failure: API/network/configuration problem, a failed diagnostic, an invalid configuration file, a malformed token. |
| `2` | Usage error: bad or unsafe arguments, missing token (or, for `serve`, a missing webhook secret / ngrok authtoken), `webhook-test` without confirmation, a secret passed on the command line. |
| `130` | Interrupted with Ctrl-C. (`events --follow` treats Ctrl-C as its normal end and exits `0`.) |

## Commands

### `me`

`GET /me` (rule `bot-read`: burst 10, then 1 per second; do not call it in a loop): the bot, its kind, events
mode, command prefix, number of chats and webhook health.

```text
$ anarchy-bot me
Bot                 DJ
Bot id              6f1c2b9e-3d4a-4e5f-8a7b-1c2d3e4f5a6b
Kind                developer
Events mode         polling
Command prefix      !
Status text         -
Reads all messages  False
Created             2026-11-11T12:00:00Z
Chats               1
Webhook             none (events by polling)
```

`--json` prints the whole `GET /me` object (the webhook URL is masked).

### `threads`

The chats the bot is in (`threadList` of `GET /me`, at most 200): thread id, community id, title, when the bot
was added.

### `capabilities`

What this bot may do, derived from `GET /me`: developer vs community, whether it may use live rooms (community
bots only, up to 3 rooms), whether it receives every chat message or only commands/mentions/replies, and whether
polling is possible (`can_poll_events` is `False` while a webhook is set). Advisory only: the server decides.

### `events`

Reads events by polling (`GET /events`, rule `bot-events`). Polling and webhooks are **exclusive**: a bot with a
webhook gets `409 webhook_mode`, which the CLI explains.

```bash
anarchy-bot events                          # starts at the newest event; the first call only wakes the queue
anarchy-bot events --after 0                # everything the queue kept (24 h, up to 1000 events)
anarchy-bot events --after 17 --types message,interaction --limit 20
anarchy-bot events --after 0 --json         # {"events": [...], "cursor": "17", "missed": false}
anarchy-bot events --follow                 # long-poll until Ctrl-C (JSON Lines with --json)
anarchy-bot events --follow --count 5       # ... or stop after 5 events
```

| Option | Meaning |
|--------|---------|
| `--after CURSOR` | Continue after this cursor. `0` = everything kept. Omitted = start at the newest. A cursor ahead of the queue is rejected by the server (`invalid_cursor`). |
| `--types a,b` | Only these event types. |
| `--limit N` | Events per page, 1 to 100 (server default 50). |
| `--wait SECONDS` | Long-poll time, 0 to 25. Default 0 for a single page, 25 with `--follow`. |
| `--follow` | Keep polling; a pause of 1 to 2 s is inserted whenever the server answers an empty long poll immediately (never a tight loop); transient errors back off and retry; `invalid_token`/`webhook_mode` end the command. |
| `--count N` | With `--follow`: stop after N events. |
| `--show-content` | Also show message text and nicknames. |

`--follow` does **not** persist the cursor: it is an inspection tool, not a bot runtime. Chat text and nicknames
are hidden unless `--show-content` is given, in both text and JSON output; event types this SDK does not know
(the API only grows) are shown by their ids and type only. If `missed: true` comes back, events expired or were
dropped before you read them; the CLI says so on stderr.

### `webhook-test`

`POST /events/test` (rule `bot-test`: 2 in a row, then 1 per 30 s, 20 per hour) sends a `ping` event to your
bot and reports how the delivery went. With a webhook, **your server receives a real request**; without one the
ping is left in your polling queue (see it with `events --after 0`).

It needs consent: pass `--yes`, or run it on a terminal and answer `y`. Piped input does not count as consent.

```text
$ anarchy-bot webhook-test --yes
Ping event id  0cb1e29c-658c-4a14-95e6-0af593bd04cf
Delivered via  queue
Result         OK
...
```

Exit status is `1` when the delivery failed, with a hint per reason: `http_error` (your server answered an error
status), `timeout` (more than 5 s), `network`, `busy` (4 deliveries already in flight), `url_rejected`.

### `serve`

Runs the webhook **on this device** with a live console, so a laptop or phone can host a bot without a VPS.
With `--tunnel ngrok` it also opens an ngrok tunnel and prints the public URL to paste into the Anarchy app.
Without `--tunnel` on a terminal it asks which you want. The full guide, with every step, is
[Run on your own device (ngrok)](ngrok.md).

```bash
pip install "AnarchyBots[ngrok]"
export ANARCHY_BOT_TOKEN=...  ANARCHY_WEBHOOK_SECRET=...  NGROK_AUTHTOKEN=...   # PowerShell: $env:NAME = "..."
anarchy-bot serve --tunnel ngrok
```

* **Secrets** come from `ANARCHY_BOT_TOKEN`, `ANARCHY_WEBHOOK_SECRET` and (with ngrok) `NGROK_AUTHTOKEN`
  (rename them with `--token-env`, `--webhook-secret-env`, `--ngrok-token-env`) or, with `--prompt-secrets`,
  a hidden prompt. If any is missing the command lists **all** missing ones with where to get them and how to
  set them, and exits `2`. A secret on the command line is refused like for every command.
* The setup checklist, the public URL and the numbered steps are **always** printed; they cannot be turned off.
* While it runs, type `help`, `url`, `test`, `status`, `logs [on|off|webhook|events|api] [on|off]`, `quit`.
  `--logs LIST` chooses the log kinds at start (`--logs none`); chat text is shown only with `--show-content`.
* Options: `--port`, `--host`, `--path`, `--ngrok-domain`, `--ngrok-region`, `--ngrok-bin`, `--auto-update`.
* The built-in bot only **logs** events (it answers nothing). To run your own handlers behind the tunnel use
  `serve_webhook` from Python (see the guide).
* Not available with `--json`.

### `update`

Looks on PyPI for a newer version of `AnarchyBots` and installs it.

```bash
anarchy-bot update --check    # only report
anarchy-bot update            # asks "Install it now?" on a terminal
anarchy-bot update --yes      # no question
```

It runs `pip install AnarchyBots==<new version>` with the Python that runs the CLI. If pip is not available (for example
in a `uv` environment) or your system Python is managed by the system, it tells you the command to use instead.

**On Windows** a running program cannot replace itself, so the install is finished by a small background helper a few seconds
after the command ends (check with `anarchy-bot --version`). If an install fails and the package no longer starts, the
previous version is put back automatically.

**Automatic updates for `serve`.** `anarchy-bot serve --auto-update` (or `ANARCHYBOTS_AUTO_UPDATE=1`) checks on start. If
the new release is a bug-fix release (`0.3.0` to `0.3.1`) it installs it and starts again with the new version. Bigger updates
(`0.3.x` to `0.4.0`) are only announced, because they can change how your bot behaves. If anything fails, `serve` carries on
with the version you have. Automatic updates are off by default.

### Update check and community link

When you run `anarchy-bot` in a terminal, the last lines are the Discord link and, if there is one, "Update available".
The update check asks `https://pypi.org/pypi/anarchybots/json` at most once a day (after a failed try, not for six hours).
PyPI sees your IP address and the user agent `anarchybots/<version> (update check)`; nothing else is sent. The result is kept
in `update.json` inside `anarchybots` in your cache folder (`XDG_CACHE_HOME`, `LOCALAPPDATA` or `~/.cache`).

It is skipped when the output is not a terminal (pipes, services, CI), with `--json`, when the `CI` variable is set, and when
`ANARCHYBOTS_NO_UPDATE_CHECK=1`. The same Discord line and notice appear in the `serve` banner.

### `webhook-failures`

`GET /webhook/failures` (rule `bot-events`): deliveries that failed in the last 24 hours, newest first (delivery
data only, never the event). `--limit N` is 1 to 50 (server default 20).

### `validate-config`

Validates a configuration file **offline** (no token, no network):

```bash
anarchy-bot validate-config bot.toml          # same as: anarchy-bot --config bot.toml validate-config
anarchy-bot validate-config bot.toml --json   # {"valid": true, "config": {...secrets masked...}}
```

Exit status `0` valid, `1` invalid (the problem is described without echoing values), `2` usage error (no file,
unsupported extension). The text output lists the settings that differ from the defaults; secrets are shown as
`***`.

A configuration file contains the fields of [`ClientConfig`](configuration.md) as top-level tables:

```toml
# bot.toml
[http]
read_timeout = 20.0

[retry]
max_attempts = 4

[events]
concurrency = 4
```

There is deliberately **no token field**. Rules:

* Files are limited to 1 MiB and must be UTF-8 `.toml` or `.json`.
* A file **cannot approve its own network settings**: `network.admin_approved` in the file is ignored. Proxies,
  custom origins, plain `http://` and disabled TLS verification need `--admin-approved-network` on the command
  line (the administrator running the tool decides, not the file's author).

### `doctor`

Offline checks first, then **one** read-only `GET /me`. It never sends, edits or deletes anything.

| Check | What it tells you |
|-------|-------------------|
| `python`, `sdk` | Interpreter and SDK version. |
| `extra [...]` | Which optional extras are installed (informational; `pip install "AnarchyBots[extra]"`). |
| `local clock` | The local UTC time (webhook signatures are rejected when older than 5 minutes). |
| `config` | Whether the configuration (file and flags) is valid. |
| `token` | Present and plausibly shaped (advisory only). Never printed. |
| `api` | `GET /me` works (token accepted, network and TLS fine) and how long it took. |
| `bot`, `chats`, `webhook`, `capabilities` | Kind, events mode, number of chats, webhook health (paused / failure streak / last failure). |
| `clock skew` | Difference between your clock and the server's `Date` header (warn at 60 s; fails for webhook bots at 300 s). |

Status values: `ok`, `info`, `warn`, `skip`, `fail`. Exit status is `1` only when a check **fails**.

## JSON output contract

* stdout carries exactly one JSON document (or JSON Lines for `events --follow --json`); it is ASCII-only, so
  non-ASCII text arrives as `\uXXXX` escapes and any JSON parser reads it back unchanged.
* With `--json`, errors are one JSON object on **stderr**, stdout stays empty, and the exit status is non-zero:

```json
{"error":{"type":"InvalidTokenError","cause":"invalid_token","httpStatus":401,"message":"...","hint":"..."}}
```

* Key names follow the upstream camelCase wire format, except `capabilities`, which prints the SDK's snake_case
  `BotCapabilities` fields.

## Using the CLI from Python (and in tests)

`AnarchyBots.cli.main` is a plain function of its inputs, so tests never need a subprocess, a real terminal or
the real network:

```python
import io
from AnarchyBots import AnarchyClient
from AnarchyBots.cli import main
from AnarchyBots.testing import FakeAnarchyServer

server = FakeAnarchyServer()
bot = server.create_bot(name="DJ")


def factory(token, config, hooks):
    return AnarchyClient(
        token=token, config=config, hooks=list(hooks), httpx_transport=server.sync_transport()
    )


out, err = io.StringIO(), io.StringIO()
code = main(
    ["me", "--json"],
    client_factory=factory,
    stdout=out,
    stderr=err,
    environ={"ANARCHY_BOT_TOKEN": bot.token},
)
```

`main(argv, *, client_factory, stdout, stderr, stdin, environ, prompt_secret, confirm, now)` returns the exit
status. See `tests/integration/cli/` for complete examples.

## Troubleshooting

| Symptom | Cause and fix |
|---------|---------------|
| `error: no bot token: set the ANARCHY_BOT_TOKEN environment variable ...` | The variable is unset in *this* shell. Export it (or use `--token-env NAME` / `--prompt-token`). |
| `the token was rejected: invalid_token (HTTP 401)` | Wrong or rotated token, or the bot was deleted/banned. Generate a new token in *Settings > Developers*. |
| `polling refused: webhook_mode (HTTP 409)` | The bot has a webhook. Remove the webhook in the app/portal to poll, or use `webhook-failures` / `webhook-test`. |
| `events` says "No events." | The queue starts at the newest event and fills only while you poll. Use `--after 0` to list what was kept, or `--follow`. |
| `rate limited (rule bot-read)` | `GET /me` has a per-bot limit; do not run `me`/`doctor` in a loop. |
| `refusing to send without confirmation` | `webhook-test` needs `--yes` (or an interactive terminal). |
| `--base-url would send your bot token to a different server` | Add `--admin-approved-network` (and `--allow-insecure-http` for plain `http://`) if that is really what you intend. |
| `could not reach the API (network, DNS or TLS error)` | Check connectivity, proxy and your system clock. TLS verification cannot be switched off without administrator approval. |

## Limitations

* The CLI cannot change webhook delivery mode: that is only possible in the app/portal (no documented API).
* It cannot read chat history or member lists (the API does not offer them); `events` shows only what the API
  delivers to the bot.
* It deliberately has no command that posts messages, uploads images, edits the profile or joins live rooms; use
  the SDK from your own program for that.
