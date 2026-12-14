"""The ``UNSET`` sentinel: distinguishes *omitted* from an explicit ``None`` (JSON ``null``).

Upstream semantics hinge on this difference: for ``PATCH /me`` "what you do not send does not
change; null clears a color or the animation". ``UNSET`` means *omit the key*, ``None`` means *send
null*."""

from __future__ import annotations

from typing import Any, Final, TypeAlias, TypeGuard, TypeVar

__all__ = ["UNSET", "Omittable", "is_set"]

T = TypeVar("T")


class _Unset:
    """Type of :data:`UNSET`. A falsy, copy/pickle-stable singleton."""

    __slots__ = ()
    _instance: _Unset | None = None

    def __new__(cls) -> _Unset:
        if cls._instance is None:
            cls._instance = super().__new__(cls)
        return cls._instance

    def __repr__(self) -> str:
        return "UNSET"

    def __bool__(self) -> bool:
        return False

    def __copy__(self) -> _Unset:
        return self

    def __deepcopy__(self, memo: dict[int, Any]) -> _Unset:
        return self

    def __reduce__(self) -> str:
        return "UNSET"  # pickled by global name -> unpickles to the same singleton

    @classmethod
    def __get_pydantic_core_schema__(cls, source: Any, handler: Any) -> Any:
        from pydantic_core import core_schema

        return core_schema.is_instance_schema(cls)


UNSET: Final = _Unset()
"""Marker meaning "omit this key from the request". Never serialised."""

Omittable: TypeAlias = T | _Unset
"""``Omittable[X]`` = ``X | UNSET``."""


def is_set(value: T | _Unset) -> TypeGuard[T]:
    """``True`` unless ``value`` is :data:`UNSET` (``None`` counts as *set*)."""
    return value is not UNSET
