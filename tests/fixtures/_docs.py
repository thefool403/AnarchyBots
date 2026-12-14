"""Generates docs/upstream-contract.md, docs/api-coverage.md and docs/known-limitations.md.

Tables are generated from the manifests so the prose can never drift from ``contracts/*.json``.
SDK class names are read from the live package when importable (fallback: names derived from the naming rule
in docs/architecture.md section 4.1).
"""

from __future__ import annotations

import sys
from pathlib import Path
from typing import Any

PAGE = "https://api.anarchyapps.org/developers/bots"


def esc(v: Any) -> str:
    return str(v).replace("|", "\\|").replace("\n", " ")


def table(headers: list[str], rows: list[list[Any]]) -> str:
    out = ["| " + " | ".join(headers) + " |", "|" + "|".join("---" for _ in headers) + "|"]
    out.extend("| " + " | ".join(esc(c) for c in r) + " |" for r in rows)
    return "\n".join(out) + "\n"


def yn(b: bool) -> str:
    return "yes" if b else "no"


def field_table(fields: list[dict[str, Any]]) -> str:
    rows = []
    for f in fields:
        t = f["type"]
        if "max" in f:
            t += f" (max {f['max']})"
        notes = f.get("notes", "")
        if "pattern" in f:
            notes = (notes + " " if notes else "") + f"pattern `{f['pattern']}`"
        rows.append([f"`{f['name']}`", t, yn(f["required"]), yn(f["nullable"]), f["source"], notes])
    return table(["Field", "Type", "Required", "Nullable", "Source", "Notes"], rows)


def camel(cause: str) -> str:
    return "".join(w.capitalize() for w in cause.split("_")) + "Error"


def sdk_error_classes(root: Path) -> dict[str, str]:
    """cause -> class name, from the installed SDK when possible."""
    sys.path.insert(0, str(root))
    try:
        import importlib  # noqa: PLC0415

        mod = importlib.import_module("AnarchyBots.exceptions")
        return {c: cls.__name__ for c, cls in mod.ERROR_CLASSES.items()}
    except Exception:  # noqa: BLE001 - docs generation must not depend on the package being importable
        return {}
    finally:
        sys.path.pop(0)


# --------------------------------------------------------------------------------------------- contradictions
# (title, what upstream says, SDK decision)
UNCERTAINTIES: list[tuple[str, str, str]] = [
    (
        "Content-Type of raw image uploads",
        "The curl examples send `Content-Type: image/png`; the official TS client (`anarchy-bot.ts`) sends `application/octet-stream` for every `Uint8Array` body "
        "(including JPEG/WebP/GIF). The docs never say whether the server reads the header or sniffs the bytes (\"the same checks as a person's photo\").",
        "Send the real MIME type found by signature sniffing (`image/png|jpeg|webp|gif`); never multipart. Keep `application/octet-stream` as a documented fallback "
        "setting. Verify against a test bot before release (opt-in live test).",
    ),
    (
        "Command-prefix alphabet",
        "Prose: \"1 to 3 of `! $ % & * + - = ~ > ;`\". Error message for `invalid_prefix`: \"1-3 symbols (no letters, digits, spaces or /)\", which would also allow symbols such as `#`, `@`, `?`, `.`.",
        "Validate locally against the *documented* list (`constants.ALLOWED_PREFIX_SYMBOLS`) by default; expose an opt-out so a wider server-side alphabet is not blocked; the server stays authoritative (`invalid_prefix`).",
    ),
    (
        "Shape of the webhook health object",
        "Prose names `webhook.paused`, `failureStreak`, \"the last failure\" and `lastFailureReason`; the complete key set (`lastSuccessTime`, `lastFailureTime`, `lastFailureReason`, `failureStreak`, `paused`) is visible only in the official TS client types. Every doc sample shows `webhook: null`.",
        "Model it with all five keys optional/nullable and `extra=\"allow\"`; tag as TS-client-sourced in `contracts/api-v1.json`.",
    ),
    (
        "`kind` and `eventsMode` only on GET /me",
        "The changelog says `GET /me` returns them; the `bot` object in `PATCH /me`, `PUT /me/icon|cover` and `POST /me/gallery` answers has neither. The TS client models `Me.bot` as `BotInfo & {kind, eventsMode}` and the other answers as plain `BotInfo`.",
        "`BotInfo.kind`/`events_mode` are optional; `capabilities()` always derives from a `GET /me` result (cached) and never from a PATCH answer.",
    ),
    (
        "Meaning of `bot.status`",
        "An integer, always `0` in samples, not described anywhere (not the `statusText` seat status).",
        "Typed `int`, passed through untouched, never interpreted.",
    ),
    (
        "`readAllMessages` for developer bots",
        "A developer bot \"receives every text message people write in those chats\", yet the developer-bot samples show `readAllMessages: false`. The flag is explained only for community bots (permission the Agent grants).",
        "Expose the raw flag; never use it to decide whether a developer bot sees all messages. `BotCapabilities.reads_all_messages` is `True` for developer bots by kind, and equals the flag for community bots.",
    ),
    (
        "Where `ndcId` can be null",
        "`bot.ndcId` is `null` in the developer-bot sample and a number for the community bot; events document `ndcId` as a number (absent on `ping`); the TS client types `ThreadInfo.ndcId` as `number | null`.",
        "`ndc_id: int | None` everywhere; events treat it as optional.",
    ),
    (
        "`replyMessageId` and `mentions` inside `message` events",
        "Recipes and the TS types use `ev.message.replyMessageId` (optional), but the event samples never show it; `mentions` is an empty array in samples and typed `string[]` in the TS client with no element description.",
        "Both modelled optional; `mentions: list[str]` (strings kept as-is, not assumed to be uids).",
    ),
    (
        "Is the envelope present on every answer?",
        "Conventions: \"Every answer carries the envelope\". The API reference prints answers \"without the envelope\" and shows `{}` for DELETE and leave, and bare bodies for `/media`, `/live-rooms`, join. The quick start samples (`GET /me`, `GET /events`) show the envelope.",
        "Parsing never *requires* envelope keys on a 2xx; if present, `anarchy:statuscode != 0` is an error even on HTTP 200 (fixtures `errors/_http/api_error_in_200.json`, `responses/*__bare.json`).",
    ),
    (
        "Where the error `anarchy:field` is present",
        "\"A malformed request also carries `anarchy:field`\" with example `body.buttons.0.label`. The path syntax for query/path parameters (`query.limit`? `path.threadId`?) and which `invalid_*` causes carry it are not documented.",
        "`field` is optional on every `APIError`; the SDK never parses its structure.",
    ),
    (
        "`invalid_content` vs `message_too_long`",
        "Both are documented for the send route. `invalid_content` says \"Messages must have 1-2000 characters\"; `message_too_long` says \"Message too long\" (statuscode 4402). Which one a 2001-character text produces is not stated.",
        "Validate length locally (1..2000) before sending; map both causes to distinct exceptions.",
    ),
    (
        "Meaning of \"KB\" and \"MB\" in the Limits table",
        "\"512 KB\" for images and \"1 MB per request\" are not defined as 1000- or 1024-based.",
        "Use the larger interpretation locally (`512 * 1024`, `1024 * 1024`) so valid payloads are never rejected client-side; the server is authoritative (`payload_too_large`).",
    ),
    (
        "Does the 1 MB request limit apply to raw uploads?",
        "Conventions: \"JSON bodies, up to 1 MB\"; images are limited to 512 KB (`payload_too_large`).",
        "Treat 512 KB as the upload limit; reject larger files locally before reading them fully.",
    ),
    (
        "Scope of `bot-thread` (per chat)",
        "The rules table does not state a scope. The prose says \"the chat limit (`bot-thread`)\" and the route list contains a `:threadId`.",
        "Charged per (bot, thread). Recorded as `bot_thread` in `contracts/rate-limits-v1.json`.",
    ),
    (
        "Several rules per route",
        "Send charges `bot-send` and `bot-thread`; edit/delete charge `bot-edit` and `bot-thread`. Not stated: whether a request refused by the first rule still consumes the second, and which `X-RateLimit-Rule` is reported when several are exhausted.",
        "Reserve all rules atomically before sending (nothing consumed if any would wait); on a 429 only the *named* rule is put into cooldown.",
    ),
    (
        "Window semantics of the hourly caps",
        "\"Each rule has a burst, a refill rate and a cap per window\". Sliding vs fixed windows and window alignment are not stated.",
        "Model the cap as a sliding window (conservative); the server remains authoritative.",
    ),
    (
        "Does a replayed or refused request cost quota?",
        "\"Rate limits are charged before any work, also on a refused or a replayed request.\"",
        "Every outgoing attempt (including retries and idempotent replays) is charged locally.",
    ),
    (
        "Idempotency details",
        "Same key + same chat within 10 minutes returns the first message with `Idempotent-Replayed: true`. Not stated: behaviour when the same key is reused with a *different* body, whether the key is scoped per bot, and what happens at the 10-minute boundary.",
        "One key per logical send, byte-identical body on retries; refuse to retry after 10 minutes unless the application explicitly allows it (`allow_retry_beyond_dedup`).",
    ),
    (
        "Retry safety of a bare 503",
        "\"After a `503` the message may already be stored\" (send); `503 unavailable` happens during a deploy and \"Retry after Retry-After\". For non-keyed state changes it is not stated whether the work happened.",
        "Retry 503 only for reads, idempotent and keyed requests; unkeyed state changes surface the error (or `DeliveryUncertainError` on ambiguous transport failures). The official TS client retries 429/503/network errors for *every* method once (`maxRetries=1`); the SDK is intentionally more conservative.",
    ),
    (
        "Out-of-range query values",
        "`limit` (max 100 / 50), `wait` (max 25) and `types` are documented with maxima, but the behaviour above the maximum (clamp or `invalid_request`) and for unknown event types in `types` is not stated; nor whether filtered-out events still advance `cursor`.",
        "Validate/clamp locally to the documented maxima; treat the returned `cursor` as authoritative; persist the cursor only after processing.",
    ),
    (
        "Cursor semantics",
        "`cursor` is a numeric string; `after=0` means \"everything kept\"; no `after` means \"newest\"; `after` ahead of the queue gives `invalid_cursor`. Cursor ordering across `missed: true` and the exact relation to the 1000-event cap are not specified further.",
        "Cursors are opaque strings to the SDK (never converted to int); `invalid_cursor` recovery calls again without `after`; `missed` is surfaced to the application.",
    ),
    (
        "Webhook failure accounting",
        "A 5xx or network failure is retried (3 attempts) and counts toward the pause; a 4xx is not retried; a timeout is not retried. Not stated: whether 4xx answers also increase `failureStreak`.",
        "Webhook receivers answer 2xx to every correctly signed event (including unknown types) and move work out of the response path.",
    ),
    (
        "Webhook timestamp on retries and future timestamps",
        "The prose says reject anything *older* than 5 minutes; the reference code uses `abs(now - ts) > 300` (also rejects the future). Whether a retry carries a new timestamp is not stated.",
        "Reject when `abs(now - ts) > tolerance` (same as the reference code); de-duplicate on the signed body `eventId`, never on headers.",
    ),
    (
        "Signature header details",
        "Format `v1=<hex>`. Not stated: hex case, multiple signatures in one header, or a secret-rotation overlap (for community bots \"Renew gives a new token and secret: the old ones stop working\").",
        "Accept exactly one lowercase-hex `v1=` value (case-sensitive compare like the reference code). Rotation support = an application-level list of accepted secrets during a changeover.",
    ),
    (
        "Webhook body size",
        "No maximum event size is documented.",
        "Configurable receive limit (default 256 KiB) enforced before JSON parsing.",
    ),
    (
        "Embed colour case and wire asymmetry",
        "The doc sample sends `#5865f2` and receives `#5865f2`; the TS example sends `#5865F2`. Case-sensitivity is not stated. In the *stored* message `embed.image` is `{\"url\": ...}` while the request sends a plain string.",
        "Accept both cases and preserve them; request models and stored-message models are separate types.",
    ),
    (
        "Embed validity corner cases",
        "\"It needs at least `title`, `description`, a field or `image`\". Whether `author`/`footer`/`url`/`color`-only embeds are valid, whether an empty `fields: []` counts, and whether `inline` defaults to false are not stated. Server cleans every text (what \"clean\" means is unspecified).",
        "Validate the documented rule locally (>= one of title/description/field/image) and let the server decide the rest.",
    ),
    (
        "Shape of the full quote (`replyMessage`)",
        "Changelog 2026-11-11 mentions `replyMessage` in send answers when the quote is readable; no sample or field list exists.",
        "Model `reply_message` as an optional free-form object (`extra=\"allow\"`).",
    ),
    (
        "Stored `message.type` / `mediaType` values",
        "`type` is `0` in all samples; `mediaType` is `0` (text/embed) or `100` (photo). Other values are not described.",
        "Typed `int`; unknown values preserved.",
    ),
    (
        "Edit rules",
        "\"Within 15 minutes\" is not tied to a reference time (assumed `createdTime`); `removeButtons` with an unknown id, an empty list or `false` is unspecified (the TS client types it `true | string[]`, the table says `boolean | string[]`).",
        "`removeButtons` accepts `True` or a non-empty list of ids; `False`/empty are rejected locally. `edit_window_closed` is surfaced as its own exception with a helper to fall back to button removal + a new message.",
    ),
    (
        "Delete of an already deleted message",
        "Anything that is not the bot's own live message is `404 message_not_found` (the TS client turns this into `false`).",
        "`messages.delete(..., missing_ok=False)`; `missing_ok=True` returns `False` on 404.",
    ),
    (
        "`message.deleted` for the bot's own deletions",
        "Sent to bots that read the whole chat, once per message. Whether the bot's own deletions generate it is not stated.",
        "Handlers must be idempotent.",
    ),
    (
        "Message-event delivery to community bots",
        "Community bots receive commands, mentions and replies unless read-all is granted; a bot present only through the live room never gets `message.edited`. The relation between `trigger`, `command` and `mentions` for edited messages is only partly described.",
        "Dispatch on `type` + `trigger`; never assume `command` is present.",
    ),
    (
        "`ping` and the `types` filter",
        "`ping` is delivered to the queue on `POST /events/test`; whether `types=ping` filters it is unstated.",
        "No special handling; documented in the polling guide.",
    ),
    (
        "`delivery.via` and `reason` vocabularies",
        "The sample shows `via: webhook` and `reason: http_error`; the prose lists `http_error | timeout | network | busy | url_rejected`; `queue` for `via` appears only in the TS type. The prose says `reason` is present \"on failure\".",
        "Both typed as plain `str` with documented constants; unknown values preserved.",
    ),
    (
        "Developer bot calling community-only routes",
        "`GET /live-rooms`, join and leave are \"Who: community bot\"; others get `403 not_community_bot`.",
        "Local capability check raises `CapabilityError` *before* spending quota when the cached identity says `kind == developer`; a stale cache can still produce `NotCommunityBotError`.",
    ),
    (
        "`GET /me` limits and cache",
        "`bot-read` is per bot (burst 10, 1/s, 1200/h) and \"calling it in a loop gets a 429\".",
        "Identity is cached per client; refresh is explicit (`me(refresh=True)` planned).",
    ),
    (
        "Profile read costs `bot-profile`",
        "There is no read-only profile endpoint: `PATCH /me {}` is the only way and it is charged to `bot-profile` (burst 5, 1 per 6 s).",
        "Gallery helpers that need the current gallery (`reorder_gallery`, `set_gallery_caption`, `remove_gallery_image`) must read first; each costs two `bot-profile` units unless the caller passes the known profile.",
    ),
    (
        "Daily upload budget",
        "`POST /media` \"counts toward the daily upload budget of the bot owner's account\"; no number is published.",
        "Nothing to enforce locally; media cache avoids duplicate uploads.",
    ),
    (
        "Media URL host",
        "Samples print `https://…/media/…` (host elided). The server accepts only \"an image hosted on this server\" and rejects others with `invalid_image`.",
        "The SDK only forwards URLs it received from `POST /media` (provenance tracking), or ones the application explicitly marks as trusted. Fixtures use `media.example.test`.",
    ),
    (
        "Language and localisation",
        "The page exists in Spanish, English and Portuguese (`?lang=`); `anarchy:message` strings quoted here are the English ones.",
        "Never branch on `anarchy:message`; it is informational only.",
    ),
    (
        "Official Python example habits",
        "`echo_bot.py` sets `Content-Type: application/json` even on GET, generates one Idempotency-Key per `send()` call (reused by its retry loop) and retries 429/503 once.",
        "Not copied; documented for reference only.",
    ),
]

NOT_IN_DOCS = [
    "No endpoint exists to set/remove the webhook, rotate the token or secret, list bots, read history, list members, or join private chats (use the app, Settings > Developers, or ACM).",
    "No OpenAPI/JSON-schema document is published; all schemas here are transcribed from prose and samples.",
    "No published rate-limit response header other than `Retry-After` and `X-RateLimit-Rule` (no remaining/reset headers).",
    "No documented pagination for `threadList` beyond the 200 cap.",
    "No documented sandbox or test environment; `ANARCHY_API` (official Python example) only overrides the origin.",
]


# --------------------------------------------------------------------------------------------- upstream-contract.md
def endpoint_section(e: dict[str, Any]) -> str:
    out = [f"### {e['method']} `{e['full_path']}` - `{e['id']}`\n", f"{e['summary']}\n"]
    out.append(
        table(
            ["Aspect", "Value"],
            [
                ["Who", ", ".join(e["who"])],
                ["Rate rules", ", ".join(f"`{r}`" for r in e["rate_rules"])],
                ["Retry-safety class (SDK)", e["retry_safety_hint"]],
                ["Idempotency", e["idempotency"]],
                ["Upstream", f"[{e['source'].split('#')[1]}]({e['source']})"],
                ["Fixtures", ", ".join(f"`{x}`" for x in e["fixtures"])],
            ],
        )
    )
    if e["path_params"]:
        out.append("**Path parameters**\n")
        out.append(table(["Name", "Type", "Required"], [[f"`{p['name']}`", p["type"], yn(p["required"])] for p in e["path_params"]]))
    if e["query_params"]:
        out.append("**Query parameters**\n")
        out.append(field_table(e["query_params"]))
    req = e["request"]
    if req["kind"] == "json":
        out.append(f"**Request body** (JSON, up to {req['max_bytes']} bytes)\n")
        if req.get("semantics"):
            out.append(f"*{req['semantics']}*\n")
        out.append(field_table(req["fields"]))
        for c in req.get("constraints", []):
            out.append(f"- {c}")
        if req.get("constraints"):
            out.append("")
        if "embed_fields" in req:
            out.append("**`embed` object**\n")
            out.append(field_table(req["embed_fields"]))
            out.append("**`buttons[]` item**\n")
            out.append(field_table(req["button_fields"]))
    elif req["kind"] == "raw":
        out.append("**Request body**: raw image bytes (not multipart, never a URL).\n")
        out.append(
            table(
                ["Aspect", "Value"],
                [
                    ["Formats", ", ".join(req["formats"])],
                    ["Max size", req["max_bytes_documented"]],
                    ["Content-Type in curl examples", req["content_type_documented"]],
                    ["Content-Type in official TS client", req["content_type_official_ts_client"]],
                ],
            )
        )
    if e["request_headers"]:
        out.append("**Request headers**\n")
        out.append(field_table(e["request_headers"]))
    out.append("**Response** (fields besides the envelope)\n")
    if e["response"]["fields"]:
        out.append(field_table(e["response"]["fields"]))
    else:
        out.append(f"{e['response']['notes'] or 'No fields.'}\n")
    out.append("**Documented errors**: " + ", ".join(f"[`{c}`](#err-{c})" for c in e["errors"]) + "\n")
    if e["notes"]:
        out.append("**Notes**\n")
        out.extend(f"- {n}" for n in e["notes"])
        out.append("")
    return "\n".join(out)


def write_upstream_contract(api: dict[str, Any], errors: dict[str, Any], events: dict[str, Any], rates: dict[str, Any]) -> str:
    o: list[str] = []
    o.append("# Upstream contract: Anarchy Bot API v1\n")
    o.append("> Generated by `tests/fixtures/_generate.py` from `contracts/*.json` - do not edit by hand (the *Contradictions* section lives in `tests/fixtures/_docs.py`).\n")
    o.append("This SDK is **unofficial**. This document is the SDK's frozen reading of the upstream reference; where they differ, the upstream page wins.\n")
    o.append("## 1. Provenance\n")
    o.append(
        table(
            ["Item", "Value"],
            [
                ["Retrieved", "2026-12-01"],
                ["Latest upstream changelog entry", "2026-11-29 (photos in chat + embeds + `bot-media` rule + `invalid_embed`)"],
                ["Primary source", f"<{PAGE}> (English; also `?lang=es`, `?lang=pt`)"],
                ["Community bot section", f"<{PAGE}#comunidad>"],
                ["Official examples studied", "`anarchy-bot.ts`, `echo-bot.ts`, `echo_bot.py`, `music-bot.ts`, `music-package.json` under `/developers/bots/sdk/`"],
                ["Terms referenced upstream", "<https://api.anarchyapps.org/tos> (\"Third-party bots\")"],
                ["Method", "A saved copy of the page and a live fetch on the retrieval date were compared: identical apart from link formatting. Third-party implementations (Stella-Anarchy, Katherine-Anarchy) were *not* used as a source of truth."],
                ["Machine-readable form", "`contracts/api-v1.json`, `contracts/errors-v1.json`, `contracts/events-v1.json`, `contracts/rate-limits-v1.json`; synthetic fixtures in `tests/fixtures/`"],
            ],
        )
    )
    o.append("Field `Source` in the tables below is `docs` (the upstream page), `official-ts-client` (visible only in `anarchy-bot.ts`) or `docs+ts`. Nothing is invented: everything else is listed under *Contradictions and incomplete documentation*.\n")

    o.append("## 2. Overview and conventions\n")
    for k, v in api["bot_kinds"].items():
        o.append(f"- **{k.capitalize()} bot**: {v}")
    o.append("- **A bot cannot**: " + "; ".join(api["bot_cannot"]) + ".\n")
    c = api["conventions"]
    o.append(
        table(
            ["Convention", "Value"],
            [
                ["Base URL", f"`{api['base_url']}`"],
                ["Authentication", "`Authorization: Bot anb_...` on every request; token shown once; `401 invalid_token` is the single answer for wrong, rotated, deleted or banned"],
                ["Bodies", "JSON up to 1 MB (`1048576` bytes); raw image bytes for uploads"],
                ["Envelope keys", "`anarchy:statuscode` (0 = success), `anarchy:timestamp`, `anarchy:duration` (string), and on errors `anarchy:message`, `anarchy:error`, `anarchy:field`"],
                ["HTTP status vs `anarchy:statuscode`", "different numbers; branch on `anarchy:error`"],
                ["Identifiers", "chat/message ids: strings of digits; bot, account, event ids: UUIDs; `ndcId`: number"],
                ["Names", "times end in `...Time` (ISO 8601 UTC); lists end in `...List`"],
                ["Request headers", ", ".join(f"`{h}`" for h in c["request_headers"])],
                ["Response headers", ", ".join(f"`{h}`" for h in c["response_headers"])],
                ["Rate limits charged", "before any work, also on refused or replayed requests"],
                ["Versioning promise", c["versioning_promise"]],
            ],
        )
    )

    o.append("## 3. Endpoint inventory\n")
    o.append(
        table(
            ["Operation id", "Method and route", "Who", "Rate rules", "Request body", "Fixtures"],
            [
                [
                    f"`{e['id']}`",
                    f"`{e['method']} {e['path']}`",
                    "/".join(e["who"]),
                    ", ".join(e["rate_rules"]),
                    e["request"]["kind"],
                    len(e["fixtures"]),
                ]
                for e in api["endpoints"]
            ],
        )
    )
    o.append("All routes are relative to `https://api.anarchyapps.org/bot-api/v1`.\n")
    o.append("### Shared shapes\n")
    for name, fields in api["shapes"].items():
        o.append(f"**{name}**\n")
        o.append(field_table(fields))
    for e in api["endpoints"]:
        o.append(endpoint_section(e))

    o.append("## 4. Events\n")
    o.append("Every event carries `type`, `eventId`, `eventTime`, `botId`, `threadId`, `ndcId` (except `ping`, which belongs to no chat). New types and fields may appear: ignore them.\n")
    o.append(
        table(
            ["Type", "Community only", "Extra fields", "Fixture", "Upstream"],
            [
                [
                    f"`{t['type']}`",
                    yn(t["community_only"]),
                    ", ".join(f"`{x['name']}`" + ("" if x["required"] else "?") for x in t["extra_fields"]) or "-",
                    f"`{t['fixture']}`",
                    f"[ev-{t['type']}]({t['source']})",
                ]
                for t in events["types"]
            ],
        )
    )
    o.append("### Common fields\n")
    o.append(field_table(events["common_fields"]))
    for t in events["types"]:
        if t["extra_fields"] or t["notes"]:
            o.append(f"#### `{t['type']}`\n")
            o.append(f"{t['summary']} Receives: {t['receives']}.\n")
            if t["extra_fields"]:
                o.append(field_table(t["extra_fields"]))
            o.extend(f"- {n}" for n in t["notes"])
            o.append("")
    d = events["delivery"]
    o.append("### Delivery\n")
    o.append(
        table(
            ["Topic", "Contract"],
            [
                ["Modes", "; ".join(d["modes"])],
                ["Exclusivity", d["exclusive"]],
                ["Guarantee", d["guarantee"] + " (de-duplicate on the verified body `eventId`)"],
                ["Queue", f"keeps {d['queue']['retention_hours']} h / {d['queue']['max_events']} events per bot; stops filling after {d['queue']['idle_hours_until_stops_filling']} h without a call; page max {d['queue']['page_max']} (default {d['queue']['page_default']}); long poll up to {d['queue']['long_poll_max_seconds']} s"],
                ["Webhook URL rules", d["webhook"]["url_rules"]],
                ["Webhook retries", d["webhook"]["retries"]],
                ["Webhook answer", f"2xx within {d['webhook']['respond_within_seconds']} s; the answer body is not read"],
                ["Dropped", "; ".join(d["webhook"]["dropped"])],
                ["Failure reasons", ", ".join(f"`{r}`" for r in d["webhook"]["failure_reasons"])],
            ],
        )
    )
    o.append("### Webhook request and signature\n")
    o.append(table(["Header", "Meaning"], [[f"`{k}`", v] for k, v in d["webhook"]["request_headers"].items()]))
    s = d["webhook"]["signature"]
    o.append(
        f"Signature: `{s['algorithm']}` over `{s['message']}` ({s['encoding']}), sent as `{s['format']}`; tolerance {s['tolerance_seconds']} s; compare: {s['compare']}. "
        "Synthetic signed vectors: `tests/fixtures/webhook/`.\n"
    )

    o.append("## 5. Rate limits\n")
    o.append("Over a limit: `429` `rate_limited` with `Retry-After` (seconds) and `X-RateLimit-Rule`. " + rates["model"] + "\n")
    o.append(
        table(
            ["Rule", "Scope", "Burst", "Refill", "Cap", "Routes"],
            [
                [
                    f"`{r['name']}`",
                    r["scope"],
                    r["burst"],
                    r["refill_doc"],
                    r["window_doc"],
                    "all routes, per address, before everything" if r["name"] == "bot-api-ip" else "; ".join(f"`{x}`" for x in r["routes"]),
                ]
                for r in rates["rules"]
            ],
        )
    )
    o.append("Other throttles: " + "; ".join(f"**{t['name']}** ({t.get('notes', '')})" for t in rates["other_throttles"]) + "\n")

    o.append("## 6. Errors\n")
    o.append("Branch on `anarchy:error`, never on `anarchy:statuscode` (e.g. `room_not_found`, `room_kicked` and `too_many_rooms` all use 3216).\n")
    classes = errors.get("_sdk_classes", {})
    o.append(
        table(
            ["HTTP", "Code", "`anarchy:error`", "Message", "What to do (upstream)", "Documented on", "SDK exception"],
            [
                [
                    r["http_status"],
                    r["anarchy_status"],
                    f"<a id=\"err-{r['cause']}\"></a>`{r['cause']}`",
                    r["message"],
                    r["what_to_do"],
                    ", ".join(r["documented_on"]) or "(global)",
                    f"`{classes.get(r['cause'], camel(r['cause']))}`",
                ]
                for r in errors["errors"]
            ],
        )
    )

    o.append("## 7. Limits\n")
    o.append(
        table(
            ["Limit (upstream label)", "Documented", "Normalised", "SDK constant"],
            [
                [l["doc_label"], f"{l['doc_value']} {l['doc_unit']}", f"{l['value']} {l['unit']}", f"`Limits.{l['sdk_constant']}`" if l["sdk_constant"] else "-"]
                for l in api["limits"]
            ],
        )
    )

    o.append("## 8. Changelog (as of 2026-12-01)\n")
    o.append(
        "- **2026-11-29** - *New*: photos in chat (`POST /media` then `image` on send; arrives like a person's photo) and embeds (`embed` with title, description, https link, color, author, footer, up to 10 fields, image; optional `content` and buttons; text summary for old apps); new error `invalid_embed`; new rule `bot-media`. *Changed*: `content` no longer required when `image` or `embed` is sent (none of the three still gives `invalid_content`).\n"
        "- **2026-11-12** - *New*: profile almost like a person's (`PATCH /me`: `bio`, `backgroundColor`, `accentColor`, `coverAnimation`, `cover: null`, `gallery`; `PATCH /me {}` reads the profile); `PUT /me/cover`; `POST /me/gallery` (`refId` in `added`); the three images share `bot-icon`. *Changed*: `PATCH /me` and `PUT /me/icon` return `profile` besides `bot`; the public bio always starts with a `🤖 BOT` line.\n"
        "- **2026-11-11** - *New*: polling (`GET /events`, cursor, long polling, `missed`), event ids/times/botId, edit and delete own messages, read one message, `GET /threads/:threadId`, richer `GET /me`, webhook test and failures, `Idempotency-Key`, `anarchy:error`/`anarchy:field`, `X-RateLimit-Rule`, webhook headers `X-Anarchy-Bot-Event-Id`/`-Attempt`, the TS client. *Changed*: new event types reach existing bots (`message.edited`, `message.deleted`, `thread.added`, `thread.removed`, `room.ready`, `room.kicked`); `GET /me` limited by `bot-read`; stricter quote; webhook pause after 10 failures; 503 carries `Retry-After`.\n"
        "- **2026-11-08** - first version: messages with buttons, `GET /me`, `message`/`interaction`/`room.*` events on a signed webhook, community live rooms, profile and picture.\n"
    )

    o.append("## 9. Contradictions and incomplete documentation\n")
    o.append(
        "Everything below is an open question, a contradiction or a gap found while building the contract. Each row records what the SDK does *meanwhile*. "
        "Items marked for live verification should be checked with an explicitly authorised test bot (`pytest -m live_api`); none has been verified against the real service.\n"
    )
    for i, (title, says, decision) in enumerate(UNCERTAINTIES, 1):
        o.append(f"{i}. **{title}.** {says}\n   *SDK handling:* {decision}")
    o.append("")
    o.append("### Not provided by upstream\n")
    o.extend(f"- {x}" for x in NOT_IN_DOCS)
    o.append("")
    return "\n".join(o)


# --------------------------------------------------------------------------------------------- api-coverage.md
COVERAGE = {
    "getMe": ("me()", "client.py / async_client.py (+ `capabilities()`, `threads.list()`, `webhooks.health()` derive from it)", "tests/contract/test_rest_identity.py"),
    "patchMe": (
        "profile.get() (PATCH {}), profile.update(...), set_name, set_status, clear_status, set_command_prefix, set_bio, set_colors, set_cover_animation, remove_cover, reorder_gallery, set_gallery_caption, remove_gallery_image",
        "resources/profile.py",
        "tests/contract/test_rest_profile.py",
    ),
    "putMeIcon": ("profile.set_icon(src)", "resources/profile.py", "tests/contract/test_rest_profile.py"),
    "putMeCover": ("profile.set_cover(src)", "resources/profile.py", "tests/contract/test_rest_profile.py"),
    "postMeGallery": ("profile.add_gallery_image(src)", "resources/profile.py", "tests/contract/test_rest_profile.py"),
    "postMedia": ("media.upload(source), upload_media(source)", "resources/media.py", "tests/contract/test_rest_media.py"),
    "getThread": ("threads.get(thread_id)", "resources/threads.py", "tests/contract/test_rest_threads.py"),
    "getEvents": ("events.poll(...), events.stream(...)", "resources/events.py (+ events/poller.py)", "tests/contract/test_rest_events.py"),
    "postEventsTest": ("events.test(), webhooks.test()", "resources/events.py, resources/webhooks.py", "tests/contract/test_rest_events.py"),
    "getWebhookFailures": ("webhooks.failures(limit=None)", "resources/webhooks.py", "tests/contract/test_rest_webhooks.py"),
    "postMessage": ("messages.send, send_photo, send_embed; send_message(...)", "resources/messages.py", "tests/contract/test_rest_messages.py"),
    "getMessage": ("messages.get(thread_id, message_id); get_message(...)", "resources/messages.py", "tests/contract/test_rest_messages.py"),
    "patchMessage": ("messages.edit, messages.remove_buttons; edit_message(...)", "resources/messages.py", "tests/contract/test_rest_messages.py"),
    "deleteMessage": ("messages.delete(..., missing_ok=False); delete_message(...)", "resources/messages.py", "tests/contract/test_rest_messages.py"),
    "getLiveRooms": ("live.list_rooms()", "resources/live.py", "tests/contract/test_rest_live.py"),
    "postLiveRoomJoin": ("live.join(thread_id)", "resources/live.py", "tests/contract/test_rest_live.py"),
    "postLiveRoomLeave": ("live.leave(thread_id)", "resources/live.py", "tests/contract/test_rest_live.py"),
}
EVENT_CLASSES = {
    "message": "MessageEvent", "message.edited": "MessageEditedEvent", "message.deleted": "MessageDeletedEvent",
    "interaction": "InteractionEvent", "room.join": "RoomJoinEvent", "room.leave": "RoomLeaveEvent",
    "room.speaker": "RoomSpeakerEvent", "room.ready": "RoomReadyEvent", "room.kicked": "RoomKickedEvent",
    "room.end": "RoomEndEvent", "thread.added": "ThreadAddedEvent", "thread.removed": "ThreadRemovedEvent", "ping": "PingEvent",
}


def write_api_coverage(api: dict[str, Any], errors: dict[str, Any], events: dict[str, Any]) -> str:
    o = ["# API coverage matrix\n"]
    o.append("> Generated by `tests/fixtures/_generate.py`. Method names are the frozen names from `docs/architecture.md` section 4.9; the *Status* columns are updated by the lead as work packages land (planned -> implemented -> verified).\n")
    o.append("Both `AsyncAnarchyClient` (awaitable methods) and `AnarchyClient` (blocking methods) expose every row with identical names and signatures. Native Anarchy features are listed in the first table; SDK conveniences are flagged *(SDK)*.\n")
    o.append("## 1. REST operations (17 documented)\n")
    rows = []
    for e in api["endpoints"]:
        m, mod, test = COVERAGE[e["id"]]
        rows.append(
            [
                f"[`{e['id']}`]({e['source']})",
                f"`{e['method']} {e['path']}`",
                "/".join(e["who"]),
                ", ".join(e["rate_rules"]),
                m,
                mod,
                ", ".join(f"`{x}`" for x in e["fixtures"]),
                test + " (planned)",
                "planned",
            ]
        )
    o.append(table(["Operation", "Route", "Bots", "Rate rules", "SDK method (async + sync)", "Module", "Fixtures", "Contract test", "Status"], rows))
    o.append("## 2. Events (13 documented + unknown)\n")
    rows = [
        [f"[`{t['type']}`]({t['source']})", f"`{EVENT_CLASSES[t['type']]}`", "community" if t["community_only"] else "both", f"`{t['fixture']}`", "tests/unit/events/ (planned)", "planned"]
        for t in events["types"]
    ]
    rows.append(["any other `type`", "`UnknownEvent` (keeps the full payload)", "both", "`events/unknown_future_type.json`", "tests/unit/events/ (planned)", "planned"])
    o.append(table(["Event type", "SDK class", "Bots", "Fixture", "Test", "Status"], rows))
    o.append("## 3. Error causes (33 documented + fallback)\n")
    classes = errors.get("_sdk_classes", {})
    rows = [
        [
            f"[`{r['cause']}`](https://api.anarchyapps.org/developers/bots#err-{r['cause']})",
            f"{r['http_status']} / {r['anarchy_status']}",
            f"`{classes.get(r['cause'], camel(r['cause']))}`",
            f"`errors/{r['cause']}.json`",
        ]
        for r in errors["errors"]
    ]
    rows.append(["any other cause", "any", "`UnknownAPIError`", "`errors/_http/unknown_cause__*.json`"])
    o.append(table(["Cause", "HTTP / code", "SDK exception", "Fixture"], rows))
    o.append("Cross-checked automatically: `tests/contract/test_manifests.py` compares `exceptions.ERROR_CLASSES`, `constants.Limits`, `constants.EVENT_TYPES` and `rate_limits.rules.DEFAULT_RULES` against these manifests.\n")
    o.append("## 4. Non-REST contract surface\n")
    o.append(
        table(
            ["Upstream feature", "SDK component", "Native or SDK convenience", "Status"],
            [
                ["`Authorization: Bot` auth", "`auth.py`, `transport/`", "native", "planned"],
                ["Envelope + `anarchy:error` parsing", "`transport/`, `exceptions.py`", "native", "planned"],
                ["Rate rules + `Retry-After` + `X-RateLimit-Rule`", "`rate_limits/`", "native rules; SDK limiter", "planned"],
                ["`Idempotency-Key` / `Idempotent-Replayed`", "`retry/idempotency.py`, `resources/messages.py`", "native header; SDK key management", "planned"],
                ["Long polling + cursor + `missed`", "`events/poller.py`, `storage/` cursor stores", "native; SDK worker", "planned"],
                ["Webhook signature `v1=` HMAC-SHA256", "`webhook/core.py`", "native format; SDK verifier", "planned"],
                ["Webhook retries/duplicates", "`webhook/receiver.py`, `storage/` dedup + queue", "native behaviour; SDK de-duplication", "planned"],
                ["`command` split with the bot prefix", "`events/` (`CommandInfo`)", "native field", "planned"],
                ["Slash/backslash command parsing", "`commands/`", "**SDK convenience** (not native slash commands)", "planned"],
                ["Button interactions", "`events/`, `commands/` router", "native event; SDK router", "planned"],
                ["LiveKit grant, `room.*` events", "`live/`", "native grant; SDK room manager", "planned"],
                ["Media upload (PNG/JPEG/WebP/GIF, 512 KB)", "`media/`, `resources/media.py`", "native; SDK validation/processing/cache", "planned"],
                ["Multi-bot management", "`multibot/`", "**SDK convenience**", "planned"],
            ],
        )
    )
    return "\n".join(o)


# --------------------------------------------------------------------------------------------- known-limitations.md
def write_known_limitations() -> str:
    return """# Known limitations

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
- No native slash-command registration exists upstream: the command framework is **application-level parsing** of public text events (prefix commands `! $ % & * + - = ~ > ;`, optional `/` and `\\` parsing when the bot actually receives the text).
- No exactly-once processing: the SDK offers at-least-once handling with explicit acknowledgement and de-duplication on the verified `eventId`, bounded by the dedup store's capacity/TTL.
- The synchronous client covers REST plus polling iteration; the dispatcher, command framework, multi-bot manager and live-audio helpers are asynchronous only.
- Live audio needs the optional `[live]` extra (LiveKit native wheels) and, for file decoding, an `ffmpeg` binary supplied by the application. Native-wheel availability differs per platform/Python version (see the installation guide when written). The SDK ships **no music provider**; applications are responsible for rights to what they play (upstream terms, \"Third-party bots\").
- Redis-backed rate limiting and storage need the optional `[redis]` extra and a server that supports Lua scripting; cluster mode is not a target of the first release.
- Media processing (resize/convert) needs the optional `[media]` extra (Pillow); without it only validation of already-valid images is possible.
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
"""


# --------------------------------------------------------------------------------------------- entry point
def write_docs(root: Path, api: dict[str, Any], errors: dict[str, Any], events: dict[str, Any], rates: dict[str, Any], index: dict[str, Any]) -> None:
    errors = {**errors, "_sdk_classes": sdk_error_classes(root)}
    docs = root / "docs"
    docs.mkdir(exist_ok=True)
    # docs/api-coverage.md is generated and VERIFIED by scripts/gen_api_coverage.py, and docs/known-limitations.md
    # is maintained by hand since the SDK was built: this fixture generator must not overwrite either of them.
    for name, text in (("upstream-contract.md", write_upstream_contract(api, errors, events, rates)),):
        (docs / name).write_bytes((text.rstrip("\n") + "\n").encode("utf-8"))
