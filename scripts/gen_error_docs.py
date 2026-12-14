"""Generate the "documented causes" table of ``docs/errors.md`` from the code and the contract manifest.

The table lives between the markers ``<!-- BEGIN GENERATED: causes -->`` and ``<!-- END GENERATED: causes -->``.
It is built from ``AnarchyBots.exceptions.ERROR_CLASSES`` and ``contracts/errors-v1.json`` so it cannot drift:
``tests/unit/docs/test_docs_errors.py`` fails when ``docs/errors.md`` is out of date.

    python scripts/gen_error_docs.py --write     # refresh docs/errors.md
    python scripts/gen_error_docs.py --check     # exit 1 if it is stale
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DOC = ROOT / "docs" / "errors.md"
BEGIN = "<!-- BEGIN GENERATED: causes -->"
END = "<!-- END GENERATED: causes -->"

#: What the SDK does for each cause (see docs/retry-and-idempotency.md). Anything not listed: never retried.
RETRY_NOTES = {
    "rate_limited": "**Yes**: waits `Retry-After` (capped by `RetryConfig.max_retry_after`) for every request type, because the server did nothing",
    "unavailable": "Reads, idempotent calls and keyed sends: **yes** (honours `Retry-After`). Other state changes: only with `RetryConfig.retry_unsafe_on_503`, otherwise `DeliveryUncertainError`",
    "internal": "Reads and idempotent calls only. A failed state change raises `DeliveryUncertainError`",
    "image_busy": "**Yes**, even for uploads (upstream: retry in a few seconds)",
    "live_unavailable": "Reads (`live.list_rooms`) yes; `live.join` surfaces it, nothing was done",
}

#: Extra, SDK-specific advice appended to the upstream "what to do".
SDK_HINTS = {
    "invalid_token": "Fix or rotate the token: `bot.replace_token(...)` or a credential provider.",
    "invalid_request": "`exc.field` names the failing field (never its value).",
    "invalid_cursor": "The poller recovers by itself (drops `after`); when polling by hand call without `after`.",
    "webhook_mode": "Terminal for pollers: the SDK stops and raises instead of retrying.",
    "edit_window_closed": "`messages.edit_text_or_remove_buttons()` removes the buttons and tells you to send a new message.",
    "not_editable": "Photos and cards cannot have their text edited.",
    "not_community_bot": "The SDK checks `capabilities()` first when the bot kind is known.",
    "room_kicked": "`exc.retry_after` is the cooldown (30 min); the live helpers enforce it.",
    "too_many_rooms": "At most 3 rooms at a time; the live manager enforces it locally too.",
    "message_not_found": "`messages.delete(..., missing_ok=True)` treats it as success.",
    "invalid_image": "The SDK validates type and size locally first; see `upload_content_type`.",
    "invalid_icon": "The SDK validates type and size locally first.",
    "payload_too_large": "The SDK validates the size locally first (512 KB).",
    "invalid_idempotency_key": "Only possible with your own key: 1-64 of `A-Z a-z 0-9 _ -`.",
    "unavailable": "A deploy is in progress.",
}


def _cell(text: str) -> str:
    return text.replace("|", "\\|").replace("\n", " ").strip()


def render_cause_table() -> str:
    """Markdown table of every documented ``anarchy:error`` cause."""
    from AnarchyBots.exceptions import ERROR_CLASSES

    manifest = json.loads((ROOT / "contracts" / "errors-v1.json").read_text(encoding="utf-8"))
    lines = [
        "| `anarchy:error` | HTTP | Code | Exception | Also a | Retried by the SDK? | What to do |",
        "|---|---|---|---|---|---|---|",
    ]
    for entry in manifest["errors"]:
        cause = entry["cause"]
        cls = ERROR_CLASSES[cause]
        bases = ", ".join(f"`{b.__name__}`" for b in cls.__bases__)
        advice = entry["what_to_do"].rstrip(".") + "."
        if cause in SDK_HINTS:
            advice += " " + SDK_HINTS[cause]
        retry = RETRY_NOTES.get(cause, "No")
        exc_link = f"[`{cls.__name__}`][AnarchyBots.exceptions.{cls.__name__}]"
        lines.append(
            f"| [`{cause}`]({entry['source']}) | {entry['http_status']} | {entry['anarchy_status']} "
            f"| {exc_link} | {bases} | {_cell(retry)} | {_cell(advice)} |"
        )
    return "\n".join(lines)


def render_document(current: str) -> str:
    start = current.index(BEGIN) + len(BEGIN)
    stop = current.index(END)
    return current[:start] + "\n" + render_cause_table() + "\n" + current[stop:]


def main(argv: list[str]) -> int:
    current = DOC.read_text(encoding="utf-8")
    updated = render_document(current)
    if "--write" in argv:
        if updated != current:
            DOC.write_text(updated, encoding="utf-8", newline="\n")
            print("docs/errors.md updated")
        return 0
    if updated != current:
        print("docs/errors.md is stale: run python scripts/gen_error_docs.py --write")
        return 1
    print("docs/errors.md is up to date")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
