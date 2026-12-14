"""Sans-IO "flows": REST business logic that exists exactly once for both clients.

A *flow* is a generator that yields **steps** and receives their results:

* :class:`Operation` - one HTTP call: a :class:`~AnarchyBots.transport.RequestSpec` plus a pure ``parse``
  callable that turns the :class:`~AnarchyBots.transport.ApiResponse` into a typed result.
* :class:`ReadMedia` - read and validate an image source (blocking I/O; the async driver runs it in a
  worker thread).

``drive_sync`` / ``drive_async`` are the only code that differs between :class:`~AnarchyBots.AnarchyClient`
and :class:`~AnarchyBots.AsyncAnarchyClient`. An exception raised by a step is *thrown into* the flow, so
a flow can handle an API error (``try: yield op except EditWindowClosedError: ...``) with the same logic
for both clients. Cancellation (``BaseException``) is never thrown into a flow: the flow is closed.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Generic, TypeAlias, TypeVar

from AnarchyBots.constants import Limits

if TYPE_CHECKING:
    import os
    from collections.abc import Awaitable, Callable, Generator

    from AnarchyBots.media import MediaSource
    from AnarchyBots.transport import ApiResponse, RequestSpec

__all__ = ["Flow", "Operation", "ReadMedia", "Step", "drive_async", "drive_sync"]

T = TypeVar("T")


@dataclass(frozen=True, slots=True)
class Operation(Generic[T]):
    """One HTTP call and how to read its answer (pure data: nothing here performs I/O).

    Attributes:
        name: Stable operation id (``"messages.send"``) used in logs and tests.
        spec: The request to execute.
        parse: Converts the successful :class:`~AnarchyBots.transport.ApiResponse` into the result. It must
            raise :class:`~AnarchyBots.exceptions.ProtocolError` (never a bare pydantic error) when the answer
            does not have the documented shape.
    """

    name: str
    spec: RequestSpec
    parse: Callable[[ApiResponse], T]


@dataclass(frozen=True, slots=True)
class ReadMedia:
    """Read, bound and validate an image ``source`` (bytes / path / binary stream)."""

    source: MediaSource
    max_bytes: int = Limits.IMAGE_MAX_BYTES
    base_dir: str | os.PathLike[str] | None = None


Step: TypeAlias = "Operation[Any] | ReadMedia"
Flow: TypeAlias = "Generator[Step, Any, T]"


def drive_sync(flow: Flow[T], execute: Callable[[Step], Any]) -> T:
    """Run ``flow`` to completion, executing each step with ``execute`` (blocking)."""
    try:
        step = next(flow)
        while True:
            try:
                result = execute(step)
            except Exception as exc:
                step = flow.throw(exc)
            else:
                step = flow.send(result)
    except StopIteration as stop:
        return stop.value  # type: ignore[no-any-return]
    finally:
        flow.close()


async def drive_async(flow: Flow[T], execute: Callable[[Step], Awaitable[Any]]) -> T:
    """Run ``flow`` to completion, awaiting ``execute`` for each step."""
    try:
        step = next(flow)
        while True:
            try:
                result = await execute(step)
            except Exception as exc:
                step = flow.throw(exc)
            else:
                step = flow.send(result)
    except StopIteration as stop:
        return stop.value  # type: ignore[no-any-return]
    finally:
        flow.close()
