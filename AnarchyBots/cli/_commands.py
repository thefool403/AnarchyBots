"""Implementations of the ``anarchy-bot`` sub-commands.

Every command receives ``(args, ctx, out)`` and returns the process exit status
(0 success, 1 failure, 2 usage error via :class:`CliUsageError`). Rules shared by all of them:

* the CLI is **read-only** except ``webhook-test`` (``POST /events/test``), which needs an explicit
  ``--yes`` / interactive confirmation and says what it will do first, and ``serve``, which starts a local
  webhook server (and, with ``--tunnel ngrok``, a public tunnel) and only logs what arrives; no command
  ever sends a chat message, edits a profile or joins a room;
* chat text and nicknames are hidden unless ``--show-content`` is given, and all server-supplied text is
  sanitised before it reaches the terminal (:func:`~AnarchyBots.cli._output.safe_text`);
* secrets are never printed (:class:`~AnarchyBots.cli._output.Printer` scrubs every line).
"""

from __future__ import annotations

import asyncio
import importlib.util
import platform
import subprocess  # nosec B404 - only runs pip/python with a fixed argument list, never a shell
import sys
import time
from dataclasses import asdict, dataclass
from email.utils import parsedate_to_datetime
from typing import TYPE_CHECKING, Any, Final, cast

from AnarchyBots import _updates as updates
from AnarchyBots._version import __version__
from AnarchyBots.auth import looks_like_bot_token, validate_token
from AnarchyBots.capabilities import BotCapabilities
from AnarchyBots.cli._context import (
    CliUsageError,
    build_config,
    is_tty,
    resolve_secret,
    resolve_token,
)
from AnarchyBots.cli._errors import describe_error
from AnarchyBots.cli._output import mask_url, prune_wire, safe_text
from AnarchyBots.config import ClientConfig
from AnarchyBots.events import UnknownEvent
from AnarchyBots.exceptions import AnarchyError, ConfigurationError
from AnarchyBots.utils.sentinel import UNSET
from AnarchyBots.webhook.serve import (
    DELIVERY_HINTS,
    ServeConsole,
    describe_missing_setup,
    serve_webhook,
)

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping, Sequence
    from datetime import datetime

    from AnarchyBots.cli._context import CliContext
    from AnarchyBots.cli._output import Printer
    from AnarchyBots.client import AnarchyClient
    from AnarchyBots.events import Event
    from AnarchyBots.events.poller import MissedEvents, PollerError
    from AnarchyBots.models import BotIdentity
    from AnarchyBots.transport.hooks import ResponseInfo
    from AnarchyBots.webhook.tunnel import Tunnel

__all__ = ["COMMANDS", "Check"]

#: Event keys that carry chat text or personal data; removed from output unless ``--show-content``.
_CONTENT_KEYS: Final = frozenset({"content", "text", "args", "nickname", "mentions"})
#: The only keys printed for an event type this SDK does not know (its payload is untrusted).
_UNKNOWN_EVENT_KEYS: Final = ("type", "eventId", "eventTime", "botId", "threadId", "ndcId")
#: optional dependency extras -> (module, human description)
_EXTRAS: Final = (
    ("http2", "h2", "HTTP/2"),
    ("webhook", "starlette", "webhook receivers (Starlette)"),
    ("serve", "uvicorn", "local webhook server for `serve`"),
    ("ngrok", "pyngrok", "public URL through ngrok for `serve`"),
    ("fastapi", "fastapi", "FastAPI webhook router"),
    ("flask", "flask", "Flask webhook blueprint"),
    ("redis", "redis", "Redis rate limits / storage"),
    ("live", "livekit", "community live audio"),
    ("media", "PIL", "image resizing (Pillow)"),
    ("observability", "prometheus_client", "Prometheus metrics"),
    ("cli", "rich", "rich tables"),
)


def _ts(value: datetime | None) -> str | None:
    return None if value is None else value.isoformat().replace("+00:00", "Z")


def _open(
    args: Any,
    ctx: CliContext,
    out: Printer,
    *,
    long_poll_wait: int = 0,
    hooks: Sequence[object] = (),
) -> AnarchyClient:
    """Resolve configuration and token (in that order) and build the client; nothing is sent yet."""
    config = build_config(args, long_poll_wait=long_poll_wait)
    token = resolve_token(args, ctx)
    out.add_secret(token.reveal())
    return ctx.client_factory(token, config, hooks)


def _identity_wire(identity: BotIdentity) -> dict[str, Any]:
    """``GET /me`` as JSON, with the webhook URL reduced to scheme://host (routes may hold a token)."""
    wire: dict[str, Any] = identity.to_wire()
    bot = wire.get("bot")
    if isinstance(bot, dict) and bot.get("webhookUrl"):  # pyright: ignore[reportUnknownMemberType]
        bot["webhookUrl"] = mask_url(bot["webhookUrl"])  # pyright: ignore[reportUnknownArgumentType]
    return wire


def _webhook_text(identity: BotIdentity) -> str:
    url = mask_url(identity.bot.webhook_url)
    health = identity.webhook
    if url is None and health is None:
        return "none (events by polling)"
    parts = [url or "configured"]
    if health is not None:
        parts.append("PAUSED" if health.paused else "active")
        parts.append(f"failure streak {health.failure_streak}")
        if health.last_failure_reason:
            parts.append(f"last failure: {safe_text(health.last_failure_reason, 60)}")
    return ", ".join(parts)


# --------------------------------------------------------------------------- me / threads / capabilities


def cmd_me(args: Any, ctx: CliContext, out: Printer) -> int:
    """``GET /me``: the bot, its chats and its webhook health."""
    with _open(args, ctx, out) as client:
        identity = client.me()
    if out.json_mode:
        out.json(_identity_wire(identity))
        return 0
    bot = identity.bot
    out.kv(
        [
            ("Bot", bot.name),
            ("Bot id", bot.bot_id),
            ("Kind", bot.kind),
            ("Events mode", bot.events_mode),
            ("Command prefix", bot.command_prefix),
            ("Status text", bot.status_text),
            ("Reads all messages", bot.read_all_messages),
            ("Created", _ts(bot.created_time)),
            ("Chats", len(identity.threads)),
            ("Webhook", _webhook_text(identity)),
        ]
    )
    return 0


def cmd_threads(args: Any, ctx: CliContext, out: Printer) -> int:
    """The chats the bot is in (``threadList`` of ``GET /me``, at most 200)."""
    with _open(args, ctx, out) as client:
        threads = client.threads.list()
    if out.json_mode:
        out.json([thread.to_wire() for thread in threads])
        return 0
    if not threads:
        out.out("The bot is not in any chat yet. Add it by its botId in a public chat's details.")
        return 0
    out.table(
        ["THREAD", "COMMUNITY", "TITLE", "ADDED"],
        [[t.thread_id, t.ndc_id, safe_text(t.title, 60), _ts(t.added_time)] for t in threads],
    )
    return 0


def cmd_capabilities(args: Any, ctx: CliContext, out: Printer) -> int:
    """What this bot may do, derived from ``GET /me``."""
    with _open(args, ctx, out) as client:
        caps = client.capabilities()
    data = asdict(caps)
    if out.json_mode:
        out.json(data)
        return 0
    out.kv(list(data.items()))
    return 0


# --------------------------------------------------------------------------- events


def _event_view(event: Event, show_content: bool) -> dict[str, Any]:
    """The event as JSON-ready data; chat text and nicknames are dropped unless asked for."""
    wire: dict[str, Any] = event.to_wire()
    if isinstance(event, UnknownEvent):
        keys = _UNKNOWN_EVENT_KEYS if not show_content else tuple(wire)
        return {k: wire[k] for k in keys if k in wire}
    return wire if show_content else prune_wire(wire, _CONTENT_KEYS)


def _obj(value: object) -> dict[str, Any]:
    """``value`` if it is a JSON object, else ``{}`` (event views are untrusted JSON)."""
    return cast("dict[str, Any]", value) if isinstance(value, dict) else {}


def _event_row(view: Mapping[str, Any], *, show_content: bool) -> list[str]:
    """[time, type, thread, details] for one event view.

    Every value that came from the server (including ids, command names and button ids, which a chat
    member can influence) goes through :func:`safe_text`, so a row is safe to print as-is, in table
    mode and in ``--follow`` mode alike.
    """
    parts: list[str] = []
    msg = _obj(view.get("message"))
    message_id = msg.get("messageId") or view.get("messageId")
    if message_id:
        parts.append(f"msg={safe_text(message_id, 24)}")
    if view.get("trigger"):
        parts.append(f"trigger={safe_text(view['trigger'], 24)}")
    command_name = _obj(view.get("command")).get("name")
    if command_name:
        parts.append(f"cmd={safe_text(command_name, 32)}")
    if view.get("buttonId"):
        parts.append(f"button={safe_text(view['buttonId'], 40)}")
    for holder in (_obj(view.get("user")), _obj(msg.get("author"))):
        uid = holder.get("uid")
        if uid:
            parts.append(f"user={safe_text(str(uid)[:8])}")
        nickname = holder.get("nickname")
        if show_content and nickname:
            parts.append(f"nick={safe_text(nickname, 24)}")
    if view.get("retryAfter") is not None:
        parts.append(f"retryAfter={safe_text(view['retryAfter'], 12)}")
    title = _obj(view.get("thread")).get("title")
    if title:
        parts.append(f"title={safe_text(title, 40)}")
    content = msg.get("content")
    if show_content and content:
        parts.append(f'text="{safe_text(content, 80)}"')
    return [
        safe_text(view.get("eventTime")),
        safe_text(view.get("type")),
        safe_text(view.get("threadId")),
        " ".join(parts),
    ]


def _emit_event(out: Printer, event: Event, show_content: bool) -> None:
    view = _event_view(event, show_content)
    if out.json_mode:
        out.jsonl(view)
    else:
        out.out("  ".join(_event_row(view, show_content=show_content)).rstrip())


def _follow_events(
    client: AnarchyClient, args: Any, out: Printer, wait: int, *, count: int | None
) -> int:
    """``events --follow``: blocking stream until ``--count`` events or Ctrl-C."""

    def on_error(error: PollerError) -> None:
        report = describe_error(error.exception)
        retry = f", retrying in {error.delay:.0f} s" if error.kind == "retry" else ""
        out.err(f"warning: poll failed ({report.summary}){retry}")

    def on_missed(missed: MissedEvents) -> None:
        out.err(
            "warning: some events expired or were dropped before they could be read "
            f"(missed=true; continuing from cursor {missed.new_cursor})"
        )

    stream = client.events.stream(
        after=args.after,
        wait=wait,
        limit=args.limit,
        types=args.types,
        persist_cursor=False,
        on_error=on_error,
        on_missed=on_missed,
    )
    seen = 0
    try:
        for event in stream:
            _emit_event(out, event, args.show_content)
            seen += 1
            if count is not None and seen >= count:
                break
    except KeyboardInterrupt:
        out.err("stopped (Ctrl-C)")
    finally:
        close = getattr(stream, "close", None)
        if callable(close):
            close()
    return 0


def cmd_events(args: Any, ctx: CliContext, out: Printer) -> int:
    """Read events by polling (``GET /events``). Exclusive with webhook mode (409 ``webhook_mode``)."""
    if args.count is not None and not args.follow:
        raise CliUsageError("--count only applies together with --follow")
    wait: int = args.wait if args.wait is not None else (25 if args.follow else 0)
    with _open(args, ctx, out, long_poll_wait=wait) as client:
        if args.follow:
            return _follow_events(client, args, out, wait, count=args.count)
        page = client.events.poll(
            after=UNSET if args.after is None else args.after,
            wait=wait,
            limit=args.limit,
            types=args.types,
        )
    views = [_event_view(event, args.show_content) for event in page.events]
    if out.json_mode:
        out.json({"events": views, "cursor": page.cursor, "missed": page.missed})
        return 0
    if views:
        out.table(
            ["TIME", "TYPE", "THREAD", "DETAILS"],
            [_event_row(v, show_content=args.show_content) for v in views],
        )
        if not args.show_content:
            out.out("(chat text and nicknames are hidden; pass --show-content to display them)")
    else:
        out.out("No events.")
        if args.after is None:
            out.out(
                "Note: without --after the queue starts at the newest event, and the first call only "
                "wakes the queue. Use --after 0 to list everything kept (24 h, up to 1000), or --follow."
            )
    out.out(f"cursor: {page.cursor}  missed: {'yes' if page.missed else 'no'}")
    if page.missed:
        out.err("warning: events were lost between your cursor and the queue (missed=true).")
    return 0


# --------------------------------------------------------------------------- webhook diagnostics


def cmd_webhook_test(args: Any, ctx: CliContext, out: Printer) -> int:
    """``POST /events/test``: send a ``ping`` and report how the delivery went (needs confirmation)."""
    notice = (
        "This calls POST /events/test: a `ping` event is sent to your bot. If the bot has a webhook, "
        "your server receives a real request; otherwise the ping is left in the polling queue "
        "(see it with `events --after 0`). Allowed 2 in a row, then 1 per 30 s (rule bot-test, 20/hour)."
    )
    build_config(args)  # fail on a bad configuration before asking anything
    out.err(notice)
    if not args.yes and not (is_tty(ctx.stdin) and ctx.confirm("Send the test event?")):
        raise CliUsageError(
            "refusing to send without confirmation: pass --yes (or run on a terminal and answer y)"
        )
    with _open(args, ctx, out) as client:
        result = client.webhooks.test()
    delivery = result.delivery
    if out.json_mode:
        out.json({"event": result.event.to_wire(), "delivery": delivery.to_wire()})
        return 0 if delivery.ok else 1
    out.kv(
        [
            ("Ping event id", result.event.event_id),
            ("Delivered via", delivery.via),
            ("Result", "OK" if delivery.ok else "FAILED"),
            ("Attempts", delivery.attempts),
            ("HTTP status", delivery.status),
            ("Reason", delivery.reason),
            ("Detail", safe_text(delivery.detail, 160) if delivery.detail else None),
            ("Duration (ms)", delivery.duration_ms),
        ]
    )
    if not delivery.ok:
        out.err(
            "hint: "
            + DELIVERY_HINTS.get(
                delivery.reason or "", "see `webhook-failures` for recent failures"
            )
        )
    return 0 if delivery.ok else 1


def cmd_webhook_failures(args: Any, ctx: CliContext, out: Printer) -> int:
    """``GET /webhook/failures``: deliveries that failed in the last 24 h (never the event content)."""
    with _open(args, ctx, out) as client:
        result = client.webhooks.failures(args.limit)
    wire = result.to_wire()
    if out.json_mode:
        if wire.get("webhookUrl"):
            wire["webhookUrl"] = mask_url(wire["webhookUrl"])
        out.json(wire)
        return 0
    out.out(
        f"Webhook: {mask_url(result.webhook_url) or 'none (the bot receives events by polling)'}"
    )
    if not result.failures:
        out.out("No failed deliveries in the last 24 h.")
        return 0
    out.table(
        ["TIME", "TYPE", "THREAD", "REASON", "STATUS", "TRIES", "EVENT"],
        [
            [_ts(f.time), f.type, f.thread_id, f.reason, f.status, f.attempts, f.event_id]
            for f in result.failures
        ],
    )
    return 0


# --------------------------------------------------------------------------- validate-config


def _flatten(data: Mapping[str, Any], prefix: str = "") -> dict[str, Any]:
    flat: dict[str, Any] = {}
    for key, value in data.items():
        name = f"{prefix}{key}"
        if isinstance(value, dict) and value:
            flat.update(_flatten(value, f"{name}."))  # pyright: ignore[reportUnknownArgumentType]
        else:
            flat[name] = value
    return flat


# --------------------------------------------------------------------------- serve


def _make_ngrok_tunnel(**options: Any) -> Tunnel:
    """Build the ngrok tunnel (one place, so tests can substitute a fake without a network)."""
    from AnarchyBots.webhook.tunnel import NgrokTunnel

    return NgrokTunnel(**options)


def _choose_tunnel(args: Any, ctx: CliContext, out: Printer) -> str:
    """``--tunnel`` if given; otherwise ask on a terminal; ``none`` when nobody can answer."""
    if args.tunnel:
        return str(args.tunnel)
    if not is_tty(ctx.stdin):
        return "none"
    out.err("How should Anarchy reach this device?")
    out.err(
        "  1) ngrok - a public https URL for this phone/laptop, no VPS needed (free ngrok account)"
    )
    out.err("  2) none  - I already have my own public https URL")
    ctx.stderr.write("Choose 1 or 2 [1]: ")
    ctx.stderr.flush()
    answer = ctx.stdin.readline().strip().lower()
    return "none" if answer in {"2", "none", "n"} else "ngrok"


_run_process = subprocess.run  # replaced in tests


def _install(version: str) -> tuple[str, str]:
    """Install ``version``. Returns ("done" | "later" | "failed", message).

    "later" is Windows only: a running program cannot be replaced, so it is installed after it closes.
    """
    exe = updates.launcher_in_use()
    if exe is not None:
        if updates.install_after_exit(version, exe):
            return "later", ""
        return "failed", f'could not be started. Run: python -m pip install -U "{updates.PACKAGE}"'
    installed, message = updates.install_update(version)
    return ("done", "") if installed else ("failed", message)


def _newer_release(ctx: CliContext) -> updates.Release | None:
    try:
        latest = updates.fetch_latest()
    except updates.UpdateError:
        return None
    return latest if updates.is_newer(latest.version) else None


def _auto_update(args: Any, ctx: CliContext, out: Printer) -> int | None:
    """With --auto-update: install a newer bug-fix release, then run again. Returns that run's status."""
    wanted = args.auto_update or ctx.environ.get("ANARCHYBOTS_AUTO_UPDATE") == "1"
    if (
        not wanted
        or ctx.environ.get("ANARCHYBOTS_UPDATED")
        or updates.updates_disabled(ctx.environ)
    ):
        return None
    latest = _newer_release(ctx)
    if latest is None:
        return None
    if not updates.is_patch_update(latest.version):
        out.err(
            f"Version {latest.version} is available. Bigger updates are never installed by "
            "themselves; run: anarchy-bot update"
        )
        return None
    out.err(f"Installing {updates.PACKAGE} {latest.version} ...")
    state, message = _install(latest.version)
    if state == "later":
        out.err(
            f"Version {latest.version} will be installed when this program stops. Start it again afterwards."
        )
        return None
    if state == "failed":
        out.err(f"The update did not work ({message}). Starting with {__version__} instead.")
        return None
    out.err("Updated. Starting again with the new version ...")
    command = [sys.executable, "-m", "AnarchyBots", *args.original_argv]
    result = _run_process(command, env={**ctx.environ, "ANARCHYBOTS_UPDATED": "1"}, check=False)
    return int(result.returncode)


def cmd_update(args: Any, ctx: CliContext, out: Printer) -> int:
    """Look for a newer version on PyPI and install it."""
    try:
        latest = updates.fetch_latest()
    except updates.UpdateError as exc:
        out.err(f"Could not check for updates: {exc}.")
        return 1
    if not updates.is_newer(latest.version):
        out.out(f"You already have the latest version ({__version__}).")
        return 0
    out.out(f"New version available: {__version__} -> {latest.version}")
    out.out(f"What changed: {updates.CHANGELOG_URL}")
    if args.check:
        out.out("Install it with: anarchy-bot update")
        return 0
    if not args.yes and not (is_tty(ctx.stdin) and ctx.confirm("Install it now?")):
        raise CliUsageError("not installing without a yes: answer y on a terminal, or pass --yes")
    state, message = _install(latest.version)
    if state == "failed":
        out.err(f"The update did not work: {message}")
        return 1
    if state == "later":
        out.out(
            f"Updating to {latest.version}. It finishes a few seconds after this command ends. "
            "Check with: anarchy-bot --version"
        )
        return 0
    out.out(f"Updated to {latest.version}. Restart your bot to use it.")
    return 0


def cmd_serve(args: Any, ctx: CliContext, out: Printer) -> int:
    """Run the webhook on this device with a live console (optionally through an ngrok tunnel)."""
    if out.json_mode:
        raise CliUsageError("serve is an interactive console and has no --json output")
    if not args.path.startswith("/") or "{" in args.path or " " in args.path:
        raise CliUsageError(
            "--path must start with / and contain no spaces or braces (example: /hook)"
        )
    restarted = _auto_update(args, ctx, out)
    if restarted is not None:
        return restarted
    use_ngrok = _choose_tunnel(args, ctx, out) == "ngrok"
    prompt: bool = args.prompt_secrets
    bot_token = resolve_secret(ctx, env_name=args.token_env, label="Bot token", prompt=prompt)
    webhook_secret = resolve_secret(
        ctx, env_name=args.webhook_secret_env, label="Webhook secret", prompt=prompt
    )
    ngrok_token = (
        resolve_secret(ctx, env_name=args.ngrok_token_env, label="ngrok authtoken", prompt=prompt)
        if use_ngrok
        else None
    )
    missing = [
        (label, env)
        for label, env, value in (
            ("Bot token", args.token_env, bot_token),
            ("Webhook secret", args.webhook_secret_env, webhook_secret),
            ("ngrok authtoken", args.ngrok_token_env, ngrok_token if use_ngrok else "n/a"),
        )
        if not value
    ]
    if (
        missing
        or bot_token is None
        or webhook_secret is None
        or (use_ngrok and ngrok_token is None)
    ):
        for line in describe_missing_setup(missing, tunnel=use_ngrok):
            out.err(line)
        return 2
    token = validate_token(bot_token)
    for secret in (token.reveal(), webhook_secret, ngrok_token):
        if secret:
            out.add_secret(secret)
    config = build_config(args)

    console = ServeConsole(
        out=out.out, show_content=args.show_content, secrets=[token.reveal(), webhook_secret]
    )
    try:
        console.set_logs(args.logs)
    except ValueError as exc:
        raise CliUsageError(f"--logs: {exc}") from None
    tunnel: Tunnel | None = None
    if use_ngrok and ngrok_token is not None:
        console.add_secret(ngrok_token)
        tunnel = _make_ngrok_tunnel(
            authtoken=ngrok_token,
            ngrok_path=args.ngrok_bin,
            domain=args.ngrok_domain,
            region=args.ngrok_region,
            on_log=console.tunnel_log,
        )
    bot = ctx.async_client_factory(token, config, [console.transport_hooks])

    async def run() -> None:
        async with bot:
            await serve_webhook(
                bot,
                secrets=[webhook_secret],
                host=args.host,
                port=args.port,
                path=args.path,
                tunnel=tunnel,
                console=console,
                command_input=ctx.stdin,
            )

    try:
        asyncio.run(run())
    except KeyboardInterrupt:
        out.err("stopped (Ctrl-C)")
    return 0


def cmd_validate_config(args: Any, ctx: CliContext, out: Printer) -> int:
    """Validate a TOML/JSON configuration file offline. Exit 0 valid, 1 invalid, 2 usage."""
    del ctx
    if args.file is not None:
        args.config = args.file
    if not args.config:
        raise CliUsageError("validate-config needs a file: `anarchy-bot validate-config FILE`")
    try:
        config = build_config(args)
    except ConfigurationError as exc:
        report = describe_error(exc)
        if out.json_mode:
            out.json({"valid": False, "error": report.summary})
        else:
            out.err(f"invalid configuration: {report.summary}")
        return 1
    dump = config.safe_dump()
    if out.json_mode:
        out.json({"valid": True, "config": dump})
        return 0
    default = _flatten(ClientConfig().safe_dump())
    changed = [(k, v) for k, v in _flatten(dump).items() if default.get(k) != v]
    out.out("The configuration is valid.")
    if changed:
        out.out("Non-default settings (secrets are masked):")
        out.kv(changed)
    else:
        out.out("It uses the defaults everywhere.")
    return 0


# --------------------------------------------------------------------------- doctor


@dataclass(frozen=True, slots=True)
class Check:
    """One ``doctor`` result: ``status`` is ok / warn / fail / info / skip."""

    name: str
    status: str
    detail: str

    def as_dict(self) -> dict[str, str]:
        return {"name": self.name, "status": self.status, "detail": self.detail}


class _DateProbe:
    """Transport hook remembering the server's ``Date`` header (for the clock-skew check)."""

    def __init__(self) -> None:
        self.server_date: str | None = None

    def on_response(self, info: ResponseInfo) -> None:
        for key, value in info.headers.items():
            if key.lower() == "date":
                self.server_date = value


def _module_available(name: str) -> bool:
    try:
        return importlib.util.find_spec(name) is not None
    except (ImportError, ValueError):
        return False


def _clock_checks(
    checks: list[Check], ctx: CliContext, probe: _DateProbe, mode: str | None
) -> None:
    server_date = probe.server_date
    if not server_date:
        checks.append(Check("clock skew", "skip", "the server sent no Date header"))
        return
    try:
        server_time = parsedate_to_datetime(server_date)
    except (TypeError, ValueError):
        checks.append(Check("clock skew", "skip", "the server Date header is not parseable"))
        return
    skew = abs((ctx.utcnow() - server_time).total_seconds())
    if skew >= 300:
        status = "fail" if mode == "webhook" else "warn"
        checks.append(
            Check(
                "clock skew",
                status,
                f"{skew:.0f} s off the server: webhook signatures older/newer than 300 s are rejected",
            )
        )
    elif skew >= 60:
        checks.append(Check("clock skew", "warn", f"{skew:.0f} s off the server"))
    else:
        checks.append(Check("clock skew", "ok", f"{skew:.0f} s off the server"))


def _api_checks(checks: list[Check], identity: BotIdentity, caps: BotCapabilities) -> None:
    bot = identity.bot
    checks.append(
        Check(
            "bot",
            "ok",
            f"{safe_text(bot.name, 40)} ({bot.kind or 'unknown kind'}), "
            f"events mode {bot.events_mode or 'unknown'}, {len(identity.threads)} chat(s)",
        )
    )
    health = identity.webhook
    if health is None:
        checks.append(Check("webhook", "info", "no webhook (events are read by polling)"))
    elif health.paused:
        checks.append(
            Check(
                "webhook",
                "warn",
                f"PAUSED after {health.failure_streak} failures in a row; "
                f"last failure: {safe_text(health.last_failure_reason, 60)}",
            )
        )
    elif health.failure_streak:
        checks.append(
            Check(
                "webhook",
                "warn",
                f"{health.failure_streak} failure(s) in a row; "
                f"last failure: {safe_text(health.last_failure_reason, 60)}",
            )
        )
    else:
        checks.append(
            Check("webhook", "ok", f"healthy ({mask_url(bot.webhook_url) or 'configured'})")
        )
    if not identity.threads:
        checks.append(Check("chats", "warn", "the bot is in no chat yet (add it by its botId)"))
    else:
        checks.append(Check("chats", "ok", f"{len(identity.threads)} chat(s)"))
    checks.append(
        Check(
            "capabilities",
            "info",
            f"live rooms: {'yes' if caps.can_join_live_rooms else 'no'}, "
            f"receives all chat messages: {'yes' if caps.receives_all_chat_messages else 'no'}, "
            f"can poll events: {caps.can_poll_events}",
        )
    )


def cmd_doctor(args: Any, ctx: CliContext, out: Printer) -> int:
    """Offline checks, then ONE read-only ``GET /me``. Never sends, edits or deletes anything."""
    checks: list[Check] = []
    checks.append(
        Check(
            "python",
            "ok" if sys.version_info >= (3, 11) else "fail",
            f"{platform.python_implementation()} {platform.python_version()} on {platform.system()}",
        )
    )
    checks.append(Check("sdk", "ok", f"AnarchyBots {__version__} (unofficial, Anarchy Bot API v1)"))
    for extra, module, purpose in _EXTRAS:
        if _module_available(module):
            checks.append(Check(f"extra [{extra}]", "ok", f"installed ({purpose})"))
        else:
            checks.append(
                Check(
                    f"extra [{extra}]",
                    "info",
                    f'not installed (optional: pip install "AnarchyBots[{extra}]")',
                )
            )
    local_now = ctx.utcnow()
    checks.append(
        Check(
            "local clock",
            "ok" if local_now.year >= 2024 else "warn",
            f"{local_now.isoformat().replace('+00:00', 'Z')} (UTC)",
        )
    )

    config: ClientConfig | None = None
    try:
        config = build_config(args)
    except (ConfigurationError, CliUsageError) as exc:
        checks.append(
            Check(
                "config",
                "fail",
                describe_error(exc).summary if isinstance(exc, AnarchyError) else str(exc),
            )
        )
    else:
        checks.append(Check("config", "ok", f"valid; API origin {config.http.base_url}"))

    token = None
    try:
        token = resolve_token(args, ctx)
    except (ConfigurationError, CliUsageError) as exc:
        checks.append(
            Check(
                "token",
                "fail",
                describe_error(exc).summary if isinstance(exc, AnarchyError) else str(exc),
            )
        )
    else:
        out.add_secret(token.reveal())
        shape = "anb_ shape" if looks_like_bot_token(token) else "unusual shape (advisory only)"
        checks.append(Check("token", "ok", f"present ({shape}); never printed"))

    if config is None or token is None:
        checks.append(Check("api", "skip", "skipped: fix the config/token problems above first"))
    else:
        probe = _DateProbe()
        try:
            started = time.perf_counter()
            with ctx.client_factory(token, config, [probe]) as client:
                identity = client.me()
            elapsed_ms = (time.perf_counter() - started) * 1000
        except AnarchyError as exc:
            report = describe_error(exc)
            detail = report.summary + (f" - {report.hint}" if report.hint else "")
            checks.append(Check("api", "fail", detail))
        else:
            caps = BotCapabilities.from_identity(identity)
            checks.append(Check("api", "ok", f"GET /me answered in {elapsed_ms:.0f} ms"))
            _api_checks(checks, identity, caps)
            _clock_checks(checks, ctx, probe, identity.bot.events_mode)

    ok = not any(c.status == "fail" for c in checks)
    if out.json_mode:
        out.json({"ok": ok, "checks": [c.as_dict() for c in checks]})
    else:
        out.table(
            ["STATUS", "CHECK", "DETAIL"], [[c.status.upper(), c.name, c.detail] for c in checks]
        )
        out.out("All required checks passed." if ok else "Some checks FAILED (see above).")
    return 0 if ok else 1


COMMANDS: Final[dict[str, Callable[[Any, CliContext, Printer], int]]] = {
    "doctor": cmd_doctor,
    "me": cmd_me,
    "threads": cmd_threads,
    "events": cmd_events,
    "webhook-test": cmd_webhook_test,
    "webhook-failures": cmd_webhook_failures,
    "serve": cmd_serve,
    "update": cmd_update,
    "validate-config": cmd_validate_config,
    "capabilities": cmd_capabilities,
}
