"""Lazy import of optional dependencies with an actionable error."""

from __future__ import annotations

import importlib
from typing import TYPE_CHECKING

from AnarchyBot.exceptions import MissingDependencyError

if TYPE_CHECKING:
    from types import ModuleType

__all__ = ["require"]


def require(module: str, *, extra: str, package: str | None = None) -> ModuleType:
    """Import ``module`` or raise :class:`MissingDependencyError` naming the extra to install.

    Args:
        module: dotted module name to import (``"redis.asyncio"``).
        extra: name of the ``anarchy-bot-sdk`` extra that provides it (``"redis"``).
        package: PyPI distribution name when it differs from the module (``"Pillow"`` for ``PIL``).
    """
    try:
        return importlib.import_module(module)
    except ImportError as exc:
        raise MissingDependencyError(
            extra=extra, package=package or module.split(".", maxsplit=1)[0]
        ) from exc
