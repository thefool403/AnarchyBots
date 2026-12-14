"""Extract and execute the Python samples in the documentation.

Convention (first non-blank line inside a fenced ``python`` block):

``# doctest: run``
    Execute the block as a normal script (``asyncio.run(main())`` works as it would for a user).
``# doctest: run-async``
    Execute with top-level ``await`` / ``async with`` allowed (the block is a *snippet*).
``# doctest: skip``
    Never executed, only syntax-checked (needs a real network, Docker, a framework server...).
``# doctest: nocheck``
    Illustrative pseudo-code (stacked decorators, ``...`` placeholders in invalid positions): neither executed nor
    checked. Use sparingly: every unmarked block must parse.

A sample can be preceded by an HTML comment ``<!-- doctest-setup ... -->`` (invisible when rendered) whose
Python body is executed first in the same namespace, e.g. to make a user write ``!ping`` in the fake chat.

Blocks without a marker are only syntax-checked (``ast.parse``), so a typo can never sit in the docs
unnoticed. Executed blocks run against an in-process :class:`~AnarchyBots.testing.FakeAnarchyServer` and
**never touch the network**: while a block runs, the SDK clients' constructors get the fake server's transport
injected (unless the block passes its own ``httpx_transport``), so samples can be written exactly as a user
would write them (``AsyncAnarchyClient(token=TOKEN)``).

Names available to executed blocks:

``TOKEN``              token of a *developer* bot that is a member of the chat ``THREAD_ID``
``THREAD_ID``          id of that chat (``"48213"``-style, a string)
``COMMUNITY_TOKEN``    token of a *community* bot, member of the same chat
``ROOM_THREAD_ID``     chat id of a live room of the community bot
``server``             the :class:`FakeAnarchyServer` (``server.say(...)``, ``server.push_event(...)``)
``fake_bot`` / ``fake_community_bot`` / ``thread`` / ``user``   the fake-world objects behind them
``WEBHOOK_SECRET``     webhook secret of ``fake_bot`` (``server.set_webhook`` is *not* called for you)

Usage::

    python scripts/check_doc_samples.py            # README.md + docs/**/*.md
    python scripts/check_doc_samples.py docs/quickstart.md --list
"""

from __future__ import annotations

import ast
import asyncio
import contextlib
import faulthandler
import functools
import inspect
import re
import sys
import traceback
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator

ROOT = Path(__file__).resolve().parent.parent

_FENCE = re.compile(r"^(?P<indent>[ \t]*)```(?P<info>[^\n`]*)$")
_MARKER = re.compile(r"^#\s*doctest:\s*(?P<mode>run-async|run|skip|nocheck)\s*$")
_PYTHON_INFOS = {"python", "py", "python3"}
_SETUP_OPEN = "<!-- doctest-setup"

#: Pages whose ``python`` fences are deliberately pseudo-code (frozen interface listings): not syntax-checked.
#: Keep this as short as possible; elsewhere an illustrative fragment is marked ``# doctest: nocheck``.
EXEMPT_SYNTAX_PAGES = frozenset({"docs/architecture.md"})

BLOCK_TIMEOUT_S = 90  # seconds per executed sample (the script exits with a traceback if exceeded)
RUN, RUN_ASYNC, SKIP, CHECK, NOCHECK = "run", "run-async", "skip", "check", "nocheck"


@dataclass(frozen=True)
class Block:
    """One fenced Python block of a Markdown file."""

    path: Path
    line: int  # 1-based line of the opening fence
    code: str
    mode: str  # run | run-async | skip | check (syntax only)
    setup: str = ""  # body of a preceding ``<!-- doctest-setup ... -->`` comment, if any

    @property
    def id(self) -> str:
        try:
            rel = self.path.resolve().relative_to(ROOT)
        except ValueError:
            rel = self.path
        return f"{rel.as_posix()}:{self.line}"


def _preceding_setup(lines: list[str], fence_index: int) -> str:
    """Body of an HTML ``doctest-setup`` comment that ends right above the fence (blank lines allowed)."""
    j = fence_index - 1
    while j >= 0 and not lines[j].strip():
        j -= 1
    if j < 0 or not lines[j].strip().endswith("-->"):
        return ""
    end = j
    while j >= 0 and _SETUP_OPEN not in lines[j]:
        if j < end and "<!--" in lines[j]:
            return ""  # another comment: not ours
        j -= 1
    if j < 0:
        return ""
    body = lines[j : end + 1]
    body[0] = body[0].split(_SETUP_OPEN, 1)[1]
    body[-1] = body[-1].rsplit("-->", 1)[0]
    return "\n".join(body).strip("\n") + "\n"


def iter_blocks(path: Path) -> Iterator[Block]:
    """Yield the Python fenced blocks of ``path`` (``python``/``py`` fences only)."""
    lines = path.read_text(encoding="utf-8").splitlines()
    i = 0
    while i < len(lines):
        match = _FENCE.match(lines[i])
        if match is None:
            i += 1
            continue
        indent = match.group("indent")
        info = match.group("info").strip().split()
        start = i
        i += 1
        body: list[str] = []
        while i < len(lines) and not lines[i].strip().startswith("```"):
            body.append(lines[i].removeprefix(indent))
            i += 1
        i += 1  # closing fence
        if not info or info[0].lower() not in _PYTHON_INFOS:
            continue
        code = "\n".join(body) + "\n"
        mode = CHECK
        for raw in body:
            if raw.strip():
                marker = _MARKER.match(raw.strip())
                if marker:
                    mode = marker.group("mode")
                break
        yield Block(
            path=path, line=start + 1, code=code, mode=mode, setup=_preceding_setup(lines, start)
        )


def collect(paths: list[Path] | None = None) -> list[Block]:
    """All Python blocks of the given Markdown files (default: README.md and docs/**/*.md)."""
    if not paths:
        paths = [ROOT / "README.md", *sorted((ROOT / "docs").rglob("*.md"))]
    blocks: list[Block] = []
    for path in paths:
        if path.is_file():
            blocks.extend(iter_blocks(path))
    return blocks


def check_syntax(block: Block) -> None:
    """Raise ``SyntaxError`` if the block does not parse (top-level ``await`` is fine)."""
    if block.mode == NOCHECK or block.id.rsplit(":", 1)[0] in EXEMPT_SYNTAX_PAGES:
        return
    ast.parse(block.code, filename=block.id)


def _has_custom_origin(config: Any) -> bool:
    """A sample that points the client at its own ``base_url`` (e.g. ``fake.serve()``) keeps real HTTP."""
    from AnarchyBots.constants import DEFAULT_BASE_URL

    http = getattr(config, "http", None)
    base_url = getattr(http, "base_url", DEFAULT_BASE_URL)
    return str(base_url).rstrip("/") != DEFAULT_BASE_URL.rstrip("/")


class Harness:
    """The fake world a sample runs in. Create one per executed block (state never leaks)."""

    def __init__(self) -> None:
        from AnarchyBots.testing import FakeAnarchyServer

        # Upstream only starts keeping events after the first ``GET /events``; the samples' hidden setup
        # writes messages *before* the sample starts polling, so keep events from the start here.
        self.server = FakeAnarchyServer(queue_starts_active=True)
        self.fake_bot = self.server.create_bot(kind="developer", name="Demo bot")
        self.fake_community_bot = self.server.create_bot(
            kind="community", name="Community DJ", ndc_id=12
        )
        self.thread = self.server.add_thread(title="General", ndc_id=12)
        self.server.add_bot_to_thread(self.fake_bot, self.thread)
        self.server.add_bot_to_thread(self.fake_community_bot, self.thread)
        self.user = self.server.create_user("Ana", role=101, level=7)
        self.room = self.server.add_live_room(ndc_id=12, title="Music", channel_type="voice")
        self._patches: list[Callable[[], None]] = []

    @property
    def namespace(self) -> dict[str, Any]:
        return {
            "__name__": "__doc_sample__",
            "TOKEN": self.fake_bot.token,
            "COMMUNITY_TOKEN": self.fake_community_bot.token,
            "THREAD_ID": self.thread.thread_id,
            "ROOM_THREAD_ID": self.room.thread_id,
            "WEBHOOK_SECRET": self.fake_bot.webhook_secret or "whsec_test_0123456789abcdef",
            "server": self.server,
            "fake_bot": self.fake_bot,
            "fake_community_bot": self.fake_community_bot,
            "thread": self.thread,
            "user": self.user,
        }

    def __enter__(self) -> Harness:
        from AnarchyBots.async_client import AsyncAnarchyClient
        from AnarchyBots.client import AnarchyClient

        for cls, make in (
            (AsyncAnarchyClient, self.server.async_transport),
            (AnarchyClient, self.server.sync_transport),
        ):
            original = cls.__init__

            @functools.wraps(original)
            def patched(
                self_: Any,
                *args: Any,
                _original: Any = original,
                _make: Any = make,
                **kwargs: Any,
            ) -> None:
                if not _has_custom_origin(kwargs.get("config")):
                    kwargs.setdefault("httpx_transport", _make())
                _original(self_, *args, **kwargs)

            cls.__init__ = patched  # type: ignore[assignment,method-assign]
            self._patches.append(functools.partial(setattr, cls, "__init__", original))
        return self

    def __exit__(self, *exc: object) -> None:
        for undo in reversed(self._patches):
            undo()
        self._patches.clear()


def run_block(block: Block) -> None:
    """Execute a ``run`` / ``run-async`` block in a fresh :class:`Harness`."""
    if block.mode not in {RUN, RUN_ASYNC}:
        msg = f"{block.id}: not an executable block (mode={block.mode})"
        raise ValueError(msg)
    flags = 0
    if block.mode == RUN_ASYNC:
        flags |= ast.PyCF_ALLOW_TOP_LEVEL_AWAIT
    code = compile(block.code, block.id, "exec", flags=flags, dont_inherit=True)
    with Harness() as harness:
        namespace = harness.namespace
        if block.setup:
            exec(compile(block.setup, f"{block.id} (setup)", "exec", dont_inherit=True), namespace)
        result = eval(code, namespace)
        if inspect.iscoroutine(result):
            asyncio.run(result)


def main(argv: list[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    list_only = "--list" in args
    paths = [Path(a) for a in args if not a.startswith("--")]
    blocks = collect([p if p.is_absolute() else Path.cwd() / p for p in paths] or None)
    failures: list[str] = []
    counts = {RUN: 0, RUN_ASYNC: 0, SKIP: 0, CHECK: 0, NOCHECK: 0}
    for block in blocks:
        counts[block.mode] += 1
        if list_only:
            print(f"{block.id}  [{block.mode}]")
            continue
        try:
            check_syntax(block)
            if block.mode in {RUN, RUN_ASYNC}:
                # A sample that waits forever (e.g. polls a queue nothing fills) must fail loudly, not hang CI.
                faulthandler.dump_traceback_later(BLOCK_TIMEOUT_S, exit=True)
                try:
                    with contextlib.redirect_stdout(sys.stderr):  # keep the report on stdout clean
                        run_block(block)
                finally:
                    faulthandler.cancel_dump_traceback_later()
        except BaseException as exc:
            if isinstance(exc, KeyboardInterrupt):
                raise
            failures.append(block.id)
            print(f"FAIL {block.id} [{block.mode}]: {type(exc).__name__}: {exc}")
            traceback.print_exc(limit=4)
    if not list_only:
        total = len(blocks)
        print(
            f"{total} python blocks: {counts[RUN]} run, {counts[RUN_ASYNC]} run-async, "
            f"{counts[SKIP]} skip, {counts[CHECK]} syntax-only, {counts[NOCHECK]} nocheck; {len(failures)} failed"
        )
    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(main())
