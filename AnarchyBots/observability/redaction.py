"""Log-record-level redaction built on :mod:`AnarchyBots.utils.redact`.

``utils.redact`` owns the *patterns* (bot tokens, ``Authorization`` values, JWT/LiveKit grants,
``v1=<hex>`` webhook signatures, URL credentials, ``key=value`` secrets). This module adds what only
logging needs:

* masking of **message content** and other personal text (``content``, ``text``, ``bio``, nicknames,
  …) unless the application explicitly opted in with ``LoggingConfig.log_content = True``;
* walking arbitrary structured fields (nested mappings / sequences) with both rules applied;
* redacting a whole :class:`logging.LogRecord` - ``msg``, ``args``, ``exc_info`` / ``exc_text``,
  ``stack_info`` and ``extra=`` attributes - so secrets cannot leak through an exception traceback
  or a ``%s`` argument.

Nothing here keeps state; every function is pure apart from :func:`redact_log_record`, which mutates
the record it is given (the normal contract of a :class:`logging.Filter`).
"""

from __future__ import annotations

import logging
from collections.abc import Callable, Iterable, Mapping, Sized
from typing import Any, Final, Protocol, cast, runtime_checkable

from AnarchyBots.utils.redact import REDACTED, SENSITIVE_KEYS, redact_text

__all__ = [
    "CONTENT_KEY_NAMES",
    "CONTENT_KEY_SUFFIXES",
    "MAX_CONTENT_PREVIEW",
    "STANDARD_RECORD_ATTRS",
    "RedactableMessage",
    "is_content_key",
    "is_sensitive_key",
    "mask_content",
    "redact_exception_text",
    "redact_log_record",
    "redact_value",
]

_MAX_DEPTH: Final = 24
_MASK_PREFIX: Final = "<content redacted"
MAX_CONTENT_PREVIEW: Final = 200
"""Maximum characters of message content logged when content logging is enabled."""

CONTENT_KEY_NAMES: Final[frozenset[str]] = frozenset(
    {
        "content",
        "text",
        "body",
        "bio",
        "caption",
        "description",
        "title",
        "message",
        "reply",
        "nickname",
        "embed",
        "prompt",
        "args",
    }
)
"""Normalised key names (lower case, ``-``/``_``/``:`` removed) whose values are personal/chat
content."""

CONTENT_KEY_SUFFIXES: Final[tuple[str, ...]] = (
    "content",
    "text",
    "nickname",
    "body",
    "caption",
    "bio",
)
"""Normalised key *suffixes* that also mark a value as content (``message_content``,
``status_text``…)."""

# Standard LogRecord attributes: anything else on a record came from ``extra=``.
STANDARD_RECORD_ATTRS: Final[frozenset[str]] = frozenset(
    {*logging.LogRecord("", 0, "", 0, "", (), None).__dict__, "message", "asctime", "taskName"}
)


@runtime_checkable
class RedactableMessage(Protocol):
    """A log message object that can redact its own structured fields (see
    ``StructuredMessage``)."""

    def redacted(self, fn: Callable[[Any], Any]) -> object:
        """Return a copy whose structured fields have been passed through ``fn``."""
        ...


def _normalise(key: str) -> str:
    return key.lower().replace("-", "").replace("_", "").replace(":", "")


def is_sensitive_key(key: str) -> bool:
    """``True`` if a mapping key names a secret (token, secret, signature, authorization, grant,
    proxy…)."""
    norm = _normalise(key)
    return any(s in norm for s in SENSITIVE_KEYS)


def is_content_key(key: str) -> bool:
    """``True`` if a mapping key names chat content or personal text (masked unless
    ``log_content``)."""
    norm = _normalise(key)
    return norm in CONTENT_KEY_NAMES or norm.endswith(CONTENT_KEY_SUFFIXES)


def mask_content(
    value: object, *, log_content: bool = False, max_len: int = MAX_CONTENT_PREVIEW
) -> str:
    """Return a loggable stand-in for chat content.

    With ``log_content=False`` (the default everywhere) only the length survives: ``"<content
    redacted len=12>"``. With ``True`` the text is redacted with :func:`redact_text` and truncated
    to ``max_len`` characters.
    """
    if value is None:
        return "None"
    text = value if isinstance(value, str) else str(value)
    if text.startswith(_MASK_PREFIX) and text.endswith(">") and len(text) < 64:
        return (
            text  # already masked: masking must be idempotent (records pass through two redactors)
        )
    if not log_content:
        return f"{_MASK_PREFIX} len={len(text)}>"
    text = redact_text(text)
    if len(text) > max_len:
        return text[: max(max_len - 1, 0)] + "…"
    return text


def redact_value(
    obj: Any,
    *,
    secrets: Iterable[str | None] = (),
    log_content: bool = False,
    _depth: int = 0,
) -> Any:
    """Deep, copying redaction of structured log data.

    * mapping value under a *sensitive* key → ``"***"``;
    * mapping value under a *content* key → :func:`mask_content` (unless ``log_content``);
    * every other string → :func:`redact_text` (also removes each literal in ``secrets``);
    * ``bytes`` → ``"<N bytes>"`` (never decoded); unknown objects → redacted ``repr``.

    The input is never mutated. ``secrets`` may be a generator; it is materialised once.
    """
    secret_tuple = secrets if isinstance(secrets, tuple) else tuple(secrets)
    return _walk(obj, secret_tuple, log_content, _depth)


def _walk(obj: Any, secrets: tuple[str | None, ...], log_content: bool, depth: int) -> Any:
    if depth > _MAX_DEPTH:
        return "…"
    if obj is None or isinstance(obj, (bool, int, float)):
        return obj
    if isinstance(obj, (str, bytes, bytearray, memoryview)):
        return (
            redact_text(obj, secrets)
            if isinstance(obj, str)
            else _bytes_summary(cast("object", obj))
        )
    if isinstance(obj, Mapping):
        mapping = cast("Mapping[object, object]", obj)
        out: dict[Any, Any] = {}
        for key, val in mapping.items():
            if isinstance(key, str):
                if is_sensitive_key(key):
                    out[key] = REDACTED
                    continue
                if not log_content and is_content_key(key):
                    out[key] = _mask_any(val)
                    continue
            out[key] = _walk(val, secrets, log_content, depth + 1)
        return out
    if isinstance(obj, (list, tuple, set, frozenset)):
        items = cast("Iterable[object]", obj)
        return [_walk(v, secrets, log_content, depth + 1) for v in items]
    return redact_text(repr(obj), secrets)


def _bytes_summary(data: object) -> str:
    """``"<N bytes>"`` for a bytes-like object (never decoded)."""
    return f"<{len(cast('Sized', data))} bytes>"


def _mask_any(value: Any) -> Any:
    """Mask a content value; containers collapse to a size summary (no content survives)."""
    if value is None:
        return None
    if isinstance(value, (bytes, bytearray, memoryview)):
        return _bytes_summary(cast("object", value))
    if isinstance(value, (Mapping, list, tuple, set, frozenset)):
        return f"<content redacted items={len(cast('Sized', value))}>"
    return mask_content(value, log_content=False)


class _RedactedObject:
    """Stand-in for a ``%``-format argument: ``str()``/``repr()`` are redacted, nothing else
    survives."""

    __slots__ = ("_repr", "_str")

    def __init__(self, obj: object, secrets: tuple[str | None, ...]) -> None:
        try:
            text = str(obj)
        except Exception:
            text = f"<unprintable {type(obj).__name__}>"
        try:
            rep = repr(obj)
        except Exception:
            rep = f"<unprintable {type(obj).__name__}>"
        self._str = redact_text(text, secrets)
        self._repr = redact_text(rep, secrets)

    def __str__(self) -> str:
        return self._str

    def __repr__(self) -> str:
        return self._repr


def _redact_arg(arg: Any, secrets: tuple[str | None, ...], log_content: bool) -> Any:
    if arg is None or isinstance(arg, (bool, int, float)):
        return arg
    if isinstance(arg, str):
        return redact_text(arg, secrets)
    if isinstance(arg, (Mapping, list, tuple, set, frozenset)):
        return _walk(arg, secrets, log_content, 0)
    return _RedactedObject(arg, secrets)


def _redact_named_args(
    args: Mapping[str, Any], secrets: tuple[str | None, ...], log_content: bool
) -> dict[str, Any]:
    """Redact the mapping form of ``LogRecord.args`` (``%(name)s``): the *names* matter too.

    ``logger.info("%(content)s", {"content": text})`` must not leak ``text`` just because it arrived as a
    named format argument, so sensitive and content keys are treated like structured-field keys.
    """
    out: dict[str, Any] = {}
    for key, val in args.items():
        if is_sensitive_key(key):
            out[key] = REDACTED
        elif not log_content and is_content_key(key):
            out[key] = _mask_any(val)
        else:
            out[key] = _redact_arg(val, secrets, log_content)
    return out


def redact_exception_text(
    exc_info: tuple[Any, Any, Any] | None, secrets: Iterable[str | None] = ()
) -> str | None:
    """Format an ``exc_info`` triple like :mod:`logging` would and redact the result."""
    if not exc_info or exc_info[0] is None:
        return None
    text = logging.Formatter().formatException(exc_info)
    return redact_text(text, tuple(secrets))


def redact_log_record(
    record: logging.LogRecord,
    *,
    secrets: Iterable[str | None] = (),
    log_content: bool = False,
) -> logging.LogRecord:
    """Redact ``record`` **in place** and return it.

    Covered: ``msg`` (plain strings and :class:`RedactableMessage` objects), ``args`` (tuple or the
        single-mapping form), ``exc_info`` (the traceback is rendered, redacted and cached in
        ``exc_text`` so every formatter prints the clean version), ``stack_info`` and every
        ``extra=`` attribute.
    """
    secret_tuple = secrets if isinstance(secrets, tuple) else tuple(secrets)

    msg = record.msg
    args = record.args
    if args:
        # The template must not be redacted on its own: a secret-shaped pattern can swallow a ``%s``
        # placeholder and break formatting. Redact the arguments, format, then redact the final
        # text.
        if isinstance(args, tuple):
            record.args = tuple(_redact_arg(a, secret_tuple, log_content) for a in args)
        else:  # the single-mapping form: ``logger.info("%(a)s", {"a": 1})``
            record.args = _redact_named_args(args, secret_tuple, log_content)
        try:
            formatted = record.getMessage()
        except Exception:
            formatted = str(msg)
        record.msg = redact_text(formatted, secret_tuple)
        record.args = ()
    elif isinstance(msg, str):
        record.msg = redact_text(msg, secret_tuple)
    elif isinstance(msg, RedactableMessage):
        record.msg = msg.redacted(lambda fields: _walk(fields, secret_tuple, log_content, 0))
    elif msg is not None:
        record.msg = _RedactedObject(msg, secret_tuple)

    if record.exc_info:
        record.exc_text = redact_exception_text(record.exc_info, secret_tuple)
    elif record.exc_text:
        record.exc_text = redact_text(record.exc_text, secret_tuple)
    if record.stack_info:
        record.stack_info = redact_text(record.stack_info, secret_tuple)

    for key in tuple(record.__dict__):
        if key in STANDARD_RECORD_ATTRS:
            continue
        record.__dict__[key] = _walk({key: record.__dict__[key]}, secret_tuple, log_content, 0)[key]
    return record
