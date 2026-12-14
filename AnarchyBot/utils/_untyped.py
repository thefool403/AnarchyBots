"""Type-checker escape hatch for *runtime* validation of annotated parameters.

Public functions are annotated (``value: str``) but must still reject anything a caller passes at
runtime. Static checkers narrow a variable on assignment, so ``raw: object = value`` followed by
``isinstance(raw, str)`` is reported as "always true". Routing the value through :func:`opaque`
keeps the declared type ``object`` and keeps the defensive check honest.
"""

from __future__ import annotations

__all__ = ["opaque"]


def opaque(value: object) -> object:
    """Return ``value`` unchanged, typed as plain ``object``."""
    return value
