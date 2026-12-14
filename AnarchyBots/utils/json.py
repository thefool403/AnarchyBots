"""Bounded, strict JSON helpers (stdlib ``json``; no unsafe deserialisation).

Responses and webhook bodies are untrusted: they are size-limited, depth-limited and reject ``NaN``
/ ``Infinity`` (not valid JSON, and they would poison downstream arithmetic)."""

from __future__ import annotations

import json
from collections import deque
from typing import TYPE_CHECKING, Any, NoReturn, cast

from AnarchyBots.exceptions import ProtocolError, ValidationError

if TYPE_CHECKING:
    from collections.abc import Iterable

__all__ = ["dumps_compact", "loads_limited"]


def _reject_constant(name: str) -> NoReturn:
    raise ValueError(f"non-finite JSON constant {name!r} is not allowed")


_Container = dict[str, object] | list[object]


def _depth_exceeds(root: dict[str, object] | list[object], limit: int) -> bool:
    """Iterative nesting-depth check (no recursion). ``root`` is a parsed JSON object/array."""
    stack: deque[tuple[_Container, int]] = deque([(root, 1)])
    while stack:
        node, depth = stack.pop()
        if depth > limit:
            return True
        children: Iterable[object] = node.values() if isinstance(node, dict) else node
        for child in children:
            if isinstance(child, (dict, list)):
                stack.append((cast("_Container", child), depth + 1))
    return False


def loads_limited(
    data: bytes | bytearray | memoryview | str, *, max_bytes: int, max_depth: int = 64
) -> Any:
    """Parse JSON from ``data`` enforcing ``max_bytes`` and ``max_depth``.

    Raises:
        ProtocolError: data larger than ``max_bytes``, not valid UTF-8/JSON, contains NaN/Infinity,
            or nests deeper than ``max_depth``.
    """
    size = len(data.encode("utf-8")) if isinstance(data, str) else len(data)
    if size > max_bytes:
        raise ProtocolError(f"JSON body is {size} bytes, above the {max_bytes}-byte limit")
    try:
        text = data if isinstance(data, str) else bytes(data).decode("utf-8")
        parsed = json.loads(text, parse_constant=_reject_constant)
    except UnicodeDecodeError as exc:
        raise ProtocolError("JSON body is not valid UTF-8") from exc
    except RecursionError as exc:
        raise ProtocolError("JSON body is nested too deeply") from exc
    except ValueError as exc:  # json.JSONDecodeError subclasses ValueError
        raise ProtocolError(f"JSON body is not valid: {type(exc).__name__}") from exc
    if isinstance(parsed, (dict, list)):
        openers = text.count("{") + text.count("[")
        if openers > max_depth and _depth_exceeds(cast("_Container", parsed), max_depth):
            raise ProtocolError(f"JSON body is nested deeper than {max_depth} levels")
    return cast("Any", parsed)


def dumps_compact(obj: Any) -> bytes:
    """Serialise to compact UTF-8 JSON bytes (no spaces, non-ASCII kept, ``NaN`` forbidden).

    Raises:
        ValidationError: ``obj`` is not JSON-serialisable.
    """
    try:
        return json.dumps(obj, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode(
            "utf-8"
        )
    except (TypeError, ValueError) as exc:
        raise ValidationError(f"value is not JSON-serialisable: {exc}") from exc
