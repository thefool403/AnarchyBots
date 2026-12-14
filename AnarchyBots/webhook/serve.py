"""Run a bot's webhook on THIS device (phone, laptop, home PC) and, optionally, get a public URL for it.

Anarchy sends webhooks to a public https address. With a tunnel such as ngrok that address can point at a
program running on your own device, so no VPS is needed:

>>> console = ServeConsole()                                   # the live log + setup guide
>>> bot = AsyncAnarchyClient(token, hooks=[console.transport_hooks])   # hooks = log API requests
>>> @bot.on("message")
... async def hello(event): ...
>>> await serve_webhook(
...     bot, secrets=[webhook_secret], port=8080,
...     tunnel=NgrokTunnel(authtoken=ngrok_token), console=console,
... )                                                          # prints the public URL and the steps

While it runs, type ``help`` in the same terminal: ``logs off`` / ``logs api off`` switch the log
categories (``webhook``, ``events``, ``api``) on or off, ``test`` sends a ping through the tunnel to this
device, ``status`` shows counters and ``quit`` stops everything. The command line version is
``anarchy-bot serve`` (see ``docs/ngrok.md``).

Requires ``pip install "AnarchyBots[serve]"`` (Starlette + uvicorn), plus ``[ngrok]`` for the tunnel.
Privacy: chat text is never printed unless ``show_content=True``; secrets are scrubbed from every line.
"""

from __future__ import annotations

import asyncio
import contextlib
import os
import socket
import sys
import threading
import time
from collections import Counter
from dataclasses import dataclass
from datetime import datetime
from typing import TYPE_CHECKING, Any, Final, TextIO

from AnarchyBots import _updates as updates
from AnarchyBots._version import __version__
from AnarchyBots.cli._output import safe_text
from AnarchyBots.exceptions import AnarchyError
from AnarchyBots.transport.hooks import TransportHooks
from AnarchyBots.utils.optional import require
from AnarchyBots.utils.redact import redact_text

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable, Sequence

    from AnarchyBots.async_client import AsyncAnarchyClient
    from AnarchyBots.transport.hooks import ErrorInfo, RequestInfo, ResponseInfo
    from AnarchyBots.webhook.receiver import WebhookResult
    from AnarchyBots.webhook.tunnel import Tunnel, TunnelInfo
    from AnarchyBots.webhook.verify import WebhookSecret

__all__ = [
    "DEFAULT_PATH",
    "DEFAULT_PORT",
    "DELIVERY_HINTS",
    "LOG_CATEGORIES",
    "ServeConsole",
    "ServeError",
    "describe_missing_setup",
    "render_guide",
    "serve_webhook",
]

DEFAULT_PATH: Final = "/hook"
DEFAULT_PORT: Final = 8080
LOG_CATEGORIES: Final = ("webhook", "events", "api")
_STARTUP_SECONDS: Final = 15.0

#: ``delivery.reason`` of a failed ``POST /events/test`` -> what it means (used by the CLI and the console).
DELIVERY_HINTS: Final = {
    "http_error": "your server answered with an HTTP error status",
    "timeout": "your server took longer than 5 s to answer (the upstream limit)",
    "network": "the webhook URL could not be reached",
    "busy": "4 deliveries to your bot were already in flight (extras are dropped)",
    "url_rejected": "the webhook URL is not allowed (must be public https without credentials)",
}

_TAGS: Final = {
    "webhook": "WEBHOOK",
    "events": "EVENT",
    "api": "API",
    "tunnel": "TUNNEL",
    "system": "SYSTEM",
}

_HELP: Final = (
    "Commands (type one here and press Enter):",
    "  help              this list",
    "  url               show the public webhook URL and the setup steps again",
    "  test              send a ping through the tunnel to this device (POST /events/test)",
    "  status            counters: webhooks, events, API calls, uptime",
    "  logs              show which logs are on",
    "  logs off | on     turn ALL logs off / on",
    "  logs api off      turn one kind off / on  (kinds: webhook, events, api)",
    "  quit              stop the bot and close the tunnel (Ctrl+C does the same)",
)


class ServeError(AnarchyError):
    """The local webhook server could not start (port busy, missing server package...)."""


# --------------------------------------------------------------------------- console
class ServeConsole:
    """Live console of a running webhook server: toggleable logs, counters, and the setup guide text.

    Everything printed goes through ``out`` (default: stdout) after secrets were scrubbed. Methods are
    thread-safe (the input thread, the HTTP server and the API hooks all write here).

    Args:
        out: ``out(line)`` writer. The CLI passes its printer so output is scrubbed and sanitised once.
        logs: Log categories that start enabled (subset of :data:`LOG_CATEGORIES`).
        show_content: Also print chat text of message events (default: never printed).
        secrets: Strings that must never appear in the output (tokens, webhook secrets).
        clock: ``() -> datetime`` used for the time column (tests inject one).
    """

    def __init__(
        self,
        *,
        out: Callable[[str], None] | None = None,
        logs: Iterable[str] = LOG_CATEGORIES,
        show_content: bool = False,
        secrets: Iterable[str] = (),
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        self._secrets: list[str] = [s for s in secrets if s]
        self._out = out if out is not None else self._print
        self._lock = threading.Lock()
        enabled = set(logs)
        if not enabled <= set(LOG_CATEGORIES):
            raise ValueError(f"logs must be a subset of {', '.join(LOG_CATEGORIES)}")
        self._enabled: set[str] = enabled
        self.show_content = show_content
        self._clock = clock if clock is not None else datetime.now
        self._started = time.monotonic()
        self.counts: Counter[str] = Counter()

    # ------------------------------------------------------------------ output
    def _print(self, line: str) -> None:
        sys.stdout.write(redact_text(line, self._secrets) + "\n")
        sys.stdout.flush()

    def add_secret(self, value: str) -> None:
        """Register one more string to scrub from the output."""
        if value and value not in self._secrets:
            self._secrets.append(value)

    def say(self, text: str = "") -> None:
        """Print a line that is always shown (setup guide, results, errors), whatever the log toggles."""
        with self._lock:
            self._out(text)

    def log(self, category: str, text: str) -> None:
        """Print one log line if ``category`` is on; always counted by :meth:`status_lines`."""
        if category not in self._enabled and category in LOG_CATEGORIES:
            return
        stamp = self._clock().strftime("%H:%M:%S")
        tag = _TAGS.get(category, category.upper())
        with self._lock:
            self._out(f"{stamp}  {tag:<7} {text}")

    # ------------------------------------------------------------------ toggles
    def set_logs(self, spec: str) -> str:
        """Apply ``on``/``off``/``none``/``all``/``a,b`` or ``<kind> on|off`` and describe the result.

        Raises:
            ValueError: unknown word or kind (the message lists what is accepted).
        """
        words = spec.replace(",", " ").split()
        if not words or words in (["on"], ["all"]):
            self._enabled = set(LOG_CATEGORIES)
        elif words in (["off"], ["none"]):
            self._enabled = set()
        elif len(words) == 2 and words[0] in LOG_CATEGORIES and words[1] in {"on", "off"}:
            (self._enabled.add if words[1] == "on" else self._enabled.discard)(words[0])
        elif all(w in LOG_CATEGORIES for w in words):
            self._enabled = set(words)
        else:
            raise ValueError(
                f"unknown log setting {spec!r}: use on, off, or a kind ({', '.join(LOG_CATEGORIES)}), "
                "e.g. `logs api off`"
            )
        return self.logs_state()

    def logs_state(self) -> str:
        """One line telling which log kinds are on."""
        on = [c for c in LOG_CATEGORIES if c in self._enabled]
        off = [c for c in LOG_CATEGORIES if c not in self._enabled]
        if not off:
            return "logs: all on (webhook, events, api)"
        if not on:
            return "logs: all OFF (setup messages and results are still shown). Type `logs on` to turn them on"
        return f"logs on: {', '.join(on)} | off: {', '.join(off)}"

    # ------------------------------------------------------------------ feeds
    def on_webhook(
        self, method: str, path: str, result: WebhookResult, milliseconds: float
    ) -> None:
        """Observe one delivery received on the local server (see ``create_client_webhook_app``)."""
        self.counts[f"webhook_{result.action}"] += 1
        detail = f" id={safe_text(result.event_id[:8])}" if result.event_id else ""
        if result.reason and result.action in {"rejected", "failed"}:
            detail += f" reason={safe_text(result.reason, 40)}"
        self.log(
            "webhook",
            f"<- {safe_text(method, 8)} {safe_text(path, 60)} {result.status} {result.action}"
            f"{detail} ({milliseconds:.0f} ms)",
        )

    def on_event(self, event: Any) -> None:
        """Handler that logs every event the bot receives (chat text only with ``show_content``)."""
        self.counts["events"] += 1
        kind = safe_text(getattr(event, "type", "event"), 24)
        parts = [kind]
        thread_id = getattr(event, "thread_id", None)
        if thread_id:
            parts.append(f"thread={safe_text(thread_id, 24)}")
        command = getattr(getattr(event, "command", None), "name", None)
        if command:
            parts.append(f"cmd={safe_text(command, 32)}")
        if self.show_content:
            text = getattr(getattr(event, "message", None), "content", None)
            if text:
                parts.append(f"text={safe_text(text, 80)}")
        self.log("events", "handled " + " ".join(parts))

    @property
    def transport_hooks(self) -> TransportHooks:
        """Pass to the client (``hooks=[console.transport_hooks]``) to log every API request it sends."""
        return TransportHooks(on_response=(self._on_response,), on_error=(self._on_error,))

    @staticmethod
    def _call(req: RequestInfo) -> str:
        """``POST /path``: the SDK's endpoint label may already start with the method."""
        label = safe_text(req.endpoint, 70)
        method = safe_text(req.method, 8)
        return label if label.upper().startswith(f"{method.upper()} ") else f"{method} {label}"

    def _on_response(self, info: ResponseInfo) -> None:
        req = info.request
        ok = info.http_status < 400
        self.counts["api_ok" if ok else "api_failed"] += 1
        retry = (
            f" - retrying in {info.retry_delay:.1f} s"
            if info.will_retry and info.retry_delay
            else ""
        )
        self.log(
            "api",
            f"-> {self._call(req)} {info.http_status} ({info.duration * 1000:.0f} ms){retry}",
        )

    def _on_error(self, info: ErrorInfo) -> None:
        req = info.request
        self.counts["api_failed"] += 1
        again = " - will retry" if info.will_retry else ""
        self.log(
            "api",
            f"-> {self._call(req)} FAILED "
            f"{safe_text(info.error_type, 40)}: {safe_text(info.message, 90)}{again}",
        )

    def tunnel_log(self, level: str, message: str) -> None:
        """Receiver for warnings printed by the tunnel program itself (always shown)."""
        self.say(f"[tunnel {level}] {safe_text(message, 200)}")

    def status_lines(self) -> list[str]:
        """Counters since start, as printable lines."""
        c = self.counts
        up = int(time.monotonic() - self._started)
        return [
            f"uptime {up // 3600}h {up % 3600 // 60}m {up % 60}s",
            (
                f"webhooks: {c['webhook_accepted']} accepted, {c['webhook_duplicate']} duplicates, "
                f"{c['webhook_rejected']} rejected, {c['webhook_failed']} failed"
            ),
            f"events handled: {c['events']}",
            f"API requests: {c['api_ok']} ok, {c['api_failed']} failed",
            self.logs_state(),
        ]


# --------------------------------------------------------------------------- guide
def render_guide(
    *,
    local_url: str,
    public_url: str | None,
    tunnel_name: str | None,
    inspector_url: str | None = None,
    interactive: bool = True,
    community_url: str = updates.DISCORD_URL,
    update_notice: str | None = None,
) -> list[str]:
    """The setup checklist and the next steps, shown on every start (it cannot be turned off)."""
    lines = [
        "",
        "=" * 64,
        f" Anarchy Bot SDK {__version__} - webhook server",
        "=" * 64,
        "SETUP CHECKLIST",
        "  [ok] Bot token and webhook secret loaded (never printed)",
        f"  [ok] Local server listening on {local_url}",
    ]
    if tunnel_name and public_url:
        lines.append(f"  [ok] Public tunnel online ({tunnel_name})")
    else:
        lines.append("  [--] No tunnel: you must provide your own public https address")
    lines.append("")
    if public_url:
        lines += ["YOUR PUBLIC WEBHOOK URL (copy exactly):", f"  {public_url}", ""]
        if inspector_url:
            lines += [f"ngrok inspector (every request, in your browser): {inspector_url}", ""]
        lines += [
            "DO THESE STEPS NOW",
            "  1. Open the Anarchy app > your bot > Settings > Developers > Webhook URL.",
            "     Paste the URL above and save. (There is no API for this; it is done in the app.)",
            "  2. The webhook secret in that screen must be the SAME one you gave this program.",
            "  3. Type  test  below and press Enter: a ping goes through the tunnel to this device.",
            "     You should see  <- POST /hook 200 accepted  and then  handled ping.",
            "  4. Done. Keep this window open: the bot is online only while this program runs.",
            "     If you restart it, check whether the URL changed; if it did, paste the new one.",
        ]
    else:
        lines += [
            "DO THESE STEPS NOW",
            f"  1. Make {local_url} reachable from the internet over https (your own domain, reverse",
            "     proxy or another tunnel). Anarchy only accepts a public https URL.",
            "  2. Open the Anarchy app > your bot > Settings > Developers > Webhook URL and paste it.",
            "  3. Type  test  below and press Enter to check the delivery.",
        ]
    lines += ["", f"Questions or ideas? Join our Discord: {community_url}"]
    if update_notice:
        lines.append(update_notice)
    lines += [""]
    lines += (
        ["Type  help  for commands (logs on/off, test, status, quit). Ctrl+C stops everything."]
        if interactive
        else ["No keyboard input attached: stop with Ctrl+C. Logs follow below."]
    )
    lines += ["-" * 64]
    return lines


def describe_missing_setup(missing: Sequence[tuple[str, str]], *, tunnel: bool) -> list[str]:
    """Step-by-step help when secrets are missing. ``missing`` = (label, environment variable name)."""
    lines = ["", "SETUP REQUIRED - these are missing:"]
    where = {
        "Bot token": "Anarchy app > your bot > Settings > Developers (rotate it there if you lost it)",
        "Webhook secret": "shown once when the bot was created (Settings > Developers; rotate to get a new one)",
        "ngrok authtoken": "free account at https://dashboard.ngrok.com/signup, then "
        "https://dashboard.ngrok.com/get-started/your-authtoken",
    }
    for label, env in missing:
        lines.append(f"  - {label}  (variable {env})")
        lines.append(f"      get it from: {where.get(label, 'your account')}")
    first = missing[0][1] if missing else "NAME"
    lines += [
        "",
        "SET THEM (use YOUR value; nothing is ever read from command-line arguments):",
        f'  Windows PowerShell : $env:{first} = "paste-here"',
        f"  Windows cmd        : set {first}=paste-here",
        f'  Linux / macOS / Android Termux : export {first}="paste-here"',
        "  Repeat for each missing variable, in the SAME window, then run the command again.",
        "  Or add --prompt-secrets to be asked for them (typing is hidden) on a terminal.",
    ]
    if tunnel:
        lines += [
            "",
            "ngrok notes: the first run downloads the ngrok program (one time). The free plan allows one",
            "tunnel at a time. Without --ngrok-domain the public URL can change on each run.",
        ]
    return lines


# --------------------------------------------------------------------------- server
def _port_is_taken(host: str, port: int) -> bool:
    """Whether ``host:port`` cannot be bound right now (checked before uvicorn gives a vague error)."""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        if sys.platform != "win32":
            probe.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            probe.bind((host, port))
        except OSError:
            return True
    return False


@dataclass(slots=True)
class _Session:
    """State shared by the console commands (they run on the input thread)."""

    bot: AsyncAnarchyClient
    console: ServeConsole
    loop: asyncio.AbstractEventLoop
    public_url: str | None
    local_url: str
    tunnel_name: str | None
    inspector_url: str | None
    should_stop: Callable[[], None]
    update_notice: str | None = None

    def guide(self) -> list[str]:
        return render_guide(
            local_url=self.local_url,
            public_url=self.public_url,
            tunnel_name=self.tunnel_name,
            inspector_url=self.inspector_url,
            community_url=updates.community_link(os.environ),
            update_notice=self.update_notice,
        )

    def handle(self, line: str) -> None:
        """Run one console command (called on the input thread; only schedules async work)."""
        words = line.strip().split()
        if not words:
            return
        command, rest = words[0].lower(), " ".join(words[1:])
        say = self.console.say
        if command in {"help", "?"}:
            for text in _HELP:
                say(text)
        elif command == "url":
            for text in self.guide():
                say(text)
        elif command == "status":
            for text in self.console.status_lines():
                say(text)
        elif command == "logs":
            try:
                say(self.console.set_logs(rest) if rest else self.console.logs_state())
            except ValueError as exc:
                say(str(exc))
        elif command == "test":
            asyncio.run_coroutine_threadsafe(self._send_test(), self.loop)
        elif command in {"quit", "exit", "stop"}:
            say("Stopping...")
            self.should_stop()
        else:
            say(f"unknown command {safe_text(command, 20)!r}: type  help")

    async def _send_test(self) -> None:
        say = self.console.say
        say("Sending a ping (POST /events/test): Anarchy will now call your public URL...")
        try:
            result = await self.bot.webhooks.test()
        except AnarchyError as exc:
            say(f"test FAILED: {exc}")
            return
        delivery = result.delivery
        if delivery.via == "queue":
            say(
                "The ping was NOT sent to a URL: this bot has no webhook URL saved yet, so it was put in the "
                "polling queue. Do step 1 first (paste the public URL in the Anarchy app), then type  test  again."
            )
        elif delivery.ok:
            say(
                f"test OK: delivered (HTTP {delivery.status}, {delivery.duration_ms} ms). Your setup works."
            )
        else:
            hint = DELIVERY_HINTS.get(
                delivery.reason or "", "see the lines above and `webhook-failures`"
            )
            say(f"test FAILED: {delivery.reason or 'unknown'} (HTTP {delivery.status}): {hint}")
            if delivery.reason in {"network", "http_error", "timeout"}:
                say(
                    "Check: is the URL in the Anarchy app exactly the one shown above? Is this program running?"
                )


def _update_notice() -> str | None:
    """A one-line "update available" message, only when running in a terminal."""
    if not sys.stderr.isatty():
        return None
    return updates.update_notice(updates.latest_release(os.environ))


def _read_input(stream: TextIO, session: _Session) -> None:
    """Input thread: one command per line until end of input (then it quietly ends)."""
    try:
        for line in iter(stream.readline, ""):
            session.handle(line)
    except (OSError, ValueError):  # stream closed / not readable (service, redirected stdin)
        return


async def serve_webhook(
    bot: AsyncAnarchyClient,
    *,
    secrets: Sequence[WebhookSecret],
    host: str = "127.0.0.1",
    port: int = DEFAULT_PORT,
    path: str = DEFAULT_PATH,
    tunnel: Tunnel | None = None,
    console: ServeConsole | None = None,
    command_input: TextIO | None = None,
    log_events: bool = True,
    check_updates: bool = True,
) -> None:
    """Receive webhooks for ``bot`` on this device until Ctrl+C / ``quit``; optionally through a tunnel.

    Prints the setup checklist and the public URL, then logs per the console toggles. Your own
    ``@bot.on`` handlers keep working; ``log_events`` just adds one log line per handled event.

    Args:
        bot: The client; it is **not** closed here (you own it).
        secrets: Webhook secret(s) used to verify every delivery (HMAC); newest first.
        host / port: Where the local server listens. Keep ``127.0.0.1`` with a tunnel: only the tunnel
            program talks to it.
        path: URL path of the endpoint (``/hook``).
        tunnel: ``NgrokTunnel(...)`` (or any :class:`Tunnel`) to get a public https URL.
        console: Where output goes; create one with ``hooks=[console.transport_hooks]`` on the client to
            also log API requests.
        command_input: Text stream to read console commands from (``sys.stdin``); ``None`` = no commands.
        log_events: Register a handler that logs each event.
        check_updates: Show "update available" in the banner (once a day, terminal only).

    Raises:
        ServeError: port busy, or the server could not start.
        TunnelError: the tunnel could not open (the message says what to fix).
        MissingDependencyError: uvicorn / starlette (``[serve]``) or pyngrok (``[ngrok]``) is missing.
    """
    require("starlette", extra="serve")  # checked here so the message names [serve], not [webhook]
    uvicorn = require("uvicorn", extra="serve")
    from AnarchyBots.webhook.starlette_app import create_client_webhook_app

    console = console if console is not None else ServeConsole()
    if not 1 <= port <= 65535:
        raise ServeError("port must be between 1 and 65535.")
    if _port_is_taken(host, port):
        raise ServeError(
            f"port {port} is already in use on {host}. Close the other program that uses it, or choose "
            f"another port (--port {port + 1})."
        )
    if host not in {"127.0.0.1", "localhost", "::1"}:
        console.say(
            f"warning: listening on {host} makes this server reachable from your whole network. With a "
            "tunnel keep the default 127.0.0.1."
        )

    app = create_client_webhook_app(bot, secrets=secrets, path=path, on_result=console.on_webhook)
    if log_events:
        bot.add_handler(console.on_event)
    server = uvicorn.Server(
        uvicorn.Config(
            app, host=host, port=port, log_level="warning", access_log=False, lifespan="off"
        )
    )

    async def run_server() -> None:
        try:
            await server.serve()
        except SystemExit:  # uvicorn exits the process when it cannot bind
            raise ServeError(f"the local server could not start on {host}:{port}.") from None

    server_task = asyncio.create_task(run_server())
    deadline = time.monotonic() + _STARTUP_SECONDS
    while not server.started:
        if server_task.done():
            await server_task  # raises ServeError
            raise ServeError("the local server stopped during start-up.")
        if time.monotonic() > deadline:
            server.should_exit = True
            raise ServeError("the local server did not start in time.")
        await asyncio.sleep(0.05)

    info: TunnelInfo | None = None
    try:
        if tunnel is not None:
            note = (
                " (the first run downloads it; this can take a minute)"
                if tunnel.name == "ngrok"
                else ""
            )
            console.say(f"Starting {tunnel.name}{note}...")
            info = await asyncio.to_thread(tunnel.start, port)
        local_url = f"http://{host}:{port}{path}"
        public_url = f"{info.public_url}{path}" if info is not None else None
        session = _Session(
            bot=bot,
            console=console,
            loop=asyncio.get_running_loop(),
            public_url=public_url,
            local_url=local_url,
            tunnel_name=tunnel.name if tunnel is not None else None,
            inspector_url=info.inspector_url if info is not None else None,
            should_stop=lambda: setattr(server, "should_exit", True),
            update_notice=await asyncio.to_thread(_update_notice) if check_updates else None,
        )
        for line in render_guide(
            local_url=local_url,
            public_url=public_url,
            tunnel_name=session.tunnel_name,
            inspector_url=session.inspector_url,
            interactive=command_input is not None,
            community_url=updates.community_link(os.environ),
            update_notice=session.update_notice,
        ):
            console.say(line)
        if command_input is not None:
            threading.Thread(
                target=_read_input,
                args=(command_input, session),
                name="anarchy-console",
                daemon=True,
            ).start()
        await server_task
    finally:
        server.should_exit = True
        if not server_task.done():
            with contextlib.suppress(Exception):
                await server_task
        if tunnel is not None:
            await asyncio.to_thread(tunnel.stop)
        with contextlib.suppress(AnarchyError):
            await bot.runtime.stop_queue_worker()
        console.say("Stopped. The bot is offline until you run it again.")
