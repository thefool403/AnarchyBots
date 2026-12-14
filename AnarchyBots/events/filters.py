"""Composable event filters.

A :class:`Filter` is a pure, synchronous predicate over an :class:`~AnarchyBots.events.types.Event`.
Filters combine with ``&`` (and), ``|`` (or) and ``~`` (not)::

    f = by_type("message") & by_command("play", "skip") & ~by_thread("48213")

Filters never raise on events of an unexpected shape: an event that lacks what a filter needs
simply does not match (so a filter can be used on any event type). A predicate that *raises* is
treated as "no match" by the dispatcher and reported through its error hooks.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from AnarchyBots.events.types import (
    Event,
    InteractionEvent,
    MessageEvent,
    MessageLikeEvent,
)

if TYPE_CHECKING:
    from collections.abc import Callable

__all__ = [
    "Filter",
    "always",
    "by_button",
    "by_command",
    "by_thread",
    "by_trigger",
    "by_type",
    "by_user",
    "never",
    "predicate",
    "staff_only",
]


class Filter:
    """A named predicate over events, composable with ``&``, ``|`` and ``~``."""

    __slots__ = ("_fn", "_name")

    def __init__(self, fn: Callable[[Event], bool], name: str = "filter") -> None:
        self._fn = fn
        self._name = name

    @property
    def name(self) -> str:
        """Human-readable description (used in logs and error reports)."""
        return self._name

    def __call__(self, event: Event) -> bool:
        return bool(self._fn(event))

    def __and__(self, other: Filter) -> Filter:
        if not isinstance(other, Filter):  # pyright: ignore[reportUnnecessaryIsInstance]
            return NotImplemented
        left, right = self, other
        return Filter(lambda e: left(e) and right(e), f"({left.name} & {right.name})")

    def __or__(self, other: Filter) -> Filter:
        if not isinstance(other, Filter):  # pyright: ignore[reportUnnecessaryIsInstance]
            return NotImplemented
        left, right = self, other
        return Filter(lambda e: left(e) or right(e), f"({left.name} | {right.name})")

    def __invert__(self) -> Filter:
        inner = self
        return Filter(lambda e: not inner(e), f"~{inner.name}")

    def __repr__(self) -> str:
        return f"Filter({self._name})"


def predicate(fn: Callable[[Event], bool], name: str | None = None) -> Filter:
    """Wrap any ``Event -> bool`` callable as a :class:`Filter`."""
    return Filter(fn, name or str(getattr(fn, "__name__", "predicate")))


def always() -> Filter:
    """Matches every event."""
    return Filter(lambda _e: True, "always")


def never() -> Filter:
    """Matches no event."""
    return Filter(lambda _e: False, "never")


def by_type(*types: str) -> Filter:
    """Match events whose ``type`` is one of ``types`` (a malformed known event never matches)."""
    wanted = frozenset(types)
    return Filter(
        lambda e: e.type in wanted and not getattr(e, "malformed", False),
        f"type in {sorted(wanted)}",
    )


def by_thread(*thread_ids: str | int) -> Filter:
    """Match events of the given chats (ids are compared as strings)."""
    wanted = frozenset(str(t) for t in thread_ids)
    return Filter(lambda e: e.thread_id in wanted, f"thread in {sorted(wanted)}")


def by_command(*names: str, case_sensitive: bool = False, include_edited: bool = False) -> Filter:
    """Match ``message`` events whose parsed command is one of ``names``.

    ``message.edited`` events are excluded unless ``include_edited=True`` so an edited command
    does not run twice.
    """
    wanted = frozenset(names if case_sensitive else (n.lower() for n in names))

    def _match(event: Event) -> bool:
        if isinstance(event, MessageEvent) or (
            include_edited and isinstance(event, MessageLikeEvent)
        ):
            command = event.command
            if command is None:
                return False
            return (command.name if case_sensitive else command.name.lower()) in wanted
        return False

    return Filter(_match, f"command in {sorted(wanted)}")


def by_trigger(*triggers: str | None) -> Filter:
    """Match message events by ``trigger`` (``"command"``, ``"mention"``, ``"reply"``, ``None``)."""
    wanted = frozenset(triggers)
    return Filter(
        lambda e: isinstance(e, MessageLikeEvent) and e.trigger in wanted,
        f"trigger in {sorted(map(str, wanted))}",
    )


def by_button(*button_ids: str) -> Filter:
    """Match ``interaction`` events of the given button ids."""
    wanted = frozenset(button_ids)
    return Filter(
        lambda e: isinstance(e, InteractionEvent) and e.button_id in wanted,
        f"button in {sorted(wanted)}",
    )


def by_user(*uids: str) -> Filter:
    """Match events whose acting user (author, button presser, room user) is one of ``uids``."""
    wanted = frozenset(uids)

    def _match(event: Event) -> bool:
        if isinstance(event, MessageLikeEvent):
            return event.message.author.uid in wanted
        user = getattr(event, "user", None)
        return getattr(user, "uid", None) in wanted

    return Filter(_match, f"user in {sorted(wanted)}")


def staff_only() -> Filter:
    """Match only events that *prove* a staff role (Agent/leader/curator). Fails closed.

    Button interactions never match: they carry no role. See :attr:`Event.is_staff`.
    """
    return Filter(lambda e: e.is_staff, "staff_only")
