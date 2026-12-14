"""Generate (and verify) ``docs/api-coverage.md``.

The matrix is *derived*, never hand-edited: every row is checked against the real code and the real tests.

* REST: each documented endpoint (``contracts/api-v1.json``) is mapped to SDK methods that must exist on BOTH
  :class:`~AnarchyBots.AsyncAnarchyClient` (awaitable) and :class:`~AnarchyBots.AnarchyClient` (blocking) with
  identical parameters; every response fixture of the operation must have a case in the contract test, and at
  least one unit/integration test must call a mapped method.
* Events: the fixture of each documented type must parse into its own typed class (never ``UnknownEvent``).
* Errors: every documented cause must have its own exception class (never ``UnknownAPIError``) that
  ``error_from_response`` really returns for the cause's fixture, with the documented HTTP/anarchy status.
* Rate rules: the SDK's ``DEFAULT_RULES`` and endpoint routing must equal ``contracts/rate-limits-v1.json``.
* Non-REST surface: the named modules must exist and have tests.

Status words: ``verified`` = implemented on both clients AND test evidence found by this script;
``implemented`` = present but evidence incomplete; ``MISSING`` = not there. ``verified`` means *tests exist and
cover it*, not that the last run passed.

Usage::

    python scripts/gen_api_coverage.py            # rewrite docs/api-coverage.md
    python scripts/gen_api_coverage.py --check    # exit 1 if the file is stale or any row is not verified
"""

from __future__ import annotations

import asyncio
import inspect
import json
import re
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
CONTRACTS = ROOT / "contracts"
FIXTURES = ROOT / "tests" / "fixtures"
DOC = ROOT / "docs" / "api-coverage.md"
ANCHOR = "https://api.anarchyapps.org/developers/bots"


@dataclass(frozen=True)
class SdkOp:
    """Where an endpoint lives in the SDK."""

    methods: tuple[
        str, ...
    ]  # dotted names that ARE the endpoint (namespace.method or client-level)
    also: tuple[str, ...] = ()  # convenience/derived entry points (also verified to exist)
    module: str = ""


# Names follow docs/architecture.md section 4.9 and the actual code (checked by introspection below).
SDK_MAP: dict[str, SdkOp] = {
    "getMe": SdkOp(
        ("me",),
        ("capabilities", "threads.list", "webhooks.health"),
        "client.py / async_client.py, capabilities.py",
    ),
    "patchMe": SdkOp(
        (
            "profile.get",
            "profile.update",
            "profile.set_name",
            "profile.set_status",
            "profile.clear_status",
            "profile.set_command_prefix",
            "profile.set_bio",
            "profile.set_colors",
            "profile.set_cover_animation",
            "profile.remove_cover",
            "profile.reorder_gallery",
            "profile.set_gallery_caption",
            "profile.remove_gallery_image",
        ),
        (),
        "resources/profile.py",
    ),
    "putMeIcon": SdkOp(("profile.set_icon",), (), "resources/profile.py"),
    "putMeCover": SdkOp(("profile.set_cover",), (), "resources/profile.py"),
    "postMeGallery": SdkOp(("profile.add_gallery_image",), (), "resources/profile.py"),
    "postMedia": SdkOp(("media.upload",), ("upload_media",), "resources/media.py"),
    "getThread": SdkOp(("threads.get",), (), "resources/threads.py"),
    "getEvents": SdkOp(
        ("events.poll", "events.stream"), (), "resources/events.py, events/poller.py"
    ),
    "postEventsTest": SdkOp(
        ("events.test",), ("webhooks.test",), "resources/events.py, resources/webhooks.py"
    ),
    "getWebhookFailures": SdkOp(("webhooks.failures",), (), "resources/webhooks.py"),
    "postMessage": SdkOp(
        ("messages.send", "messages.send_photo", "messages.send_embed", "messages.reply"),
        ("send_message",),
        "resources/messages.py",
    ),
    "getMessage": SdkOp(("messages.get",), ("get_message",), "resources/messages.py"),
    "patchMessage": SdkOp(
        ("messages.edit", "messages.remove_buttons", "messages.edit_text_or_remove_buttons"),
        ("edit_message",),
        "resources/messages.py",
    ),
    "deleteMessage": SdkOp(("messages.delete",), ("delete_message",), "resources/messages.py"),
    "getLiveRooms": SdkOp(("live.list_rooms",), (), "resources/live.py"),
    "postLiveRoomJoin": SdkOp(("live.join",), (), "resources/live.py"),
    "postLiveRoomLeave": SdkOp(("live.leave",), (), "resources/live.py"),
}

#: methods whose signatures intentionally differ by flavour (async iterator + async callbacks vs a blocking
#: iterator with sync callbacks and an extra ``should_stop``): every async parameter must exist on the sync one
PARITY_SUBSET = frozenset({"events.stream"})

#: test files that call the REST methods (unit + integration evidence)
REST_TEST_GLOBS = ("tests/integration/rest/*.py", "tests/unit/resources/*.py")
CONTRACT_TEST = "tests/contract/test_rest_endpoints.py"
ERROR_TEST = "tests/contract/test_rest_errors.py"

#: non-REST contract surface: (feature, native/SDK, (paths that must exist), (test globs that must match))
NON_REST: tuple[tuple[str, str, tuple[str, ...], tuple[str, ...]], ...] = (
    (
        "`Authorization: Bot` auth, token never in URL/logs",
        "native header; SDK secret handling",
        ("AnarchyBots/auth.py", "AnarchyBots/transport"),
        ("tests/unit/config/test_auth_*.py", "tests/security/transport/*.py"),
    ),
    (
        "Envelope + `anarchy:error` parsing, one exception per cause",
        "native; SDK exceptions",
        ("AnarchyBots/exceptions.py", "AnarchyBots/transport/parsing.py"),
        ("tests/unit/kernel/test_exceptions_*.py", "tests/contract/test_rest_errors.py"),
    ),
    (
        "Rate rules + `Retry-After` + `X-RateLimit-Rule`",
        "native rules; SDK limiter (memory + Redis)",
        ("AnarchyBots/rate_limits",),
        ("tests/unit/rate_limits/*.py",),
    ),
    (
        "`Idempotency-Key` / `Idempotent-Replayed`",
        "native header; SDK key management + retry rules",
        ("AnarchyBots/retry/idempotency.py", "AnarchyBots/resources/messages.py"),
        ("tests/unit/retry/*.py", "tests/integration/rest/*.py"),
    ),
    (
        "Long polling + cursor + `missed`",
        "native; SDK poller, cursor stores, lease",
        ("AnarchyBots/events/poller.py", "AnarchyBots/storage"),
        ("tests/unit/events/test_events_poller*.py", "tests/unit/storage/*.py"),
    ),
    (
        "Webhook signature `v1=` HMAC-SHA256, replay window, dedup",
        "native format; SDK verifier + receiver + router",
        ("AnarchyBots/webhook/verify.py", "AnarchyBots/webhook/receiver.py"),
        ("tests/unit/webhook/*.py", "tests/security/webhook/*.py"),
    ),
    (
        "`command` split with the bot prefix; `trigger`",
        "native fields",
        ("AnarchyBots/events/types.py",),
        ("tests/unit/events/*.py",),
    ),
    (
        "Slash/backslash command parsing",
        "**SDK convenience** (application-level parsing, not native slash commands)",
        ("AnarchyBots/commands",),
        ("tests/unit/commands/*.py", "tests/security/commands/*.py"),
    ),
    (
        "Button interactions",
        "native event; SDK router with fail-closed authorisation",
        ("AnarchyBots/commands/interactions.py",),
        ("tests/unit/commands/test_commands_interactions.py",),
    ),
    (
        "LiveKit grant, `room.*` events",
        "native grant/events; SDK room state machine + audio",
        ("AnarchyBots/live",),
        ("tests/unit/live/*.py", "tests/security/live/*.py"),
    ),
    (
        "Media upload (PNG/JPEG/WebP/GIF, 512 KB)",
        "native; SDK validation, processing, cache, URL guard",
        ("AnarchyBots/media", "AnarchyBots/resources/media.py"),
        ("tests/unit/media/*.py", "tests/security/media/*.py"),
    ),
    (
        "Multi-bot management",
        "**SDK convenience**",
        ("AnarchyBots/multibot",),
        ("tests/unit/multibot/*.py", "tests/integration/multibot/*.py"),
    ),
)


@dataclass
class Report:
    rest: list[list[str]] = field(default_factory=list)
    events: list[list[str]] = field(default_factory=list)
    errors: list[list[str]] = field(default_factory=list)
    rules: list[list[str]] = field(default_factory=list)
    non_rest: list[list[str]] = field(default_factory=list)
    problems: list[str] = field(default_factory=list)  # anything not "verified"
    counts: dict[str, tuple[int, int]] = field(default_factory=dict)  # section -> (verified, total)


# --------------------------------------------------------------------------------------------- helpers
def _load(name: str) -> Any:
    return json.loads((CONTRACTS / f"{name}.json").read_text(encoding="utf-8"))


def _fixture(rel: str) -> Any:
    return json.loads((FIXTURES / rel).read_text(encoding="utf-8"))


def _text(rel: str) -> str:
    return (ROOT / rel).read_text(encoding="utf-8")


def _files(globs: tuple[str, ...]) -> list[Path]:
    found: list[Path] = []
    for pattern in globs:
        found.extend(sorted(ROOT.glob(pattern)))
    return [p for p in found if p.is_file() and p.name != "__init__.py"]


def _rel(path: Path) -> str:
    return path.relative_to(ROOT).as_posix()


def _resolve(obj: Any, dotted: str) -> Any:
    for part in dotted.split("."):
        obj = getattr(obj, part)
    return obj


def _shape(fn: Any) -> tuple[tuple[str, str, str, str], ...]:
    """Parameters of a callable (names, kinds, defaults, annotations): equal on both clients."""
    sig = inspect.signature(fn)
    return tuple(
        (p.name, p.kind.name, repr(p.default), str(p.annotation)) for p in sig.parameters.values()
    )


def _make_clients() -> tuple[Any, Any, Any]:
    """Build one client of each flavour on the in-process fake server (no network)."""
    from AnarchyBots import AnarchyClient, AsyncAnarchyClient
    from AnarchyBots.testing import FakeAnarchyServer

    server = FakeAnarchyServer()
    bot = server.create_bot(kind="community", name="coverage")
    aclient = AsyncAnarchyClient(bot.token, httpx_transport=server.async_transport())
    sclient = AnarchyClient(bot.token, httpx_transport=server.sync_transport())
    return aclient, sclient, server


def _close(aclient: Any, sclient: Any) -> None:
    sclient.close()
    asyncio.run(aclient.aclose())


def _flavour(fn: Any, *, is_async_client: bool) -> str:
    if inspect.isasyncgenfunction(fn):
        return "async iterator"
    if inspect.iscoroutinefunction(fn):
        return "awaitable"
    return "blocking" if not is_async_client else "callable"


def _table(headers: list[str], rows: list[list[str]]) -> str:
    out = ["| " + " | ".join(headers) + " |", "|" + "|".join("---" for _ in headers) + "|"]
    out.extend("| " + " | ".join(r) + " |" for r in rows)
    return "\n".join(out) + "\n"


# --------------------------------------------------------------------------------------------- sections
def _rest(report: Report, aclient: Any, sclient: Any) -> None:
    api = _load("api-v1")
    index = _fixture("index.json")["operations"]
    contract_text = _text(CONTRACT_TEST)
    unit_files = _files(REST_TEST_GLOBS)
    unit_texts = {_rel(p): p.read_text(encoding="utf-8") for p in unit_files}
    ids = [e["id"] for e in api["endpoints"]]
    for stale in sorted(set(SDK_MAP) - set(ids)):
        report.problems.append(f"SDK_MAP names an endpoint that is not in api-v1.json: {stale}")
    verified = 0
    for ep in api["endpoints"]:
        op_id = ep["id"]
        sdk = SDK_MAP.get(op_id)
        if sdk is None:
            report.problems.append(f"{op_id}: no SDK mapping")
            report.rest.append(
                [f"`{op_id}`", f"`{ep['endpoint']}`", "", "", "-", "-", "-", "-", "-", "MISSING"]
            )
            continue
        notes: list[str] = []
        shown: list[str] = []
        for dotted in (*sdk.methods, *sdk.also):
            try:
                a_fn = _resolve(aclient, dotted)
                s_fn = _resolve(sclient, dotted)
            except AttributeError:
                notes.append(f"{dotted} missing on a client")
                continue
            if dotted in PARITY_SUBSET:
                a_names = {n for n, *_ in _shape(a_fn)}
                s_names = {n for n, *_ in _shape(s_fn)}
                if not a_names <= s_names:
                    notes.append(
                        f"{dotted}: parameters of the async client are not all on the sync one"
                    )
            elif _shape(a_fn) != _shape(s_fn):
                notes.append(f"{dotted}: signatures differ between the clients")
            # async client: awaitable or async iterator (events.stream); sync client: plain blocking call or
            # blocking iterator
            if (
                _flavour(a_fn, is_async_client=True) in {"blocking", "callable"}
                or _flavour(s_fn, is_async_client=False) != "blocking"
            ):
                notes.append(f"{dotted}: unexpected call flavour")
            tag = " *(SDK)*" if dotted in sdk.also else ""
            shown.append(f"`{dotted}`{tag}")
        fixtures = [Path(p).stem for p in index.get(op_id, {}).get("responses", [])]
        uncovered = [
            s
            for s in fixtures
            if not re.search(rf'^\s*"{re.escape(s)}":', contract_text, re.MULTILINE)
        ]
        if not fixtures:
            notes.append("no fixtures")
        if uncovered:
            notes.append("fixtures without a contract case: " + ", ".join(uncovered))
        evidence: list[str] = []
        for rel, text in unit_texts.items():
            for dotted in sdk.methods:
                head, _, tail = dotted.rpartition(".")
                call = (
                    rf"\b{re.escape(head)}\.{re.escape(tail)}\("
                    if head
                    else rf"\.{re.escape(tail)}\("
                )
                # the flavour-agnostic test wrapper also drives methods by their dotted name as a string
                named = rf"[\"']{re.escape(dotted)}[\"']"
                if re.search(call, text) or re.search(named, text):
                    evidence.append(rel)
                    break
        if not evidence:
            notes.append("no unit/integration test calls a mapped method")
        status = (
            "verified"
            if not notes
            else ("implemented" if not any("missing" in n for n in notes) else "MISSING")
        )
        if notes:
            report.problems.append(f"{op_id}: " + "; ".join(notes))
        else:
            verified += 1
        report.rest.append(
            [
                f"[`{op_id}`]({ep['source']})",
                f"`{ep['endpoint']}`",
                "/".join(ep["who"]),
                ", ".join(ep["rate_rules"]),
                "<br>".join(shown),
                sdk.module,
                f"{len(fixtures) - len(uncovered)}/{len(fixtures)} fixtures in `{CONTRACT_TEST.rsplit('/', 1)[1]}`",
                ", ".join(f"`{e.removeprefix('tests/')}`" for e in evidence[:3]) or "-",
                status + (f" ({'; '.join(notes)})" if notes else ""),
            ]
        )
    report.counts["REST operations"] = (verified, len(api["endpoints"]))


def _events(report: Report) -> None:
    from AnarchyBots.events.types import EVENT_CLASSES, UnknownEvent, parse_event

    spec = _load("events-v1")
    event_tests = _files(("tests/unit/events/*.py", "tests/security/events/*.py"))
    blob = "\n".join(p.read_text(encoding="utf-8") for p in event_tests)
    verified = 0
    for t in spec["types"]:
        etype = t["type"]
        cls = EVENT_CLASSES.get(etype)
        notes: list[str] = []
        if cls is None:
            notes.append("no typed class")
        else:
            event = parse_event(_fixture(t["fixture"]))
            if isinstance(event, UnknownEvent) or type(event) is not cls:
                notes.append(f"fixture parses to {type(event).__name__}")
            if cls.__name__ not in blob:
                notes.append("no test names the class")
        if not (FIXTURES / t["fixture"]).is_file():
            notes.append("fixture missing")
        verified += not notes
        if notes:
            report.problems.append(f"event {etype}: " + "; ".join(notes))
        report.events.append(
            [
                f"[`{etype}`]({t['source']})",
                f"`{cls.__name__ if cls else '?'}`",
                "community" if t["community_only"] else "both",
                f"`{t['fixture']}`",
                "`tests/unit/events/`",
                "verified" if not notes else "; ".join(notes),
            ]
        )
    unknown = parse_event({"type": "future.type", "eventId": "e", "eventTime": "t", "botId": "b"})
    ok = isinstance(unknown, UnknownEvent)
    verified += ok
    if not ok:
        report.problems.append("unknown event types are not parsed into UnknownEvent")
    report.events.append(
        [
            "any other `type`",
            "`UnknownEvent` (keeps the full payload)",
            "both",
            "`events/unknown_future_type.json`",
            "`tests/unit/events/`",
            "verified" if ok else "MISSING",
        ]
    )
    report.counts["Event types"] = (verified, len(spec["types"]) + 1)


def _errors(report: Report) -> None:
    from AnarchyBots.constants import ERROR_TABLE
    from AnarchyBots.exceptions import ERROR_CLASSES, UnknownAPIError, error_from_response

    spec = _load("errors-v1")
    err_test_exists = (ROOT / ERROR_TEST).is_file()
    seen_classes: dict[type, str] = {}
    verified = 0
    for row in spec["errors"]:
        cause = row["cause"]
        cls = ERROR_CLASSES.get(cause)
        notes: list[str] = []
        if cls is None or issubclass(cls, UnknownAPIError):
            notes.append("no dedicated exception class")
        else:
            if cls in seen_classes:
                notes.append(f"class shared with {seen_classes[cls]}")
            seen_classes[cls] = cause
            fx = _fixture(f"errors/{cause}.json")["response"]
            err = error_from_response(
                http_status=fx["status"],
                body=fx["body"],
                headers=fx.get("headers", {}),
                method="GET",
                endpoint="GET /me",
            )
            if type(err) is not cls:
                notes.append(f"error_from_response gives {type(err).__name__}")
            if err.cause != cause:
                notes.append("cause not preserved")
        if ERROR_TABLE.get(cause) != (row["http_status"], row["anarchy_status"]):
            notes.append("status pair differs from constants.ERROR_TABLE")
        if not err_test_exists:
            notes.append("contract test file missing")
        verified += not notes
        if notes:
            report.problems.append(f"error {cause}: " + "; ".join(notes))
        report.errors.append(
            [
                f"[`{cause}`]({ANCHOR}#err-{cause})",
                f"{row['http_status']} / {row['anarchy_status']}",
                f"`{cls.__name__ if cls else '?'}`",
                f"`errors/{cause}.json`",
                "verified" if not notes else "; ".join(notes),
            ]
        )
    unknown = error_from_response(
        http_status=418, body={"anarchy:error": "some_future_cause"}, headers={}
    )
    ok = isinstance(unknown, UnknownAPIError) and unknown.cause == "some_future_cause"
    verified += ok
    if not ok:
        report.problems.append("an unknown cause does not map to UnknownAPIError")
    report.errors.append(
        [
            "any other cause",
            "any",
            "`UnknownAPIError`",
            "`errors/_http/unknown_cause__*.json`",
            "verified" if ok else "MISSING",
        ]
    )
    report.counts["Error causes"] = (verified, len(spec["errors"]) + 1)


def _rules(report: Report) -> None:
    from AnarchyBots.rate_limits.rules import DEFAULT_RULES, RuleRegistry

    spec = _load("rate-limits-v1")
    registry = RuleRegistry()
    by_endpoint: dict[str, list[str]] = {k: list(v) for k, v in spec["endpoint_rules"].items()}
    rule_tests = bool(_files(("tests/unit/rate_limits/*.py",)))
    verified = 0
    for row in spec["rules"]:
        name = row["name"]
        rule = DEFAULT_RULES.get(name)
        notes: list[str] = []
        if rule is None:
            notes.append("rule missing from DEFAULT_RULES")
        else:
            if (rule.burst, round(rule.refill_interval, 6)) != (
                row["burst"],
                round(row["refill_interval_seconds"], 6),
            ):
                notes.append("burst/refill differ from the manifest")
            if (rule.window_cap, rule.window_seconds) != (row["window_cap"], row["window_seconds"]):
                notes.append("window cap differs from the manifest")
            routed = sorted(e for e, names in by_endpoint.items() if name in names)
            if (
                name != "bot-api-ip"
                and sorted(e for e in by_endpoint if name in registry.rules_for(e)) != routed
            ):
                notes.append("endpoint routing differs from the manifest")
        if not rule_tests:
            notes.append("no rate-limit tests")
        verified += not notes
        if notes:
            report.problems.append(f"rule {name}: " + "; ".join(notes))
        report.rules.append(
            [
                f"`{name}`",
                f"{row['burst']} burst, {row['refill_doc']}, {row['window_doc']}",
                row["scope"],
                ", ".join(f"`{r}`" for r in row["routes"][:3])
                + (" ..." if len(row["routes"]) > 3 else ""),
                "verified" if not notes else "; ".join(notes),
            ]
        )
    report.counts["Rate rules"] = (verified, len(spec["rules"]))


def _non_rest(report: Report) -> None:
    verified = 0
    for feature, kind, paths, globs in NON_REST:
        missing = [p for p in paths if not (ROOT / p).exists()]
        tests = _files(globs)
        notes = [f"missing: {', '.join(missing)}"] if missing else []
        if not tests:
            notes.append("no tests found")
        verified += not notes
        if notes:
            report.problems.append(f"{feature}: " + "; ".join(notes))
        report.non_rest.append(
            [
                feature,
                ", ".join(f"`{p.removeprefix('AnarchyBots/')}`" for p in paths),
                kind,
                f"{len(tests)} test file(s)",
                "verified" if not notes else "; ".join(notes),
            ]
        )
    report.counts["Non-REST surface"] = (verified, len(NON_REST))


# --------------------------------------------------------------------------------------------- rendering
def build_report() -> Report:
    report = Report()
    aclient, sclient, _server = _make_clients()
    try:
        _rest(report, aclient, sclient)
    finally:
        _close(aclient, sclient)
    _events(report)
    _errors(report)
    _rules(report)
    _non_rest(report)
    return report


def render(report: Report) -> str:
    out = ["# API coverage matrix\n"]
    out.append(
        "> **Generated** by `scripts/gen_api_coverage.py` and checked by `tests/contract/test_api_coverage.py`: "
        "do not edit by hand. Every row is verified against the real code and tests; a row only says "
        "`verified` when this script found the evidence listed in it.\n"
    )
    out.append(
        "*Status words:* **verified** = present on both clients with identical parameters (or the class/rule/"
        "module exists) **and** tests that cover it exist; **implemented** = present but the evidence is "
        "incomplete; **MISSING** = absent. `verified` means *covered by tests*, not that the last run passed.\n"
    )
    out.append(
        "`AsyncAnarchyClient` methods are awaitable (`events.stream` is an async iterator) and `AnarchyClient` "
        "methods block; both expose every row below with identical names and parameters. Methods marked "
        "*(SDK)* are SDK conveniences built on the native endpoint.\n"
    )
    out.append("## Summary\n")
    out.append(
        _table(
            ["Area", "Verified", "Total"],
            [[name, str(v), str(t)] for name, (v, t) in report.counts.items()],
        )
    )
    out.append("## 1. REST operations (17 documented)\n")
    out.append(
        _table(
            [
                "Operation",
                "Route",
                "Bots",
                "Rate rules",
                "SDK methods (both clients)",
                "Module",
                "Contract tests",
                "Unit / integration tests",
                "Status",
            ],
            report.rest,
        )
    )
    out.append("## 2. Events (13 documented + unknown)\n")
    out.append(
        _table(["Event type", "SDK class", "Bots", "Fixture", "Test", "Status"], report.events)
    )
    out.append("## 3. Error causes (33 documented + fallback)\n")
    out.append(
        _table(["Cause", "HTTP / code", "SDK exception", "Fixture", "Status"], report.errors)
    )
    out.append(
        "Mapping is by the stable `anarchy:error` cause, never by status code: several causes share a code "
        "(for example `room_not_found`, `room_kicked`, `too_many_rooms`).\n"
    )
    out.append("## 4. Rate rules (11 documented)\n")
    out.append(
        _table(["Rule", "Upstream limits", "Scope", "Routes (first 3)", "Status"], report.rules)
    )
    out.append("## 5. Non-REST contract surface\n")
    out.append(
        _table(
            ["Upstream feature", "SDK components", "Native or SDK convenience", "Tests", "Status"],
            report.non_rest,
        )
    )
    if report.problems:
        out.append("## Gaps\n")
        out.extend(f"- {p}\n" for p in report.problems)
    else:
        out.append("## Gaps\n\nNone: every row above is verified.\n")
    return "\n".join(out).rstrip("\n") + "\n"


def main(argv: list[str] | None = None) -> int:
    args = sys.argv[1:] if argv is None else argv
    report = build_report()
    text = render(report)
    if "--check" in args:
        current = DOC.read_text(encoding="utf-8") if DOC.exists() else ""
        if current != text:
            print("docs/api-coverage.md is stale: run `python scripts/gen_api_coverage.py`")
            return 1
        if report.problems:
            print("not every row is verified:\n  - " + "\n  - ".join(report.problems))
            return 1
        print("api-coverage.md is current and every row is verified")
        return 0
    DOC.write_bytes(text.encode("utf-8"))
    print(
        f"wrote {DOC.relative_to(ROOT)}: "
        + ", ".join(f"{k} {v}/{t}" for k, (v, t) in report.counts.items())
    )
    for problem in report.problems:
        print(f"  gap: {problem}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
