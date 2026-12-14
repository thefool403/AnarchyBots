"""Shared helpers for the examples (NOT part of the SDK; copy what you need).

Every example can run in two modes:

* ``--demo`` - zero setup: an in-process :class:`~AnarchyBots.testing.FakeAnarchyServer` plays the
  Anarchy API with synthetic credentials and a scripted chat, so the example runs for a few seconds
  and exits 0. Nothing leaves your machine.
* real mode - the bot token is read from the ``ANARCHY_BOT_TOKEN`` environment variable (never from
  the command line) and the example talks to the real API. Examples that post messages require an
  explicit ``--thread-id`` (or ``ANARCHY_THREAD_ID``) and print what they are about to do first. The
  SDK itself never reads the environment; only these *examples* do, explicitly.

Typical use::

    from _demo_support import open_async, parse_demo_args, run_for

    async def main(argv=None) -> int:
        args = parse_demo_args(__doc__, argv=argv)
        async with open_async(args, will="reply to !ping in the chat") as session:
            bot = session.bot                      # an AsyncAnarchyClient
            ...
            if session.demo:                       # scripted chat in demo mode only
                session.demo.say("!ping")
            await run_for(args.seconds)
        return 0

``session.demo`` is a :class:`DemoWorld` (``None`` in real mode) with helpers to script a chat
(``say``, ``press``), to read what the bot posted (``bot_messages``, ``transcript``) and to build more
clients/bots (``async_client``, ``sync_client``, ``add_bot``).
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import os
import sys
import time
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from AnarchyBots import AnarchyClient, AsyncAnarchyClient
from AnarchyBots.auth import SecretToken
from AnarchyBots.testing import (
    FakeAnarchyServer,
    FakeBot,
    FakeThread,
    FakeUser,
    StoredMessage,
)

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Callable, Iterator, Sequence

__all__ = [
    "DemoWorld",
    "ExampleSession",
    "demo_server",
    "get_token_from_env",
    "main_guard",
    "open_async",
    "open_sync",
    "parse_demo_args",
    "run_for",
]


def _harden_stdio() -> None:
    """Never crash on printing chat text: replace what a legacy console encoding (cp1252...) can't show."""
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure is not None:
            with contextlib.suppress(Exception):
                reconfigure(errors="replace")


_harden_stdio()

TOKEN_ENV = "ANARCHY_BOT_TOKEN"  # the NAME of the variable, not a secret
THREAD_ENV = "ANARCHY_THREAD_ID"


# --------------------------------------------------------------------------------------- arguments
def parse_demo_args(
    description: str | None = None,
    *,
    argv: Sequence[str] | None = None,
    extra: Callable[[argparse.ArgumentParser], None] | None = None,
) -> argparse.Namespace:
    """Parse the options every example shares (``--demo``, ``--thread-id``, ``--seconds``).

    There is deliberately **no** ``--token`` option: a token on a command line ends up in shell history
    and process listings. Use the ``ANARCHY_BOT_TOKEN`` environment variable.
    """
    parser = argparse.ArgumentParser(
        description=description, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument(
        "--demo",
        action="store_true",
        help="run against an in-process fake Anarchy server with synthetic credentials (no setup, no network)",
    )
    parser.add_argument(
        "--thread-id",
        default=os.environ.get(THREAD_ENV),
        help=f"chat (thread) id to act in (default: ${THREAD_ENV}); required in real mode when the example posts",
    )
    parser.add_argument(
        "--seconds",
        type=float,
        default=3.0,
        help="how long the example runs before shutting down gracefully (default: %(default)s)",
    )
    if extra is not None:
        extra(parser)
    return parser.parse_args(None if argv is None else list(argv))


def get_token_from_env(var: str = TOKEN_ENV) -> SecretToken:
    """Return the bot token from ``var`` as a :class:`~AnarchyBots.auth.SecretToken` (repr is masked).

    Exits with a clear message naming the variable when it is missing; the value is never printed.
    """
    value = os.environ.get(var, "").strip()
    if not value:
        raise SystemExit(
            f"error: set the {var} environment variable to your bot token "
            "(it is never accepted as a command-line argument), or run with --demo."
        )
    return SecretToken(value)


def _require_thread(args: argparse.Namespace) -> str:
    thread_id = getattr(args, "thread_id", None)
    if not thread_id:
        raise SystemExit(
            f"error: real mode posts to a chat, so give an explicit --thread-id (or set {THREAD_ENV}). "
            "Use a TEST chat in a TEST community. Or run with --demo."
        )
    return str(thread_id)


# ------------------------------------------------------------------------------------------ waiting
async def run_for(
    seconds: float,
    *,
    until: Callable[[], bool] | None = None,
    interval: float = 0.02,
) -> bool:
    """Sleep up to ``seconds``; return early (``True``) as soon as ``until()`` is truthy.

    Returns ``False`` when the time ran out first (or when no predicate was given).
    """
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if until is not None and until():
            return True
        await asyncio.sleep(min(interval, max(0.0, deadline - time.monotonic())))
    return bool(until is not None and until())


# --------------------------------------------------------------------------------------- demo world
class DemoWorld:
    """An in-process fake Anarchy API with one chat, two people and one (or more) bots.

    Usable as ``with demo_server() as demo`` or ``async with demo_server() as demo`` (there is nothing to
    release; the context managers exist so examples read like real resources).

    Attributes:
        server: the :class:`~AnarchyBots.testing.FakeAnarchyServer` (full admin API for scripting).
        bot / bots: the default bot (and all bots) as :class:`~AnarchyBots.testing.FakeBot`; their
            ``token`` is synthetic and only handed to the SDK clients, never printed.
        thread: the default chat (``thread_id`` ``"48213"``).
        user / staff: two people - ``Ana`` (not a member, role ``None``) and ``Leo`` (leader, role 101).
    """

    def __init__(
        self,
        *,
        bots: int = 1,
        kind: str = "developer",
        seed: int = 7,
        bot_name: str = "Demo bot",
        long_poll_scale: float = 0.01,
    ) -> None:
        if bots < 1:
            raise ValueError("bots must be >= 1")
        # queue_starts_active: events scripted before the first poll are kept (instead of waiting for
        # the "wake the queue" call the real service needs).
        self.server = FakeAnarchyServer(
            seed=seed, queue_starts_active=True, long_poll_scale=long_poll_scale
        )
        self.thread: FakeThread = self.server.add_thread(thread_id="48213", title="General")
        self.user: FakeUser = self.server.create_user("Ana", role=None, level=7)
        self.staff: FakeUser = self.server.create_user("Leo", role=101, level=12)
        self.bots: list[FakeBot] = []
        self._threads: dict[str, FakeThread] = {}
        first = self.server.create_bot(kind=kind, name=bot_name if bots == 1 else f"{bot_name} 1")
        self.server.add_bot_to_thread(first, self.thread)
        self.bots.append(first)
        self._threads[first.bot_id] = self.thread
        for index in range(2, bots + 1):
            self.add_bot(f"{bot_name} {index}", kind=kind)

    # -- bots and clients ---------------------------------------------------------------------
    @property
    def bot(self) -> FakeBot:
        return self.bots[0]

    def add_bot(self, name: str, *, kind: str = "developer", own_thread: bool = True) -> FakeBot:
        """Create another bot (in its own chat by default, so replies of different bots never mix)."""
        bot = self.server.create_bot(kind=kind, name=name)
        thread = (
            self.server.add_thread(title=name, thread_id=str(48213 + len(self.bots)))
            if own_thread
            else self.thread
        )
        self.server.add_bot_to_thread(bot, thread)
        self.bots.append(bot)
        self._threads[bot.bot_id] = thread
        return bot

    def thread_of(self, bot: FakeBot | None = None) -> FakeThread:
        """The chat ``bot`` (default: the first bot) lives in."""
        return self._threads[(bot or self.bot).bot_id]

    def async_client(self, bot: FakeBot | None = None, **kwargs: Any) -> AsyncAnarchyClient:
        """An :class:`AsyncAnarchyClient` for ``bot`` whose HTTP goes to the in-process fake server."""
        target = bot or self.bot
        return AsyncAnarchyClient(
            target.token, httpx_transport=self.server.async_transport(), **kwargs
        )

    def sync_client(self, bot: FakeBot | None = None, **kwargs: Any) -> AnarchyClient:
        """An :class:`AnarchyClient` (blocking) for ``bot`` on the same fake server."""
        target = bot or self.bot
        return AnarchyClient(target.token, httpx_transport=self.server.sync_transport(), **kwargs)

    # -- scripted chat ------------------------------------------------------------------------
    def say(
        self,
        text: str,
        *,
        bot: FakeBot | None = None,
        staff: bool = False,
        user: FakeUser | None = None,
        reply_to: str | None = None,
    ) -> StoredMessage:
        """A person writes ``text`` in ``bot``'s chat (Ana, or Leo with ``staff=True``)."""
        author = user or (self.staff if staff else self.user)
        return self.server.say(self.thread_of(bot), author, text, reply_to=reply_to)

    def press(
        self,
        message_id: str,
        button_id: str,
        *,
        bot: FakeBot | None = None,
        user: FakeUser | None = None,
    ) -> dict[str, Any]:
        """A person presses button ``button_id`` of the bot's message ``message_id``."""
        return self.server.press_button(
            self.thread_of(bot), message_id, button_id, user or self.user
        )

    def bot_messages(
        self, bot: FakeBot | None = None, *, thread: FakeThread | None = None
    ) -> list[StoredMessage]:
        """What the bot posted (oldest first, deleted messages excluded)."""
        target = bot or self.bot
        chat = thread or self.thread_of(target)
        return [
            m
            for m in chat.messages.values()
            if m.author_kind == "bot" and m.bot_id == target.bot_id and not m.deleted
        ]

    def transcript(self, bot: FakeBot | None = None) -> list[str]:
        """The whole chat as ``"<author>: <text>"`` lines (photos/embeds are summarised)."""
        chat = self.thread_of(bot)
        lines: list[str] = []
        for m in chat.messages.values():
            if m.deleted:
                continue
            who = m.author_nickname or ("bot" if m.author_kind == "bot" else "?")
            if m.is_photo:
                body = "[photo]"
            elif m.embed:
                body = f"[embed: {m.embed.get('title', '')}] {m.text or ''}".strip()
            else:
                body = m.content or ""
            suffix = f"  [buttons: {', '.join(b['id'] for b in m.buttons)}]" if m.buttons else ""
            lines.append(f"{who}: {body}{suffix}")
        return lines

    async def wait_for(
        self, predicate: Callable[[], bool], *, seconds: float = 5.0, interval: float = 0.02
    ) -> bool:
        """Wait until ``predicate()`` (e.g. 'the bot answered'); ``False`` on timeout."""
        return await run_for(seconds, until=predicate, interval=interval)

    # -- context-manager sugar ----------------------------------------------------------------
    def __enter__(self) -> DemoWorld:
        return self

    def __exit__(self, *exc_info: object) -> None:
        return None

    async def __aenter__(self) -> DemoWorld:
        return self

    async def __aexit__(self, *exc_info: object) -> None:
        return None


def demo_server(**kwargs: Any) -> DemoWorld:
    """Start an in-process fake Anarchy world (see :class:`DemoWorld`); a sync *and* async context manager."""
    return DemoWorld(**kwargs)


# --------------------------------------------------------------------------------------- sessions
@dataclass(frozen=True)
class ExampleSession:
    """What an example works with: the client, the chat to act in, and the demo world (if any)."""

    bot: Any  # AsyncAnarchyClient or AnarchyClient
    thread_id: str | None
    demo: DemoWorld | None

    @property
    def is_demo(self) -> bool:
        return self.demo is not None


def _announce_real_mode(will: str, thread_id: str | None) -> None:
    where = f" in chat {thread_id}" if thread_id else ""
    print(
        f"[real API mode] This example will {will}{where}. "
        "Use a test bot and a test community. Ctrl-C stops it.",
        flush=True,
    )


@contextlib.asynccontextmanager
async def open_async(
    args: argparse.Namespace,
    *,
    will: str,
    needs_thread: bool = True,
    demo_kwargs: dict[str, Any] | None = None,
    **client_kwargs: Any,
) -> AsyncIterator[ExampleSession]:
    """Yield an :class:`ExampleSession` with an :class:`AsyncAnarchyClient`, closed on exit.

    Demo mode (``--demo``): fake server + synthetic token. Real mode: the token comes from
    ``ANARCHY_BOT_TOKEN``; with ``needs_thread`` an explicit ``--thread-id`` is required and ``will``
    (what the example is about to do) is printed first.
    """
    if args.demo:
        world = demo_server(**(demo_kwargs or {}))
        client = world.async_client(**client_kwargs)
        try:
            yield ExampleSession(client, world.thread.thread_id, world)
        finally:
            await client.aclose()
        return
    thread_id = _require_thread(args) if needs_thread else getattr(args, "thread_id", None)
    token = get_token_from_env()
    _announce_real_mode(will, thread_id)
    client = AsyncAnarchyClient(token, **client_kwargs)
    try:
        yield ExampleSession(client, thread_id, None)
    finally:
        await client.aclose()


@contextlib.contextmanager
def open_sync(
    args: argparse.Namespace,
    *,
    will: str,
    needs_thread: bool = True,
    demo_kwargs: dict[str, Any] | None = None,
    **client_kwargs: Any,
) -> Iterator[ExampleSession]:
    """Blocking twin of :func:`open_async` (yields a session around an :class:`AnarchyClient`)."""
    if args.demo:
        world = demo_server(**(demo_kwargs or {}))
        client = world.sync_client(**client_kwargs)
        try:
            yield ExampleSession(client, world.thread.thread_id, world)
        finally:
            client.close()
        return
    thread_id = _require_thread(args) if needs_thread else getattr(args, "thread_id", None)
    token = get_token_from_env()
    _announce_real_mode(will, thread_id)
    client = AnarchyClient(token, **client_kwargs)
    try:
        yield ExampleSession(client, thread_id, None)
    finally:
        client.close()


def main_guard(main: Callable[..., Any], argv: Sequence[str] | None = None) -> None:
    """Run ``main(argv)`` (sync or async) and exit with its return code; Ctrl-C exits 130."""
    try:
        result = main(argv)
        if asyncio.iscoroutine(result):
            result = asyncio.run(result)
    except KeyboardInterrupt:
        print("interrupted", file=sys.stderr)
        raise SystemExit(130) from None
    raise SystemExit(int(result or 0))
