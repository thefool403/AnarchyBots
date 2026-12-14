# Known limitations

> Initial version written with the contract (WP-001). Sections 1-3 are about the **upstream platform**, which no SDK can change.
> Section 4 lists SDK limitations that follow from the design; the lead extends it as work packages land. Section 5 lists assumptions
> that have **not** been verified against the live service. See also *Contradictions and incomplete documentation* in `docs/upstream-contract.md`.

## 1. What a bot cannot do (upstream)

- Be in private chats or groups; send or receive direct messages.
- Send media other than images uploaded with `POST /media` (no voice notes, videos, stickers, files); never a URL (the server fetches nothing).
- Read a chat's history or its member list; hear a room's audio (the LiveKit grant only publishes a microphone and receives nothing).
- See other bots' messages, people's photos or voice notes, or system notices as events.
- Add or relabel buttons on an existing message (buttons can only be removed; send a new message instead).
- Edit anything but plain text, and only within 15 minutes of sending; photo and embed texts are never editable.
- Pose as a person, staff or the Team, or ask for personal data (rejected by the server: `invalid_name`, `invalid_bio`, `invalid_gallery`, `invalid_embed`).
- Remove the `BOT` badge / the server-prepended `🤖 BOT` bio line.
- Choose the picture frame, name style, nameplate or profile border (owner-only, in the app).

## 2. Event delivery guarantees (upstream)

- Delivery is **at-least-once at best, never exactly-once**: webhook retries (3 attempts) and timeouts can duplicate events; dropped events (4 deliveries already in flight; `room.*` beyond 20 in a row and 1 per second; events during a 60 s webhook pause) are **not retried and not kept**.
- The polling queue keeps 24 h / 1000 events and only fills while somebody polls (after 24 h idle it stops filling; the next call wakes it and reports `missed: true`).
- Polling and webhook are mutually exclusive: a webhook bot gets `409 webhook_mode`. Changing the delivery mode (set/remove the webhook, rotate token/secret) needs the Anarchy app (Settings > Developers) or ACM; **there is no API for it**.
- A deleted message's event is blanked in the queue, but edits, later moderation closures and a delete in the same instant as the send are not undone; applications must delete their own copy on `message.deleted`.
- `interaction` events carry no role: who pressed a button cannot be authorised from the event alone.

## 3. Quotas and platform limits (upstream)

- 3 bots per account, 5 bots per chat, 3 live rooms per community bot at a time, 30 minutes before returning to a room the host removed it from, LiveKit grant valid 60 s.
- Rate rules per `contracts/rate-limits-v1.json`: e.g. 5 sends burst then 1/s with 300/h and 60 per 10 min per chat; 10 `GET /me` burst then 1/s with 1200/h; 3 image changes burst then 1/min with 10/h; `POST /events/test` 1 per 30 s with 20/h. A per-address rule (`bot-api-ip`: burst 60, 10/s, 20000/h) is shared by every bot behind one IP, no matter how many SDK clients or proxies are used; **the SDK never rotates proxies to evade it**.
- There is no read-only profile endpoint: reading the profile costs a `bot-profile` unit (`PATCH /me {}`).
- Community bots receive only commands, mentions and replies unless the Agent grants read-all; a community bot present only through the live room never receives `message.edited`.
- Images: PNG, JPEG, WebP or GIF up to 512 KB; stored as WebP; also subject to a daily upload budget of the owner's account (number unpublished).
- Documentation is available in Spanish, English and Portuguese; error `anarchy:message` strings are informational and must not be parsed.

## 4. SDK limitations (by design)

- **Unofficial**: no affiliation or endorsement; behaviour follows the public documentation as retrieved on 2026-12-01 (API contract `v1`, upstream changelog 2026-11-29).
- Only documented routes are implemented. No private Android endpoints, no undocumented authentication, no token generation, no device-integrity bypass, no rate-limit circumvention, no proxy rotation.
- No native slash-command registration exists upstream: the command framework is **application-level parsing** of public text events (prefix commands `! $ % & * + - = ~ > ;`, optional `/` and `\` parsing when the bot actually receives the text).
- No exactly-once processing: the SDK offers at-least-once handling with explicit acknowledgement and de-duplication on the verified `eventId`, bounded by the dedup store's capacity/TTL.
- The synchronous client covers REST plus polling iteration; the dispatcher, command framework, multi-bot manager and live-audio helpers are asynchronous only.
- Live audio needs the optional `[live]` extra (LiveKit native wheels) and, for file decoding, an `ffmpeg` binary supplied by the application. Native-wheel availability differs per platform/Python version (see the installation guide when written). The SDK ships **no music provider**; applications are responsible for rights to what they play (upstream terms, "Third-party bots").
- Redis-backed rate limiting and storage need the optional `[redis]` extra and a server that supports Lua scripting; cluster mode is not a target of the first release.
- Media processing (resize/convert) needs the optional `[media]` extra (Pillow); without it only validation of already-valid images is possible.
- `NetworkConfig.proxy_url` is applied to the SDK's own HTTP (REST) transport only: LiveKit media (`[live]`), FFmpeg, Redis and webhook receivers never use it, and environment proxy variables are ignored. A SOCKS5 proxy needs the `[socks]` extra.
- Multi-bot isolation is per client object. Processes that share an egress IP share the upstream `bot-api-ip` quota unless the application supplies a shared coordination backend.

## 5. Unverified assumptions (need an authorised live test)

These are *not* confirmed by the documentation; the SDK's behaviour is conservative until verified:

- Whether the raw-upload `Content-Type` matters (`image/png` vs `application/octet-stream`).
- Whether prefix characters outside `! $ % & * + - = ~ > ;` are accepted.
- Hourly cap windows (sliding vs fixed) and which rule `X-RateLimit-Rule` names when several are exhausted.
- Behaviour of an `Idempotency-Key` reused with a different body and at the 10-minute boundary.
- Behaviour above documented maxima for `limit`/`wait` and unknown values for `types`.
- Whether webhook retries carry a fresh timestamp; whether 4xx answers advance `failureStreak`.
- The exact shape of the full quote (`replyMessage`) and of the `author` object on the bot's own messages.
- The set of `delivery.reason` values beyond the five documented.
- Whether upstream counts text lengths in Unicode code points or UTF-16 code units. The SDK validates **code points** locally (the server stays authoritative and returns the usual `invalid_*` / `message_too_long` errors for anything it rejects).
- Bio length: upstream says "up to 10000 characters are kept"; the SDK conservatively **rejects** a longer bio locally instead of letting the server truncate it silently.
- Empty strings for embed/profile text fields are rejected locally unless the field is nullable; upstream behaviour for an empty string is not documented.
- The allowed command-prefix alphabet is validated against the documented list `! $ % & * + - = ~ > ;`, while the `invalid_prefix` message describes the rule as "no letters, digits, spaces or `/`". Until verified, the stricter documented list wins.

## 6. Sharp edges worth knowing

- Polling without `after` starts at the newest event (upstream rule); a bot that must see backlog needs `after="0"` or a stored cursor.
- A handler that awaits a live-room join occupies one `EventConfig.concurrency` slot while it waits for `room.ready` (which runs on its own per-chat lane). With `concurrency=1` that wait cannot complete until `ready_timeout`; keep `concurrency >= 2` (default 8). See `docs/live-audio.md`.
- Shared rate-limit buckets and leases are time based: clients that share a bucket or lease must share one clock base.
- Redis support has been exercised against `fakeredis` (Lua enabled) only, not a real server.
