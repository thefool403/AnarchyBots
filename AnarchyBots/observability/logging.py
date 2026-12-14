"""Structured logging on top of the standard library - never configures global logging.

What this module provides:

* :func:`get_logger` - a logger under the ``AnarchyBots.*`` hierarchy (a ``NullHandler`` is attached
  to the root ``AnarchyBots`` logger, the standard library-author convention, so importing the SDK
  never prints "No handlers could be found" and never touches the root logger);
* :func:`log_kv` - ``event + key=value`` records whose message is rendered lazily (nothing is
  formatted when the level is disabled);
* :class:`InstanceLogger` - a per-client logging facade: its own level floor
  (``LoggingConfig.level``), the verified bot id attached to every record, secrets *and* chat
  content redacted **before** a record is created, ``log_content`` off by default;
* :class:`RedactingFilter` / :class:`JsonFormatter` - opt-in pieces an application can attach to its
  own handlers (the SDK itself never attaches them);
* :func:`configure_library_logging` - an explicit, opt-in convenience for scripts and the CLI.

Levels: the effective rule for an :class:`InstanceLogger` is ``record_level >= instance.level``
    **and** ``stdlib_logger.isEnabledFor(record_level)``. The stdlib logger always has the last
    word, so an application that silences ``AnarchyBots`` stays in control.
"""

from __future__ import annotations

import datetime as dt
import json
import logging
import math
import sys
from collections.abc import Callable, Iterable, Mapping
from typing import IO, TYPE_CHECKING, Any, Final, Protocol, cast

from AnarchyBots.observability.redaction import (
    STANDARD_RECORD_ATTRS,
    mask_content,
    redact_log_record,
    redact_value,
)
from AnarchyBots.utils.redact import redact_text

if TYPE_CHECKING:
    from AnarchyBots.config import LoggingConfig

__all__ = [
    "LOGGER_ROOT",
    "InstanceLogger",
    "JsonFormatter",
    "LoggerLike",
    "RedactingFilter",
    "StructuredMessage",
    "configure_library_logging",
    "ensure_null_handler",
    "get_logger",
    "log_kv",
    "logger_from_config",
    "parse_level",
]

LOGGER_ROOT: Final = "AnarchyBots"
_MAX_FIELD_CHARS: Final = 300
_MANAGED_ATTR: Final = "_anarchy_bot_managed_handler"


def _merge_secrets(existing: tuple[str, ...], secrets: Iterable[object]) -> tuple[str, ...]:
    """Add literal secrets (strings or ``SecretToken``-like objects with ``reveal()``) to ``existing``.

    Values shorter than four characters are ignored (they would mangle ordinary text).
    """
    found = list(existing)
    for secret in secrets:
        reveal = getattr(secret, "reveal", None)
        value = reveal() if callable(reveal) else secret
        if isinstance(value, str) and len(value) >= 4 and value not in found:
            found.append(value)
    return tuple(found)


class LoggerLike(Protocol):
    """Anything :func:`log_kv` can write to: ``logging.Logger``, ``LoggerAdapter`` or
    :class:`InstanceLogger`."""

    def isEnabledFor(self, level: int) -> bool: ...  # noqa: N802 - stdlib spelling

    # Only what ``log_kv`` passes. A ``**kwargs: Any`` here would demand that the logger accept *any*
    # keyword, which ``logging.Logger.log`` (explicit keyword-only ``exc_info``/``stacklevel``/``extra``)
    # does not - so stdlib loggers would not type-check as ``LoggerLike``.
    def log(self, level: int, msg: object, *args: object, stacklevel: int = 1) -> None: ...


# ---------------------------------------------------------------------------------------------
# levels
def parse_level(level: int | str) -> int:
    """Convert ``"DEBUG"``/``"warning"``/``30`` to a numeric level.

    Raises ``ValueError`` for an unknown name and ``TypeError`` for a ``bool``.
    """
    if isinstance(level, bool):
        raise TypeError("log level must be an int or a level name, not a bool")
    if isinstance(level, int):
        return level
    mapping = logging.getLevelNamesMapping()
    try:
        return mapping[level.strip().upper()]
    except KeyError:
        raise ValueError(f"unknown log level: {level!r}") from None


# ---------------------------------------------------------------------------------------- the
# message
def _render_value(value: object) -> str:
    if isinstance(value, str):
        text = value
        simple = text and not any(c.isspace() or c in "\"'=" for c in text)
        if len(text) > _MAX_FIELD_CHARS:
            text = text[: _MAX_FIELD_CHARS - 1] + "…"
        return text if simple else repr(text)
    if isinstance(value, float):
        return f"{value:.6g}"
    if value is None or isinstance(value, (bool, int)):
        return str(value)
    try:
        text = str(value)
    except Exception:
        text = f"<unprintable {type(value).__name__}>"
    if len(text) > _MAX_FIELD_CHARS:
        text = text[: _MAX_FIELD_CHARS - 1] + "…"
    return text


class StructuredMessage:
    """A log message made of an ``event`` name and ``fields``; rendered lazily as ``event k=v
    k2=v2``.

    The object is stored as ``record.msg`` so handlers that understand it (:class:`JsonFormatter`)
    get the structured data, while plain formatters just see the rendered string. It implements the
    :class:`~AnarchyBots.observability.redaction.RedactableMessage` protocol.
    """

    __slots__ = ("event", "fields")

    def __init__(self, event: str, fields: Mapping[str, Any]) -> None:
        self.event = event
        self.fields = fields

    def redacted(self, fn: Callable[[Any], Any]) -> StructuredMessage:
        """Return a copy whose ``fields`` went through ``fn`` (and whose event name is redacted)."""
        return StructuredMessage(redact_text(self.event), fn(dict(self.fields)))

    def __str__(self) -> str:
        if not self.fields:
            return self.event
        body = " ".join(f"{k}={_render_value(v)}" for k, v in self.fields.items())
        return f"{self.event} {body}"

    def __repr__(self) -> str:
        return f"StructuredMessage({self.event!r}, {len(self.fields)} field(s))"


# ----------------------------------------------------------------------------------------- loggers
def ensure_null_handler(logger: logging.Logger) -> None:
    """Attach a ``NullHandler`` once (idempotent). Library convention; never touches levels or the
    root logger."""
    if not any(isinstance(h, logging.NullHandler) for h in logger.handlers):
        logger.addHandler(logging.NullHandler())


def get_logger(area: str | None = None) -> logging.Logger:
    """Return ``AnarchyBots`` or ``AnarchyBots.<area>`` (``area`` may already start with
    ``AnarchyBots.``)."""
    root = logging.getLogger(LOGGER_ROOT)
    ensure_null_handler(root)
    if not area:
        return root
    if area == LOGGER_ROOT or area.startswith(LOGGER_ROOT + "."):
        return logging.getLogger(area)
    return logging.getLogger(f"{LOGGER_ROOT}.{area.strip('.')}")


def log_kv(logger: LoggerLike | InstanceLogger, level: int, event: str, /, **fields: Any) -> None:
    """Emit ``event`` with structured ``fields``; a no-op (no formatting, no allocation of the
    message) when disabled.

    Works with ``logging.Logger``, ``logging.LoggerAdapter`` and :class:`InstanceLogger`. Redaction
    is the responsibility of the logger/handler (:class:`InstanceLogger` redacts by itself; for
    plain loggers attach a :class:`RedactingFilter`).
    """
    if not logger.isEnabledFor(level):
        return
    if isinstance(logger, InstanceLogger):
        logger.emit(level, event, fields, stacklevel=3)
        return
    logger.log(level, StructuredMessage(event, fields), stacklevel=2)


class InstanceLogger:
    """A per-client logging facade (no shared mutable state, safe to create per bot).

    Args:
        logger: The stdlib logger to write to (default: ``AnarchyBots``).
        level: Level floor for *this instance* (``LoggingConfig.level``), default ``WARNING``.
        bot_id: Verified bot id added to every record (a UUID, not a secret). May be set later.
        log_content: Allow chat content in records. **Off by default**; content-like field values
            (``content``, ``text``, ``bio``, nicknames, …) are replaced by ``<content redacted
            len=N>``.
        secrets: Literal secrets (bot token, webhook secret…) scrubbed from every field in addition
            to the pattern-based redaction. ``SecretToken``-like objects (with ``reveal()``) are
            accepted.
    """

    __slots__ = ("_bot_id", "_level", "_log_content", "_logger", "_secrets")

    def __init__(
        self,
        logger: logging.Logger | None = None,
        *,
        level: int | str = logging.WARNING,
        bot_id: str | None = None,
        log_content: bool = False,
        secrets: Iterable[object] = (),
    ) -> None:
        self._logger = logger if logger is not None else get_logger()
        self._level = parse_level(level)
        self._bot_id = bot_id
        self._log_content = log_content
        self._secrets: tuple[str, ...] = ()
        self.add_secrets(secrets)

    # -- configuration ----------------------------------------------------------------------------
    @property
    def logger(self) -> logging.Logger:
        """The underlying stdlib logger."""
        return self._logger

    @property
    def level(self) -> int:
        """This instance's level floor."""
        return self._level

    @property
    def bot_id(self) -> str | None:
        return self._bot_id

    @property
    def log_content(self) -> bool:
        return self._log_content

    def set_bot_id(self, bot_id: str | None) -> None:
        """Attach the verified bot id (known after the first successful ``GET /me``)."""
        self._bot_id = bot_id

    def add_secrets(self, secrets: Iterable[object]) -> None:
        """Register more literal secrets to scrub (e.g. after a token replacement)."""
        self._secrets = _merge_secrets(self._secrets, secrets)

    def child(self, area: str) -> InstanceLogger:
        """A logger for a sub-area (``AnarchyBots.<area>``) sharing level, bot id, content policy
        and secrets."""
        return InstanceLogger(
            get_logger(area),
            level=self._level,
            bot_id=self._bot_id,
            log_content=self._log_content,
            secrets=self._secrets,
        )

    # -- emitting ---------------------------------------------------------------------------------
    def enabled(self, level: int) -> bool:
        """``True`` if a record at ``level`` would be emitted (check this before building expensive
        fields)."""
        return level >= self._level and self._logger.isEnabledFor(level)

    # stdlib-compatible spelling (InstanceLogger is *not* a LoggerLike: its log() takes fields)
    def isEnabledFor(self, level: int) -> bool:  # noqa: N802
        return self.enabled(level)

    def content(self, text: object) -> str:
        """Loggable form of chat content: length only unless ``log_content`` is enabled."""
        return mask_content(text, log_content=self._log_content)

    def log(self, level: int, event: str, /, **fields: Any) -> None:
        """Emit one structured record (redacted *before* it is created)."""
        self.emit(level, event, fields, stacklevel=3)

    def debug(self, event: str, /, **fields: Any) -> None:
        self.emit(logging.DEBUG, event, fields, stacklevel=3)

    def info(self, event: str, /, **fields: Any) -> None:
        self.emit(logging.INFO, event, fields, stacklevel=3)

    def warning(self, event: str, /, **fields: Any) -> None:
        self.emit(logging.WARNING, event, fields, stacklevel=3)

    def error(self, event: str, /, **fields: Any) -> None:
        self.emit(logging.ERROR, event, fields, stacklevel=3)

    def exception(self, event: str, /, **fields: Any) -> None:
        """Log at ERROR with the current exception's traceback (redacted)."""
        self.emit(logging.ERROR, event, fields, stacklevel=3, exc_info=True)

    def emit(
        self,
        level: int,
        event: str,
        fields: Mapping[str, Any],
        *,
        stacklevel: int = 2,
        exc_info: bool = False,
    ) -> None:
        """Emit ``event`` with a ``fields`` mapping (checks the level, redacts, then logs).

        ``stacklevel`` counts frames above this method (``2`` = the caller of ``emit``), so the log
        record points at the caller's file and line.
        """
        if level < self._level or not self._logger.isEnabledFor(level):
            return
        if self._bot_id is not None and "bot_id" not in fields:
            fields = {"bot_id": self._bot_id, **fields}
        clean = redact_value(dict(fields), secrets=self._secrets, log_content=self._log_content)
        message = StructuredMessage(redact_text(event, self._secrets), clean)
        if exc_info:
            self._logger.log(level, message, exc_info=True, stacklevel=stacklevel)
            return
        self._logger.log(level, message, stacklevel=stacklevel)

    def __repr__(self) -> str:
        return (
            f"InstanceLogger(logger={self._logger.name!r}, "
            f"level={logging.getLevelName(self._level)}, "
            f"bot_id={self._bot_id!r}, log_content={self._log_content})"
        )


def logger_from_config(
    config: LoggingConfig,
    *,
    bot_id: str | None = None,
    area: str | None = None,
    secrets: Iterable[object] = (),
) -> InstanceLogger:
    """Build an :class:`InstanceLogger` from a ``LoggingConfig`` (``level``, ``logger_name``,
    ``log_content``).

    The stdlib logger's own level and handlers are **not** modified.
    """
    name = config.logger_name if not area else f"{config.logger_name}.{area.strip('.')}"
    stdlib = logging.getLogger(name)
    ensure_null_handler(logging.getLogger(config.logger_name))
    return InstanceLogger(
        stdlib,
        level=config.level,
        bot_id=bot_id,
        log_content=config.log_content,
        secrets=secrets,
    )


# --------------------------------------------------------------------------------- filter +
# formatter
class RedactingFilter(logging.Filter):
    """Opt-in :class:`logging.Filter` that scrubs secrets and (by default) chat content from *any*
    record.

    Attach it to a handler (preferred - covers every logger feeding that handler) or a logger::

        handler.addFilter(RedactingFilter(secrets=[token]))

    It redacts ``msg``, ``args``, tracebacks (``exc_info`` → cached redacted ``exc_text``),
    ``stack_info`` and ``extra=`` attributes. It never drops records.
    """

    def __init__(
        self, secrets: Iterable[object] = (), *, log_content: bool = False, name: str = ""
    ) -> None:
        super().__init__(name)
        self._secrets: tuple[str, ...] = ()
        self._log_content = log_content
        self.add_secrets(secrets)

    def add_secrets(self, secrets: Iterable[object]) -> None:
        """Register more literal secrets to scrub."""
        self._secrets = _merge_secrets(self._secrets, secrets)

    def filter(self, record: logging.LogRecord) -> bool:
        redact_log_record(record, secrets=self._secrets, log_content=self._log_content)
        return True

    def __repr__(self) -> str:
        return f"RedactingFilter(secrets={len(self._secrets)}, log_content={self._log_content})"


def _json_safe(obj: Any, depth: int = 0) -> Any:
    """Make already-redacted data strictly JSON serialisable (NaN/inf → strings, unknown → repr)."""
    if depth > 24:
        return "…"
    if obj is None or isinstance(obj, (bool, int, str)):
        return obj
    if isinstance(obj, float):
        return obj if math.isfinite(obj) else str(obj)
    if isinstance(obj, Mapping):
        mapping = cast("Mapping[object, object]", obj)
        return {str(k): _json_safe(v, depth + 1) for k, v in mapping.items()}
    if isinstance(obj, (list, tuple, set, frozenset)):
        items = cast("Iterable[object]", obj)
        return [_json_safe(v, depth + 1) for v in items]
    return redact_text(repr(obj))


class JsonFormatter(logging.Formatter):
    """Opt-in one-JSON-object-per-line formatter (``ts``, ``level``, ``logger``,
    ``event``/``message``, ``fields``).

    As defence in depth the formatter redacts every part of the object itself (message text,
    structured fields, ``extra``, tracebacks), so it is safe even on handlers without a
    :class:`RedactingFilter`.
    """

    def __init__(
        self,
        *,
        secrets: Iterable[object] = (),
        log_content: bool = False,
        include_extra: bool = True,
        static_fields: Mapping[str, Any] | None = None,
        ensure_ascii: bool = False,
    ) -> None:
        super().__init__()
        self._secrets = _merge_secrets((), secrets)
        self._log_content = log_content
        self._include_extra = include_extra
        self._static = dict(static_fields or {})
        self._ensure_ascii = ensure_ascii

    def format(self, record: logging.LogRecord) -> str:
        secrets = self._secrets
        ts = dt.datetime.fromtimestamp(record.created, tz=dt.UTC).isoformat(timespec="milliseconds")
        data: dict[str, Any] = {
            "ts": ts.replace("+00:00", "Z"),
            "level": record.levelname,
            "logger": record.name,
        }
        msg = record.msg
        if isinstance(msg, StructuredMessage):
            data["event"] = redact_text(msg.event, secrets)
            if msg.fields:
                data["fields"] = redact_value(
                    dict(msg.fields), secrets=secrets, log_content=self._log_content
                )
        else:
            data["message"] = redact_text(record.getMessage(), secrets)
        if self._include_extra:
            extra = {k: v for k, v in record.__dict__.items() if k not in STANDARD_RECORD_ATTRS}
            if extra:
                data["extra"] = redact_value(extra, secrets=secrets, log_content=self._log_content)
        if self._static:
            data["static"] = redact_value(
                self._static, secrets=secrets, log_content=self._log_content
            )
        if record.exc_info:
            data["exc"] = redact_text(self.formatException(record.exc_info), secrets)
        elif record.exc_text:
            data["exc"] = redact_text(record.exc_text, secrets)
        if record.stack_info:
            data["stack"] = redact_text(self.formatStack(record.stack_info), secrets)
        # Every part above was redacted individually: the envelope keys ("message", "event", ...)
        # are the
        # formatter's own and must not be mistaken for chat content by the key-aware walker.
        clean = data
        return json.dumps(_json_safe(clean), ensure_ascii=self._ensure_ascii, separators=(",", ":"))


# --------------------------------------------------------------------------------- opt-in
# convenience
def configure_library_logging(
    level: int | str = logging.INFO,
    *,
    json_format: bool = False,
    stream: IO[str] | None = None,
    secrets: Iterable[object] = (),
    log_content: bool = False,
) -> logging.Handler:
    """Attach one redacting stream handler to the ``AnarchyBots`` logger and set its level.

    **Opt-in; the SDK never calls this.** It is meant for scripts, the CLI and quick debugging.
    Calling it again replaces the handler it installed earlier (handlers added by the application
    are untouched). The root logger and the application's other loggers are never modified.

    Returns the installed handler so the caller can remove it again.
    """
    logger = get_logger()
    for old in [h for h in logger.handlers if getattr(h, _MANAGED_ATTR, False)]:
        logger.removeHandler(old)
    handler = logging.StreamHandler(stream if stream is not None else sys.stderr)
    handler.addFilter(RedactingFilter(secrets, log_content=log_content))
    if json_format:
        handler.setFormatter(JsonFormatter(secrets=secrets, log_content=log_content))
    else:
        handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s %(message)s"))
    setattr(handler, _MANAGED_ATTR, True)
    logger.addHandler(handler)
    logger.setLevel(parse_level(level))
    return handler
