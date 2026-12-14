# Versioning

## The SDK

`anarchy-bot-sdk` follows [Semantic Versioning 2.0](https://semver.org/).

| Version range | Promise |
|---|---|
| `0.x` (now) | the API may change in a **minor** release; every such change is listed under *Changed* / *Removed* in `CHANGELOG.md` and, where practical, deprecated first |
| `1.x` and later | no breaking change to the public API in a minor or patch release |

**The public API** is: everything importable from `AnarchyBot` and from the packages documented in the
[API reference](reference/index.md), and the behaviour documented in this site. Anything whose module or name starts with an
underscore (`AnarchyBot.resources._ops`, `AnarchyBot.transport._httpx`, ...) is internal and may change at any time.

**Deprecation policy.** A public name is first *deprecated*: it keeps working and emits a `DeprecationWarning` that names the
replacement, for **at least one minor release** (after 1.0: until the next major release). The removal is announced in the
changelog. Security fixes may tighten behaviour in a patch release; they are listed afterwards, just as upstream does.

Find the version you run with `AnarchyBot.__version__` (or `anarchy-bot --version`).

## The upstream API contract

The SDK targets **Anarchy Bot API v1** (`/bot-api/v1`).

| | |
|---|---|
| Contract identifier | `api-v1`, snapshot of **2026-12-01** |
| Source | <https://api.anarchyapps.org/developers/bots> |
| Latest upstream changelog entry covered | **2026-11-29** (photos and embeds, `bot-media`) |
| Machine-readable manifests | `contracts/api-v1.json`, `errors-v1.json`, `events-v1.json`, `rate-limits-v1.json` (in the source repository) |

Every upstream changelog entry is implemented as of 0.1.0:

| Upstream | What it brought | SDK |
|---|---|---|
| 2026-11-08 | messages with buttons, `GET /me`, `message`/`interaction`/`room.*` on a signed webhook, community live rooms, profile and picture | ✔ |
| 2026-11-11 | polling with cursor and long polling, `eventId`, edit/delete/read of messages, `GET /threads/:id`, `POST /events/test`, `GET /webhook/failures`, `Idempotency-Key`, `anarchy:error` / `anarchy:field`, new event types | ✔ |
| 2026-11-12 | profile (bio, colours, cover animation, gallery), `PUT /me/cover`, `POST /me/gallery` | ✔ |
| 2026-11-29 | photos in chat (`POST /media` + `image`), embeds, `invalid_embed`, rule `bot-media` | ✔ |

### What "v1 only grows" means for you

Upstream promises that, within v1, a field is never removed or renamed, a type never changes, a code or cause is never
reused, and that **new routes, optional request fields, response fields, event types, event fields, `anarchy:error` values and
headers may appear at any time**. The SDK is built for exactly that:

* unknown response fields are kept on the models (`model.extras`), never rejected;
* an unknown event type becomes an `UnknownEvent` that still carries `type`, `event_id` and the full payload;
* an unknown error cause becomes an `UnknownAPIError` (which still carries the HTTP-status family and `cause`);
* unknown enum values (`kind`, `eventsMode`, `trigger`) are preserved as plain strings.

So a running bot is not broken by an upstream addition. A **new SDK minor release** adds first-class support (typed fields,
methods, classes) for each upstream addition, and says so in the changelog.

### When upstream announces v2

A breaking change would be `/bot-api/v2`, with v1 kept for at least **90 days** and announced on the upstream page. The SDK
would then ship a new **major** version for v2 and keep a v1-compatible release line for the overlap. The security-fix
exception applies: upstream may tighten something in v1 without notice and lists it afterwards in its changelog; the SDK
follows with a patch or minor release.

## Python versions

Supported: **3.11, 3.12, 3.13 and 3.14**, on Windows, Linux and macOS (the test matrix runs all of them). A Python version is
dropped only after it reaches end of life, in a minor release announced in the changelog (major after 1.0).

## Dependencies

Core runtime dependencies are only `httpx` and `pydantic` (v2). Their lower bounds rise only when needed for a fix or a new
Python version. Optional extras (Redis, Pillow, LiveKit, Starlette, Prometheus, ...) are never imported unless you use the
feature; see [Installation](installation.md).

## How releases are made

Releases are cut from tagged commits by a manual, approval-gated workflow: tests, build, `twine check`, then publication only
when a maintainer starts the release job and an approver accepts the protected environment. Nothing is published automatically.
