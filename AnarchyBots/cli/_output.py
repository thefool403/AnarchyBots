"""Terminal output for the CLI: sanitising, secret scrubbing, tables and JSON.

Everything the CLI prints goes through :class:`Printer`, which

* **scrubs secrets** (the resolved bot token, ``anb_...`` tokens, ``Authorization`` values, webhook
  signatures, LiveKit-style JWTs, proxy credentials) from every line it writes, as a last line of defence
  on top of the SDK's own redaction;
* **neutralises server-supplied text** (:func:`safe_text`): chat text, nicknames and titles are untrusted
  input, so control characters (terminal escape sequences!) and bidirectional-override characters are
  rendered as visible escapes (``\\x1b``, ``\\u202e``) instead of being sent to the terminal;
* renders **tables** either as aligned plain text or, when the optional ``rich`` package (the ``cli``
  extra) is installed and the output is a colour-capable terminal, with ``rich``;
* renders **JSON** deterministically (ASCII-only, ``indent=2``) so output can be diffed and piped.

Source hygiene: this file never contains a literal bidirectional-control character (that would be a
"trojan source" hazard in the very module that defends against them); they are listed by code point.
"""

from __future__ import annotations

import importlib.util
import json
import re
from io import StringIO
from typing import TYPE_CHECKING, Any, Final, TextIO
from urllib.parse import urlsplit

from AnarchyBots.utils.redact import redact_text

if TYPE_CHECKING:
    from collections.abc import Iterable, Mapping, Sequence

__all__ = [
    "Printer",
    "mask_url",
    "plain_table",
    "prune_wire",
    "rich_available",
    "safe_text",
]

# Characters that must never reach a terminal verbatim, listed as code points.
_BIDI_AND_SEPARATORS: Final = (
    0x061C,  # arabic letter mark
    0x200E,  # left-to-right mark
    0x200F,  # right-to-left mark
    0x2028,  # line separator
    0x2029,  # paragraph separator
    *range(0x202A, 0x202F),  # embeddings and overrides (LRE RLE PDF LRO RLO)
    *range(0x2066, 0x206A),  # isolates (LRI RLI FSI PDI)
)
# C0 controls (tab/newline/CR are escaped too), DEL and C1 controls, plus the code points above.
_UNSAFE_RE: Final = re.compile(
    "[\x00-\x1f\x7f-\x9f" + "".join(chr(code) for code in _BIDI_AND_SEPARATORS) + "]"
)
_NAMED_ESCAPES: Final = {"\t": "\\t", "\n": "\\n", "\r": "\\r"}
_ELLIPSIS: Final = "..."


def _escape_char(match: re.Match[str]) -> str:
    char = match.group(0)
    named = _NAMED_ESCAPES.get(char)
    if named is not None:
        return named
    code = ord(char)
    return f"\\x{code:02x}" if code <= 0xFF else f"\\u{code:04x}"


def safe_text(value: object, limit: int | None = None) -> str:
    """Render ``value`` as one line that is safe to print on a terminal.

    Control characters and bidirectional overrides become visible escapes (backslash-x1b,
    backslash-u202e), newlines become a visible backslash-n; ``None`` becomes ``-``. ``limit``
    truncates the *escaped* text with an ellipsis, so a cut can never leave a raw control character
    behind (it may end inside a visible escape sequence, which is harmless).
    """
    if value is None:
        return "-"
    text = _UNSAFE_RE.sub(_escape_char, str(value))
    if limit is not None and limit > 0 and len(text) > limit:
        return text[: max(limit - len(_ELLIPSIS), 0)] + _ELLIPSIS
    return text


def mask_url(url: str | None) -> str | None:
    """Show only ``scheme://host[:port]`` of a URL (webhook routes may carry a secret path token).

    A path or query is replaced by ``/...``; credentials in the URL are dropped.
    """
    if not url:
        return None
    try:
        parts = urlsplit(url)
        host = parts.hostname or ""
        port = f":{parts.port}" if parts.port else ""
    except ValueError:
        return "<invalid url>"
    if not parts.scheme or not host:
        return "<invalid url>"
    suffix = "/..." if (parts.path.strip("/") or parts.query or parts.fragment) else ""
    return f"{parts.scheme}://{host}{port}{suffix}"


def rich_available() -> bool:
    """``True`` when the optional ``rich`` package (the ``cli`` extra) can be imported."""
    return importlib.util.find_spec("rich") is not None


def plain_table(headers: Sequence[str], rows: Sequence[Sequence[str]]) -> list[str]:
    """Aligned plain-text table lines (cells are expected to be :func:`safe_text` already)."""
    widths = [len(h) for h in headers]
    for row in rows:
        for i, cell in enumerate(row):
            widths[i] = max(widths[i], len(cell))
    lines = ["  ".join(h.ljust(w) for h, w in zip(headers, widths, strict=True)).rstrip()]
    lines.append("  ".join("-" * w for w in widths))
    lines.extend(
        "  ".join(cell.ljust(w) for cell, w in zip(row, widths, strict=True)).rstrip()
        for row in rows
    )
    return lines


class Printer:
    """The single place the CLI writes to ``stdout`` / ``stderr``.

    Args:
        stdout / stderr: Text streams (injected by tests).
        json_mode: ``--json``: commands emit machine-readable JSON on stdout.
        color: Allow ``rich`` rendering (also requires a TTY on stdout and the package installed).
    """

    def __init__(
        self,
        stdout: TextIO,
        stderr: TextIO,
        *,
        json_mode: bool = False,
        color: bool = True,
    ) -> None:
        self.stdout = stdout
        self.stderr = stderr
        self.json_mode = json_mode
        self._color = color
        self._secrets: list[str] = []

    # ------------------------------------------------------------------ secrets
    def add_secret(self, value: str) -> None:
        """Register an exact secret string that must never be printed."""
        if value and value not in self._secrets:
            self._secrets.append(value)

    def scrub(self, text: str) -> str:
        """Remove every known secret shape and registered secret from ``text``."""
        return redact_text(text, self._secrets)

    # ------------------------------------------------------------------ raw writes
    @staticmethod
    def _write(stream: TextIO, text: str) -> None:
        try:
            stream.write(text)
        except UnicodeEncodeError:
            encoding = getattr(stream, "encoding", None) or "ascii"
            stream.write(text.encode(encoding, "backslashreplace").decode(encoding))
        flush = getattr(stream, "flush", None)
        if callable(flush):
            flush()

    def out(self, text: str = "") -> None:
        """Write one scrubbed line to stdout."""
        self._write(self.stdout, self.scrub(text) + "\n")

    def err(self, text: str = "") -> None:
        """Write one scrubbed line to stderr."""
        self._write(self.stderr, self.scrub(text) + "\n")

    # ------------------------------------------------------------------ structured
    @staticmethod
    def dumps(data: Any, *, compact: bool = False) -> str:
        """Deterministic JSON text (ASCII only, so bidi/control tricks cannot reach the terminal)."""
        if compact:
            return json.dumps(data, ensure_ascii=True, separators=(",", ":"), default=str)
        return json.dumps(data, ensure_ascii=True, indent=2, default=str)

    def json(self, data: Any) -> None:
        """Pretty JSON document on stdout."""
        self.out(self.dumps(data))

    def jsonl(self, data: Any) -> None:
        """One compact JSON object per line on stdout (streaming output)."""
        self.out(self.dumps(data, compact=True))

    def kv(self, rows: Iterable[tuple[str, object]]) -> None:
        """Aligned ``key  value`` lines; values are sanitised."""
        items = [(key, safe_text(value)) for key, value in rows]
        width = max((len(key) for key, _ in items), default=0)
        for key, value in items:
            self.out(f"{key.ljust(width)}  {value}")

    def table(
        self,
        headers: Sequence[str],
        rows: Sequence[Sequence[object]],
        *,
        title: str | None = None,
    ) -> None:
        """Print a table (plain text, or ``rich`` on a colour terminal when installed)."""
        cells = [[safe_text(cell) for cell in row] for row in rows]
        if self._use_rich():
            self._write(self.stdout, self.scrub(self._rich_table(headers, cells, title)))
            return
        if title:
            self.out(safe_text(title))
        for line in plain_table(headers, cells):
            self.out(line)

    # ------------------------------------------------------------------ rich (optional)
    def _use_rich(self) -> bool:
        isatty = getattr(self.stdout, "isatty", None)
        return (
            self._color
            and not self.json_mode
            and callable(isatty)
            and bool(isatty())
            and rich_available()
        )

    def _rich_table(
        self, headers: Sequence[str], cells: Sequence[Sequence[str]], title: str | None
    ) -> str:
        from rich import box
        from rich.console import Console
        from rich.table import Table
        from rich.text import Text

        encoding = (getattr(self.stdout, "encoding", None) or "ascii").lower()
        style = box.SIMPLE_HEAD if encoding.startswith("utf") else box.ASCII
        buffer = StringIO()
        # ``Text`` cells (never ``str``) so server-supplied text can never be parsed as rich markup.
        console = Console(
            file=buffer,
            force_terminal=True,
            color_system="standard",
            highlight=False,
            markup=False,
            emoji=False,
            width=120,
        )
        table = Table(title=safe_text(title) if title else None, box=style, header_style="bold")
        for header in headers:
            table.add_column(header)
        for row in cells:
            table.add_row(*(Text(cell) for cell in row))
        console.print(table)
        return buffer.getvalue()


def prune_wire(data: Mapping[str, Any], deny: frozenset[str]) -> dict[str, Any]:
    """Recursively copy ``data`` without the keys in ``deny`` (used to hide chat text by default)."""

    def walk(value: Any) -> Any:
        if isinstance(value, dict):
            return {k: walk(v) for k, v in value.items() if k not in deny}  # pyright: ignore[reportUnknownVariableType]
        if isinstance(value, list):
            return [walk(v) for v in value]  # pyright: ignore[reportUnknownVariableType]
        return value

    return {k: walk(v) for k, v in data.items() if k not in deny}
