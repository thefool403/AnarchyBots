"""Prefix detection and a safe argument tokenizer.

Nothing here executes, evaluates or shells out: it only slices a string. Everything is bounded (input
length, token count) so a hostile message cannot make the parser do unbounded work, and every failure
is a :class:`~AnarchyBots.commands.errors.UsageError`, never an arbitrary exception.

Command detection
-----------------
Upstream already parses the bot's *own* prefix and delivers ``event.command`` (``name``, ``args``,
``text``). When that is present the framework trusts it and only re-tokenizes ``text`` (to honour
quotes). :func:`parse_invocation` is the fallback for text the server did not parse (additional
prefixes, or the optional application-level ``/`` and ``\\`` styles) and applies the upstream rule:
a prefix **immediately followed by a letter** (``!play`` is a command; ``!!!`` and ``! hi`` are not).

.. note::
   ``/`` and ``\\`` are *not* valid bot prefixes upstream and are not native slash-command
   registration: they are plain chat text that this library parses on the application side, and only
   when the bot actually receives that text.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import TYPE_CHECKING, Final

from AnarchyBots.commands.errors import CommandRegistrationError, UsageError
from AnarchyBots.constants import ALLOWED_PREFIX_SYMBOLS, Limits

if TYPE_CHECKING:
    from collections.abc import Iterable, Sequence

__all__ = [
    "MAX_COMMAND_NAME",
    "MAX_TOKENS",
    "NAME_RE",
    "ParsedInvocation",
    "Tokens",
    "normalize_prefixes",
    "parse_invocation",
    "quote_token",
    "tokenize",
]

MAX_TOKENS: Final = 64
"""At most this many arguments per invocation."""
MAX_COMMAND_NAME: Final = 32
NAME_RE: Final = re.compile(r"[^\W\d_][\w-]{0,31}")
"""A command name: starts with a letter, then letters/digits/``_``/``-`` (Unicode letters allowed)."""

_SLASH_STYLE: Final = ("/", "\\")
_LDQ: Final = "\N{LEFT DOUBLE QUOTATION MARK}"
_RDQ: Final = "\N{RIGHT DOUBLE QUOTATION MARK}"
_LSQ: Final = "\N{LEFT SINGLE QUOTATION MARK}"
_RSQ: Final = "\N{RIGHT SINGLE QUOTATION MARK}"
_QUOTES: Final = {'"': '"', "'": "'", _LDQ: _RDQ, _LSQ: _RSQ}
_QUOTE_OR_ESCAPE: Final = frozenset(_QUOTES) | {"\\", _RDQ, _RSQ}


@dataclass(frozen=True, slots=True)
class ParsedInvocation:
    """Result of :func:`parse_invocation`: ``!play lofi`` -> ``("!", "play", "lofi")``."""

    prefix: str
    name: str
    rest: str


@dataclass(frozen=True, slots=True)
class Tokens:
    """Tokens of an argument string plus where each one starts in the original text.

    ``starts[i]`` is the offset of token ``i`` (its opening quote, if quoted), used by "rest of line"
    parameters to hand back the raw remaining text with the user's own spacing.
    """

    text: str
    values: tuple[str, ...]
    starts: tuple[int, ...]

    def __len__(self) -> int:
        return len(self.values)

    def rest_from(self, index: int) -> str:
        """The raw text from token ``index`` to the end (``""`` if there is no such token)."""
        if index >= len(self.starts):
            return ""
        return self.text[self.starts[index] :].strip()


def normalize_prefixes(
    prefixes: Iterable[object], *, enable_slash_style: bool = False
) -> tuple[str, ...]:
    """Validate and order prefixes (longest first so ``!!`` wins over ``!``).

    Each prefix is 1-3 symbols out of ``! $ % & * + - = ~ > ;`` (the symbols upstream allows).
    ``/`` and ``\\`` are accepted only with ``enable_slash_style=True``.

    Raises:
        CommandRegistrationError: a prefix is empty, too long, contains an unsupported character or
            is a duplicate.
    """
    allowed = set(ALLOWED_PREFIX_SYMBOLS)
    if enable_slash_style:
        allowed.update(_SLASH_STYLE)
    seen: list[str] = []
    for prefix in prefixes:
        if not isinstance(prefix, str) or not 1 <= len(prefix) <= Limits.PREFIX_MAX:
            raise CommandRegistrationError(
                f"a command prefix must be 1-{Limits.PREFIX_MAX} symbols"
            )
        if any(ch not in allowed for ch in prefix):
            extra = " ('/' and '\\' need enable_slash_style=True)" if not enable_slash_style else ""
            raise CommandRegistrationError(
                f"unsupported command prefix {prefix!r}; allowed symbols: "
                f"{ALLOWED_PREFIX_SYMBOLS!r}{extra}"
            )
        if prefix in seen:
            raise CommandRegistrationError(f"duplicate command prefix {prefix!r}")
        seen.append(prefix)
    if enable_slash_style:
        for prefix in _SLASH_STYLE:
            if prefix not in seen:
                seen.append(prefix)
    return tuple(sorted(seen, key=lambda p: (-len(p), p)))


def parse_invocation(content: str, prefixes: Sequence[str]) -> ParsedInvocation | None:
    """Detect ``<prefix><name> <rest>`` at the very start of ``content``.

    Returns ``None`` when the text is not a command: no matching prefix, the prefix is not directly
    followed by a letter (``!!!``, ``! hi``, ``!1``), the name is malformed/too long, or the name is
    not followed by whitespace/end. Leading whitespace is *not* skipped.
    """
    if not content:
        return None
    for prefix in prefixes:
        if not content.startswith(prefix):
            continue
        match = NAME_RE.match(content, len(prefix))
        if match is None:
            return None
        end = match.end()
        if end < len(content) and not content[end].isspace():
            return None
        return ParsedInvocation(prefix, match.group().casefold(), content[end:].strip())
    return None


def tokenize(
    text: str,
    *,
    max_chars: int = Limits.MESSAGE_MAX_CHARS,
    max_tokens: int = MAX_TOKENS,
) -> Tokens:
    """Split ``text`` into arguments, honouring quotes. Pure string slicing; bounded.

    Rules: whitespace separates tokens; a token that *starts* with a straight double/single quote or
    a typographic (curly) double/single opening quote runs to the matching closing quote (inside, a backslash escapes the closing quote or a backslash);
    a quote in the middle of a word is an ordinary character (so ``don't`` is one token); a closing
    quote must be followed by whitespace or the end.

    Raises:
        UsageError: the text is too long, has too many tokens, an unterminated quote or text glued to
            a closing quote. The message never contains the offending text.
    """
    if len(text) > max_chars:
        raise UsageError("The command is too long.")
    values: list[str] = []
    starts: list[int] = []
    buf: list[str] = []
    in_token = False
    closing: str | None = None
    start = 0
    just_closed = False

    def push() -> None:
        nonlocal in_token, just_closed
        if len(values) >= max_tokens:
            raise UsageError("Too many arguments.")
        values.append("".join(buf))
        starts.append(start)
        buf.clear()
        in_token = False
        just_closed = False

    i = 0
    n = len(text)
    while i < n:
        ch = text[i]
        if closing is not None:
            if ch == "\\" and i + 1 < n and text[i + 1] in (closing, "\\"):
                buf.append(text[i + 1])
                i += 2
                continue
            if ch == closing:
                closing = None
                just_closed = True
            else:
                buf.append(ch)
            i += 1
            continue
        if ch.isspace():
            if in_token:
                push()
            i += 1
            continue
        if just_closed:
            raise UsageError("A closing quote must be followed by a space.")
        if not in_token:
            in_token = True
            start = i
            opener = _QUOTES.get(ch)
            if opener is not None:
                closing = opener
                i += 1
                continue
        buf.append(ch)
        i += 1
    if closing is not None:
        raise UsageError("A quote was opened but never closed.")
    if in_token:
        push()
    return Tokens(text, tuple(values), tuple(starts))


def quote_token(token: str) -> str:
    """Quote ``token`` so :func:`tokenize` returns exactly it (used for round-trip tests/help)."""
    if token and not any(c.isspace() or c in _QUOTE_OR_ESCAPE for c in token):
        return token
    escaped = token.replace("\\", "\\\\").replace('"', '\\"')
    return f'"{escaped}"'
