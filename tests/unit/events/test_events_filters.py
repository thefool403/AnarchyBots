"""Composable event filters (including algebra properties)."""

# ruff: noqa: PT018

from __future__ import annotations

from typing import Any

import pytest
from hypothesis import given
from hypothesis import strategies as st

from AnarchyBots.events import (
    Filter,
    UnknownEvent,
    always,
    by_button,
    by_command,
    by_thread,
    by_trigger,
    by_type,
    by_user,
    never,
    parse_event,
    predicate,
    staff_only,
)

CMD = {"name": "Play", "args": ["x"], "text": "x"}


def test_by_type(events: Any, raw_event: Any) -> None:
    f = by_type("message", "ping")
    assert f(events.message())
    assert f(events.ping())
    assert not f(parse_event(raw_event("interaction")))


def test_by_type_never_matches_a_malformed_known_event(events: Any) -> None:
    raw = events.raw_message()
    del raw["message"]
    broken = parse_event(raw)
    assert isinstance(broken, UnknownEvent) and broken.malformed
    assert not by_type("message")(broken)


def test_by_type_matches_genuinely_unknown_types(raw_event: Any) -> None:
    assert by_type("poll.vote")(parse_event(raw_event("unknown_future_type")))


def test_by_thread_compares_as_strings(events: Any) -> None:
    f = by_thread(48213, "7")
    assert f(events.message(thread_id="48213"))
    assert f(events.message(thread_id="7"))
    assert not f(events.message(thread_id="8"))
    assert not f(events.ping())  # no thread


def test_by_command_is_case_insensitive_by_default_and_skips_edits(events: Any) -> None:
    f = by_command("play")
    assert f(events.message(command=CMD))
    assert not f(events.message())  # no command
    assert not f(events.message(command=CMD, type_="message.edited"))  # an edit must not run twice
    assert by_command("play", include_edited=True)(
        events.message(command=CMD, type_="message.edited")
    )
    assert not by_command("play", case_sensitive=True)(events.message(command=CMD))
    assert by_command("Play", case_sensitive=True)(events.message(command=CMD))
    assert not f(events.ping())


def test_by_trigger(events: Any) -> None:
    assert by_trigger("command")(events.message(trigger="command"))
    assert by_trigger(None)(events.message())
    assert not by_trigger("mention")(events.message(trigger="command"))
    assert not by_trigger("command")(events.ping())


def test_by_button(raw_event: Any, events: Any) -> None:
    pressed = parse_event(raw_event("interaction"))
    assert by_button("a")(pressed)
    assert not by_button("b")(pressed)
    assert not by_button("a")(events.message())


def test_by_user(raw_event: Any, events: Any) -> None:
    uid = "0a1b2c3d-4e5f-4a6b-8c7d-9e0f1a2b3c4d"
    assert by_user(uid)(events.message())
    assert by_user(uid)(parse_event(raw_event("interaction")))
    assert by_user(uid)(parse_event(raw_event("room.join")))
    assert not by_user("someone-else")(events.message())
    assert not by_user(uid)(events.ping())


def test_staff_only_fails_closed(events: Any, raw_event: Any) -> None:
    f = staff_only()
    assert f(events.message(role=101))
    assert not f(events.message(role=None))
    assert not f(parse_event(raw_event("interaction")))
    assert not f(events.ping())


def test_combinators_and_names(events: Any) -> None:
    msg = events.message(thread_id="1")
    f = by_type("message") & by_thread("1")
    assert f(msg)
    assert not (f & never())(msg)
    assert (~never())(msg)
    assert (by_type("ping") | by_thread("1"))(msg)
    assert "&" in f.name and "|" in (by_type("a") | by_type("b")).name and (~f).name.startswith("~")
    assert repr(f).startswith("Filter(")
    assert by_type.__name__ == "by_type"


def test_combinators_reject_non_filters() -> None:
    f = always()
    with pytest.raises(TypeError):
        _ = f & (lambda e: True)  # type: ignore[operator]
    with pytest.raises(TypeError):
        _ = f | 3  # type: ignore[operator]


def test_predicate_wraps_callables(events: Any) -> None:
    def long_text(event: Any) -> bool:
        return len(event.content) > 3

    f = predicate(long_text)
    assert f.name == "long_text"
    assert f(events.message(content="abcdef"))
    assert not f(events.message(content="a"))
    assert predicate(lambda e: True, "named").name == "named"


def test_always_and_never(events: Any) -> None:
    assert always()(events.ping()) and not never()(events.ping())


# ---------------------------------------------------------------------- algebra (hypothesis)
def _event(type_: str, thread: str, role: int | None, trigger: str | None) -> Any:
    if type_ == "ping":
        return parse_event(
            {"type": "ping", "eventId": "e", "eventTime": "2026-11-11T12:00:00Z", "botId": "b"}
        )
    raw: dict[str, Any] = {
        "type": "message",
        "threadId": thread,
        "message": {
            "messageId": "1",
            "content": "hi",
            "author": {"uid": "u", "role": role},
        },
        "eventId": "e",
        "eventTime": "2026-11-11T12:00:00Z",
        "botId": "b",
    }
    if trigger is not None:
        raw["trigger"] = trigger
    return parse_event(raw)


_filters = st.sampled_from(
    [
        by_type("message"),
        by_type("ping"),
        by_thread("1"),
        by_thread("2"),
        always(),
        never(),
        staff_only(),
        by_trigger("command"),
    ]
)
_events = st.builds(
    _event,
    st.sampled_from(["message", "ping"]),
    st.sampled_from(["1", "2", "3"]),
    st.sampled_from([None, 101, 5]),
    st.sampled_from([None, "command", "mention"]),
)


@given(a=_filters, b=_filters, c=_filters, event=_events)
def test_filter_algebra_laws(a: Filter, b: Filter, c: Filter, event: Any) -> None:
    assert (~~a)(event) == a(event)  # double negation
    assert (~(a & b))(event) == ((~a) | (~b))(event)  # De Morgan
    assert (~(a | b))(event) == ((~a) & (~b))(event)
    assert (a & b)(event) == (b & a)(event)  # commutativity
    assert (a | b)(event) == (b | a)(event)
    assert ((a & b) & c)(event) == (a & (b & c))(event)  # associativity
    assert (a & (b | c))(event) == ((a & b) | (a & c))(event)  # distributivity
    assert (a & a)(event) == a(event) == (a | a)(event)  # idempotence
    assert (a & always())(event) == a(event)
    assert (a | never())(event) == a(event)
    assert (a & never())(event) is False
    assert (a | always())(event) is True
