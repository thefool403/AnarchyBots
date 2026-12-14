"""An isolated, container-ready worker: ONE bot per process, secrets from env / Docker secrets, clean SIGTERM.

Deploy this file once per bot (one container each, see compose.yaml): no shared state, no manager, nothing to
coordinate - each container has its own credentials, HTTP pool, rate-limit state and cursor. It shows:

* the token from ``ANARCHY_BOT_TOKEN`` or from a Docker secret file (``ANARCHY_BOT_TOKEN_FILE``) - never argv,
* ``ClientConfig.docker_worker()``: small pool, INFO logs, cursor + de-duplication persisted to SQLite on a
  volume so a restart loses and repeats nothing important,
* graceful shutdown on SIGTERM (``docker stop``): stop polling, finish in-flight handlers, store the cursor,
  close the client - inside the orchestrator's grace period,
* a file-based health signal (no open port needed) and ``--healthcheck`` for the Docker ``HEALTHCHECK``,
* fatal configuration errors (bad token, webhook configured) exit 78 so the orchestrator does not hot-loop.

Environment: ANARCHY_BOT_TOKEN | ANARCHY_BOT_TOKEN_FILE, ANARCHY_THREAD_ID (the only chat it answers in),
CURSOR_DB (default /data/anarchy-bot.sqlite3), HEALTH_FILE (default /tmp/worker.healthy), LOG_LEVEL (INFO),
SHUTDOWN_TIMEOUT seconds (25; keep it below the container grace period).

Run locally with zero setup:       python examples/isolated_docker_worker/worker.py --demo
Run in Docker:                     see README.md (docker compose up)

Security: this example never reads the environment inside the SDK - the SDK takes the token you pass.
The token and chat text are never logged. Run as a non-root user with a read-only root filesystem.
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import logging
import os
import signal
import sys
import tempfile
import time
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

from AnarchyBots import AsyncAnarchyClient
from AnarchyBots.auth import SecretToken
from AnarchyBots.config import ClientConfig
from AnarchyBots.events import MessageEvent
from AnarchyBots.exceptions import (
    AnarchyError,
    AuthenticationError,
    ConfigurationError,
    WebhookModeError,
)

LOG = logging.getLogger("worker")
DEFAULT_HEALTH_FILE = "/tmp/worker.healthy"  # noqa: S108 - container-local scratch (tmpfs)
EX_CONFIG = 78  # sysexits.h: a configuration error that retrying cannot fix
HEALTH_MAX_AGE = 60.0


@dataclass(frozen=True)
class Settings:
    thread_id: str
    cursor_db: str
    health_file: Path
    shutdown_timeout: float


def read_token() -> SecretToken:
    """ANARCHY_BOT_TOKEN, or the first line of the file named by ANARCHY_BOT_TOKEN_FILE (Docker secret)."""
    path = os.environ.get("ANARCHY_BOT_TOKEN_FILE")
    if path:
        value = Path(path).read_text(encoding="utf-8").strip()
    else:
        value = os.environ.get("ANARCHY_BOT_TOKEN", "").strip()
    if not value:
        raise ConfigurationError("set ANARCHY_BOT_TOKEN or ANARCHY_BOT_TOKEN_FILE")
    return SecretToken(value)


def read_settings(*, thread_id: str | None, cursor_db: str | None = None) -> Settings:
    thread = thread_id or os.environ.get("ANARCHY_THREAD_ID", "")
    if not thread:
        raise ConfigurationError("set ANARCHY_THREAD_ID: the worker only answers inside that chat")
    return Settings(
        thread_id=thread,
        cursor_db=cursor_db or os.environ.get("CURSOR_DB", "/data/anarchy-bot.sqlite3"),
        health_file=Path(os.environ.get("HEALTH_FILE", DEFAULT_HEALTH_FILE)),
        shutdown_timeout=float(os.environ.get("SHUTDOWN_TIMEOUT", "25")),
    )


# --------------------------------------------------------------------------------------- the bot logic
def register_handlers(bot: AsyncAnarchyClient, thread_id: str) -> None:
    @bot.on("message")
    async def on_message(event: MessageEvent) -> None:
        if event.thread_id != thread_id or event.command is None or event.command.name != "ping":
            return
        try:
            await bot.send_message(
                event.thread_id,
                "pong",
                reply_to=event.message.message_id,
                idempotency_key=f"pong-{event.event_id}",  # at-least-once delivery: a replay posts nothing new
            )
        except AnarchyError as exc:
            LOG.warning("could not answer (%s)", type(exc).__name__)


# ------------------------------------------------------------------------------------------ health
def touch_health(path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(str(time.time()), encoding="utf-8")


async def heartbeat(bot: AsyncAnarchyClient, path: Path, interval: float = 10.0) -> None:
    """Refresh the health file only while the polling worker is actually alive."""
    while True:
        if bot.runtime.polling:
            touch_health(path)
        await asyncio.sleep(interval)


def healthcheck(path: Path) -> int:
    """For ``HEALTHCHECK CMD python worker.py --healthcheck``: 0 healthy, 1 stale or missing."""
    try:
        age = time.time() - float(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return 1
    return 0 if age < HEALTH_MAX_AGE else 1


# --------------------------------------------------------------------------------------- shutdown
def stop_on_signals(loop: asyncio.AbstractEventLoop, stop: asyncio.Event) -> None:
    """SIGTERM (docker stop) and SIGINT (Ctrl-C) request a graceful stop."""
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, stop.set)
        except NotImplementedError:  # Windows dev machines: asyncio has no add_signal_handler
            signal.signal(sig, lambda _s, _f: loop.call_soon_threadsafe(stop.set))


async def serve(
    bot: AsyncAnarchyClient, settings: Settings, stop: asyncio.Event, *, after: str | None
) -> int:
    identity = await bot.me()
    LOG.info(
        "bot %s (%s) starting; polling cursor store: sqlite", identity.bot.bot_id, identity.bot.kind
    )
    register_handlers(bot, settings.thread_id)
    health = asyncio.create_task(heartbeat(bot, settings.health_file), name="heartbeat")
    try:
        await bot.start_polling(after=after)
        waiter = asyncio.create_task(bot.wait_polling(), name="poller-ended")
        stopper = asyncio.create_task(stop.wait(), name="stop-requested")
        done, _pending = await asyncio.wait({waiter, stopper}, return_when=asyncio.FIRST_COMPLETED)
        for task in (waiter, stopper):
            task.cancel()
        if waiter in done and not waiter.cancelled() and (exc := waiter.exception()) is not None:
            raise exc  # the polling worker ended on a terminal error (bad token, webhook mode ...)
        LOG.info(
            "stop requested: draining in-flight handlers (up to %.0fs)", settings.shutdown_timeout
        )
        await bot.stop_polling(timeout=settings.shutdown_timeout, drain=True)
        cursor = await bot.storage.cursors.get(identity.bot.bot_id)
        LOG.info("stopped cleanly; stored cursor=%s", cursor)
        return 0
    finally:
        health.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await health
        with contextlib.suppress(OSError):
            settings.health_file.unlink()


# ------------------------------------------------------------------------------------------- modes
async def run_demo(seconds: float) -> int:
    """Zero-setup self-test with the in-process fake server (needs nothing but the SDK)."""
    from AnarchyBots.testing import (
        FakeAnarchyServer,
    )  # shipped in the wheel; only imported for --demo

    server = FakeAnarchyServer(seed=3, queue_starts_active=True, long_poll_scale=0.01)
    thread = server.add_thread(thread_id="48213")
    fake = server.create_bot(name="Container bot")
    server.add_bot_to_thread(fake, thread)
    ana = server.create_user("Ana")
    server.say(thread, ana, "!ping")
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        settings = Settings("48213", str(Path(tmp) / "cursor.db"), Path(tmp) / "healthy", 5.0)
        config = ClientConfig.docker_worker(sqlite_path=settings.cursor_db)
        stop = asyncio.Event()
        async with AsyncAnarchyClient(
            fake.token, config=config, httpx_transport=server.async_transport()
        ) as bot:
            runner = asyncio.create_task(serve(bot, settings, stop, after="0"))
            deadline = time.monotonic() + seconds + 5
            while time.monotonic() < deadline and not any(  # noqa: ASYNC110 - polls the fake server's state
                m.author_kind == "bot" for m in thread.messages.values()
            ):
                await asyncio.sleep(0.02)
            print("health file written while polling:", settings.health_file.exists())
            stop.set()  # what SIGTERM does
            code = await runner
        print(
            "worker replies:",
            [m.content for m in thread.messages.values() if m.author_kind == "bot"],
        )
        print("exit code:", code)
        return code


async def run_real(args: argparse.Namespace) -> int:
    try:
        token = read_token()
        settings = read_settings(thread_id=args.thread_id)
    except ConfigurationError as exc:
        LOG.error("configuration error: %s", exc)
        return EX_CONFIG
    config = ClientConfig.docker_worker(sqlite_path=settings.cursor_db)
    stop = asyncio.Event()
    stop_on_signals(asyncio.get_running_loop(), stop)
    try:
        async with AsyncAnarchyClient(token, config=config) as bot:
            return await serve(bot, settings, stop, after=None)
    except (AuthenticationError, WebhookModeError, ConfigurationError) as exc:
        LOG.error(
            "fatal: %s (%s) - not retrying",
            type(exc).__name__,
            exc.cause if hasattr(exc, "cause") else "",
        )
        return EX_CONFIG


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument(
        "--demo", action="store_true", help="run against an in-process fake server (no network)"
    )
    parser.add_argument(
        "--healthcheck",
        action="store_true",
        help="exit 0 if the worker is healthy (Docker HEALTHCHECK)",
    )
    parser.add_argument(
        "--thread-id", default=None, help="chat to answer in (default: $ANARCHY_THREAD_ID)"
    )
    parser.add_argument("--seconds", type=float, default=3.0, help="demo duration upper bound")
    args = parser.parse_args(None if argv is None else list(argv))
    logging.basicConfig(
        level=os.environ.get("LOG_LEVEL", "INFO"),
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    for noisy in (
        "httpx",
        "httpcore",
    ):  # per-request INFO lines add nothing here (no secrets, just noise)
        logging.getLogger(noisy).setLevel(logging.WARNING)
    if args.healthcheck:
        return healthcheck(Path(os.environ.get("HEALTH_FILE", DEFAULT_HEALTH_FILE)))
    return asyncio.run(run_demo(args.seconds) if args.demo else run_real(args))


if __name__ == "__main__":
    try:
        raise SystemExit(main(sys.argv[1:]))
    except KeyboardInterrupt:
        raise SystemExit(130) from None
