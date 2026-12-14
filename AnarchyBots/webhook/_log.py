"""Tiny structured-logging shim for the webhook package.

Delegates to :func:`AnarchyBots.observability.logging.log_kv` (structured message, redaction-friendly,
free when the level is disabled). ``logging.Logger`` is accepted directly; the cast only bridges the
observability module's ``LoggerLike`` protocol, which is stricter than the stdlib signature.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, cast

from AnarchyBots.observability.logging import log_kv

if TYPE_CHECKING:
    import logging

__all__ = ["emit"]


def emit(logger: logging.Logger, level: int, event: str, **fields: Any) -> None:
    """Log ``event`` with ``fields`` unless ``level`` is disabled. Never pass secrets as fields."""
    log_kv(cast("Any", logger), level, event, **fields)
