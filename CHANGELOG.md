# Changelog

All notable changes to this project are documented here. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/) and the project follows
[Semantic Versioning](https://semver.org/). The SDK targets **Anarchy Bot API v1**
(contract snapshot of 2026-12-01; latest upstream changelog entry 2026-11-29).

## [Unreleased]

### Changed

- **Breaking:** the import package is renamed from `AnarchyBot` to `AnarchyBots`, so the install name and the import name
  are now the same. Replace `import AnarchyBot` with `import AnarchyBots` and `from AnarchyBot import ...` with
  `from AnarchyBots import ...`. The `anarchy-bot` command is unchanged. Versions up to 0.3.2 keep the old import name.

## [0.3.2] - 2026-12-15

### Fixed

- Updating on Windows: `anarchy-bot update` and `serve --auto-update` could fail, because Windows cannot replace a program
  while it runs, and pip's undo then left the package unusable (the folder name came back in lowercase). The install now
  waits until the program has closed, and if an install fails and the package no longer starts, the previous version is
  put back. If you are on 0.3.0 or 0.3.1 on Windows, update with `python -m pip install -U AnarchyBots`.

## [0.3.1] - 2026-12-15

### Changed

- The package is shown as **AnarchyBots** (install with `pip install AnarchyBots`; pip ignores letter case). The import
  name is still `AnarchyBot`. No code changes.

## [0.3.0] - 2026-12-15

### Added

- Every `anarchy-bot` run in a terminal ends with the link to our Discord, and the `serve` banner shows it too.
- Update check: when a newer version is on PyPI, runs in a terminal say so ("Update available: ..."). It asks PyPI at
  most once a day, never in pipes, CI or `--json` output, and can be turned off with `ANARCHYBOTS_NO_UPDATE_CHECK=1`.
- `anarchy-bot update [--check] [--yes]` installs the newest version from PyPI.
- `anarchy-bot serve --auto-update` (or `ANARCHYBOTS_AUTO_UPDATE=1`) installs bug-fix releases (for example 0.3.0 to 0.3.1) on
  start and runs again with the new version. Off by default; bigger updates are only announced.
- If the Discord invite ever changes, a new release can carry the new link and older installs pick it up.

### Changed

- Documentation wording was made neutral and plain (no build-process language).

## [0.2.0] - 2026-12-14

First release on PyPI. Versions 0.1.0 and 0.1.1 below were development snapshots and were never published, so the
rename below affects nobody who installed from PyPI.

### Added

- **Run a bot on your own device, no VPS:** `anarchy-bot serve [--tunnel ngrok]` starts a local webhook server,
  opens an ngrok tunnel and prints the public URL with numbered setup steps (always shown), then a live console:
  one line per webhook, event and API request, with `logs on/off` per kind, `test`, `status`, `url`, `quit`.
  Secrets come from environment variables or a hidden prompt (`--prompt-secrets`), never from arguments; when
  some are missing the command lists all of them with how to get and set them. See `docs/ngrok.md`.
- Python API for the same: `AnarchyBot.webhook.serve.serve_webhook`, `ServeConsole`, and
  `AnarchyBot.webhook.tunnel.NgrokTunnel`; `create_client_webhook_app` builds the single-bot ASGI app.
- New extras `serve` (Starlette + uvicorn) and `ngrok` (adds pyngrok), example `examples/ngrok_webhook_bot.py`.
- The CLI refuses `--ngrok-token`, `--ngrok-authtoken` and `--authtoken` like the other secret options.

### Changed (breaking)

- The import package is now **`AnarchyBot`** (was `anarchy_bot`) and lives at the repository root instead of
  `src/`. Replace `import anarchy_bot` / `from anarchy_bot ...` with `import AnarchyBot` / `from AnarchyBot ...`
  and `python -m anarchy_bot` with `python -m AnarchyBot`. The `anarchy-bot` command is unchanged.
- The PyPI package is named **`anarchybots`** (`pip install anarchybots`, extras as `pip install "anarchybots[ngrok]"`),
  while you import `AnarchyBot`. (`AnarchyBot` itself cannot be used on PyPI: it is rejected as too similar to an
  unrelated existing project.) The earlier working name `anarchy-bot-sdk` was never published. The default
  `User-Agent` is now `anarchybots/<version> (unofficial; ...)`.

### Fixed

- Test fixtures keep their exact bytes on Windows checkouts (`.gitattributes`), which fixes the webhook
  signature vectors and manifest tests failing there.
- The CI dependency audit now audits the locked dependency set instead of the editable install.

## [0.1.1] - not published

Gaps found while integrating the SDK into a multi-tenant bot-hosting platform. No upstream API change (the official
documentation was re-read on 2026-12-01 and is unchanged since the 0.1.0 snapshot; latest entry 2026-11-29).

### Added
- `socks` extra (`httpx[socks]`, also part of `all`): `socks5://` / `socks5h://` values of `NetworkConfig.proxy_url` now work
  end to end. A client built for a SOCKS proxy without `socksio` raises `MissingDependencyError` naming the extra (it was a bare
  `ImportError` from `httpx`).
- `events.EventCompletion` and the `Acknowledgement` protocol; `feed_event(event, ack=...)` on the clients and `BotRuntime`:
  await the *handling* of an event before acknowledging a message of an external durable source (Redis stream, outbox).
- Tests: a stdlib SOCKS5 server (`CONNECT`, optional username/password) proves that requests go through the proxy with remote DNS,
  fail closed, honour the administrator policy and never expose proxy credentials.

### Fixed
- `httpcore` prints SOCKS5 proxy credentials in its DEBUG trace (`httpcore.socks`); the SDK now scrubs them with a logging filter
  attached when a SOCKS5 client is built.
- With `failure_policy="hold"` the de-duplication mark of a failed event is forgotten *before* its acknowledgement is settled, so
  a consumer that re-feeds the event as soon as it is held cannot be told "duplicate".

## [0.1.0] - not published

First, **unofficial** release (not affiliated with or endorsed by Anarchy).

### Added
- Asynchronous (`AsyncAnarchyClient`) and synchronous (`AnarchyClient`) clients with equivalent REST
  functionality over one sans-IO core: all 17 documented `/bot-api/v1` endpoints, including photos, rich
  embeds, interactive buttons, profile and gallery management, media upload, events, webhook tests and
  community live-room grants.
- Typed models with forward compatibility (unknown fields, event types and error causes are preserved,
  never fatal); `Button` and `Embed` validated builders; identifiers kept as strings.
- One exception class per documented error cause plus `UnknownAPIError`; branching on the stable
  `anarchy:error` cause.
- Rate limiter built from the upstream rule table (per bot, per chat, shared IP quota) with in-memory and
  optional Redis (Lua) backends; retry engine with idempotency keys, uncertain-delivery detection and an
  optional circuit breaker.
- Long-polling worker with persistent cursors (memory, SQLite, Redis), acknowledgement-aware cursor
  advancement and de-duplication; typed event dispatcher with per-chat ordering.
- Secure webhook verifier/receiver/router (HMAC-SHA256, replay protection, secret rotation, durable queue
  adapters) with Starlette, FastAPI and Flask integrations.
- Command framework (groups, typed arguments, cooldowns, fail-closed permissions, button routing) and a
  middleware stack that cannot touch credentials or retarget requests.
- Media subsystem: signature sniffing, safe local sources, optional Pillow processing, per-bot cache and a
  URL guard that refuses to forward external image URLs.
- Optional community live-audio support (`[live]` extra) with a room state machine and mock adapter.
- `MultiBotManager` / `BotRegistry` with shared IP-quota coordination, supervised workers and bounded
  resources; `tls_context=` option to share one TLS context across many clients.
- Structured logging, metrics, Prometheus and OpenTelemetry adapters (all off by default).
- `anarchy-bot` CLI (`doctor`, `me`, `threads`, `events`, `webhook-test`, `webhook-failures`,
  `validate-config`, `capabilities`) that never accepts a token on the command line.
- `anarchy_bot.testing`: `FakeAnarchyServer` (every endpoint), factories, webhook signing and `FakeClock`.
- 19 runnable examples (each with a zero-setup `--demo` mode), MkDocs documentation, contract manifests
  and fixtures, benchmark suite, security assessment.

### Security
- Two audit passes; no critical or high findings open. See `docs/security-assessment.md`.
