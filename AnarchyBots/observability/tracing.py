"""Tracing protocols (spans) - disabled by default.

The SDK creates one span per HTTP *attempt*. Span names and attributes use the same bounded
vocabulary as metric labels: route **templates**, never user, message or thread ids and never URLs,
headers or bodies. :class:`NullTracer` is the default; :class:`RecordingTracer` is for tests; the
OpenTelemetry adapter lives in :mod:`AnarchyBots.observability.otel`.
"""

from __future__ import annotations

import threading
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Final, Protocol, TypeAlias, runtime_checkable

if TYPE_CHECKING:
    from collections.abc import Mapping

__all__ = [
    "NULL_SPAN",
    "AttributeValue",
    "NullSpan",
    "NullTracer",
    "RecordedSpan",
    "RecordingTracer",
    "Span",
    "Tracer",
]

AttributeValue: TypeAlias = str | int | float | bool


@runtime_checkable
class Span(Protocol):
    """One unit of traced work. ``end`` must be called exactly once."""

    def set_attribute(self, key: str, value: AttributeValue) -> None: ...

    def record_error(self, error_type: str) -> None:
        """Mark the span failed; ``error_type`` is a bounded class/cause name, never a message."""
        ...

    def end(self) -> None: ...


@runtime_checkable
class Tracer(Protocol):
    """Factory of spans."""

    @property
    def enabled(self) -> bool:
        """``False`` for the null tracer: callers skip building names/attributes."""
        ...

    def start_span(
        self, name: str, attributes: Mapping[str, AttributeValue] | None = None
    ) -> Span: ...


class NullSpan:
    """Span that does nothing."""

    __slots__ = ()

    def set_attribute(self, key: str, value: AttributeValue) -> None:
        return None

    def record_error(self, error_type: str) -> None:
        return None

    def end(self) -> None:
        return None


NULL_SPAN: Final = NullSpan()
"""Shared stateless no-op span (immutable, safe to share between bots)."""


class NullTracer:
    """Tracer that records nothing (the default)."""

    __slots__ = ()

    @property
    def enabled(self) -> bool:
        return False

    def start_span(
        self, name: str, attributes: Mapping[str, AttributeValue] | None = None
    ) -> NullSpan:
        return NULL_SPAN

    def __repr__(self) -> str:
        return "NullTracer()"


@dataclass(slots=True)
class RecordedSpan:
    """A span captured by :class:`RecordingTracer`."""

    name: str
    attributes: dict[str, AttributeValue] = field(default_factory=dict[str, AttributeValue])
    error_type: str | None = None
    ended: bool = False
    end_count: int = 0

    def set_attribute(self, key: str, value: AttributeValue) -> None:
        self.attributes[key] = value

    def record_error(self, error_type: str) -> None:
        self.error_type = error_type

    def end(self) -> None:
        self.ended = True
        self.end_count += 1


class RecordingTracer:
    """In-memory tracer for tests and benchmarks; keeps at most ``max_spans`` spans (oldest
    dropped)."""

    def __init__(self, *, max_spans: int = 10_000) -> None:
        if max_spans < 1:
            raise ValueError("max_spans must be >= 1")
        self._max = max_spans
        self._lock = threading.Lock()
        self.spans: list[RecordedSpan] = []

    @property
    def enabled(self) -> bool:
        return True

    def start_span(
        self, name: str, attributes: Mapping[str, AttributeValue] | None = None
    ) -> RecordedSpan:
        span = RecordedSpan(name, dict(attributes or {}))
        with self._lock:
            self.spans.append(span)
            if len(self.spans) > self._max:
                del self.spans[0]
        return span

    def __repr__(self) -> str:
        return f"RecordingTracer(spans={len(self.spans)})"
