"""Typed events, ``parse_event`` and ``EventPage``."""

from __future__ import annotations

from datetime import UTC
from typing import Any

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from AnarchyBots.constants import EVENT_TYPES, ROLE_AGENT, ROLE_CURATOR, ROLE_LEADER
from AnarchyBots.events import (
    EVENT_CLASSES,
    Event,
    EventPage,
    InteractionEvent,
    MessageDeletedEvent,
    MessageEditedEvent,
    MessageEvent,
    PingEvent,
    RoomEndEvent,
    RoomJoinEvent,
    RoomKickedEvent,
    RoomLeaveEvent,
    RoomReadyEvent,
    RoomSpeakerEvent,
    ThreadAddedEvent,
    ThreadRemovedEvent,
    UnknownEvent,
    is_known_event_type,
    parse_event,
)
from AnarchyBots.exceptions import ProtocolError

EXPECTED_CLASS = {
    "message": MessageEvent,
    "message.edited": MessageEditedEvent,
    "message.deleted": MessageDeletedEvent,
    "interaction": InteractionEvent,
    "room.join": RoomJoinEvent,
    "room.leave": RoomLeaveEvent,
    "room.speaker": RoomSpeakerEvent,
    "room.ready": RoomReadyEvent,
    "room.kicked": RoomKickedEvent,
    "room.end": RoomEndEvent,
    "thread.added": ThreadAddedEvent,
    "thread.removed": ThreadRemovedEvent,
    "ping": PingEvent,
}


def test_every_documented_type_has_a_class() -> None:
    assert set(EVENT_CLASSES) == set(EVENT_TYPES) == set(EXPECTED_CLASS)
    for name, cls in EXPECTED_CLASS.items():
        assert EVENT_CLASSES[name] is cls
        assert is_known_event_type(name)
    assert not is_known_event_type("poll.vote")


@pytest.mark.parametrize("name", sorted(EXPECTED_CLASS))
def test_each_fixture_parses_to_its_class(name: str, raw_event: Any) -> None:
    event = parse_event(raw_event(name))
    assert type(event) is EXPECTED_CLASS[name]
    assert event.type == name
    assert isinstance(event.event_id, str)
    assert event.bot_id == "6f1c2b9e-3d4a-4e5f-8a7b-1c2d3e4f5a6b"
    assert event.event_time.tzinfo is not None
    assert event.event_time.utcoffset() == UTC.utcoffset(None)
    if name == "ping":
        assert event.thread_id is None
        assert event.ndc_id is None
    else:
        assert event.thread_id == "48213"
        assert event.ndc_id == 12


def test_identifiers_stay_strings(raw_event: Any) -> None:
    raw = raw_event("message")
    raw["threadId"] = 48213  # a numeric id must be kept as text, never an int
    raw["message"]["messageId"] = 90210
    event = parse_event(raw)
    assert isinstance(event, MessageEvent)
    assert event.thread_id == "48213"
    assert event.message.message_id == "90210"


def test_message_event_details(raw_event: Any) -> None:
    event = parse_event(raw_event("message"))
    assert isinstance(event, MessageEvent)
    assert event.content == "!play lofi"
    assert event.trigger == "command"
    assert event.command is not None
    assert event.command.name == "play"
    assert tuple(event.command.args) == ("lofi",)
    assert event.command.text == "lofi"
    assert event.is_command
    assert event.message.author.role == 101
    assert event.message.author.level == 7


def test_edited_event_is_a_sibling_not_a_message_event(raw_event: Any) -> None:
    edited = parse_event(raw_event("message.edited"))
    assert isinstance(edited, MessageEditedEvent)
    assert not isinstance(edited, MessageEvent)  # an edited command must not look like a new one
    assert edited.message.edited_time is not None


@pytest.mark.parametrize(
    ("role", "expected"),
    [
        (ROLE_AGENT, True),
        (ROLE_LEADER, True),
        (ROLE_CURATOR, True),
        (None, False),  # not a member
        (0, False),
        (103, False),
        (-1, False),
    ],
)
def test_is_staff_fails_closed(events: Any, role: int | None, expected: bool) -> None:
    assert events.message(role=role).is_staff is expected


def test_interaction_never_proves_staff(raw_event: Any) -> None:
    event = parse_event(raw_event("interaction"))
    assert isinstance(event, InteractionEvent)
    assert event.is_staff is False
    assert event.button_id == "a"
    assert event.label == "Equipo A"
    assert event.user.uid == "0a1b2c3d-4e5f-4a6b-8c7d-9e0f1a2b3c4d"
    # a button press carries no role at all: there is nothing to forge or trust
    assert not hasattr(event.user, "role")


def test_interaction_null_nickname(raw_event: Any) -> None:
    event = parse_event(raw_event("interaction_null_nickname"))
    assert isinstance(event, InteractionEvent)
    assert event.user.nickname is None


def test_room_events(raw_event: Any) -> None:
    kicked = parse_event(raw_event("room.kicked"))
    assert isinstance(kicked, RoomKickedEvent)
    assert kicked.retry_after == 1800
    join = parse_event(raw_event("room.join"))
    assert isinstance(join, RoomJoinEvent)
    assert join.speaker is False
    speaker = parse_event(raw_event("room.speaker"))
    assert isinstance(speaker, RoomSpeakerEvent)
    assert speaker.speaker is True


def test_thread_added_title(raw_event: Any) -> None:
    event = parse_event(raw_event("thread.added"))
    assert isinstance(event, ThreadAddedEvent)
    assert event.thread is not None
    assert event.thread.title == "General"


def test_deleted_event(raw_event: Any) -> None:
    event = parse_event(raw_event("message.deleted"))
    assert isinstance(event, MessageDeletedEvent)
    assert event.message_id == "90210"


def test_unknown_type_keeps_the_whole_payload(raw_event: Any) -> None:
    raw = raw_event("unknown_future_type")
    event = parse_event(raw)
    assert isinstance(event, UnknownEvent)
    assert event.type == "poll.vote"
    assert event.parse_error is None
    assert not event.malformed
    assert event.payload == raw
    assert event.to_wire() == raw
    assert event.to_wire() is not event.payload  # a copy
    assert event.thread_id == "48213"
    assert event.event_id == raw["eventId"]


def test_unknown_extra_fields_are_preserved_on_known_events(raw_event: Any) -> None:
    raw = raw_event("message_extra_fields")
    event = parse_event(raw)
    assert isinstance(event, MessageEvent)
    assert event.extras["futureTopLevelField"] == {"nested": [1, 2, {"deep": True}]}
    assert event.message.extras["futureMessageField"] == "x"
    assert event.message.author.extras["futureAuthorField"] == 42
    wire = event.to_wire()
    assert wire["futureTopLevelField"] == raw["futureTopLevelField"]
    assert wire["message"]["futureMessageField"] == "x"


def test_unknown_trigger_value_is_tolerated(events: Any) -> None:
    event = events.message(trigger="telepathy")
    assert event.trigger == "telepathy"


def test_to_wire_roundtrips_known_events(raw_event: Any) -> None:
    for name in EXPECTED_CLASS:
        event = parse_event(raw_event(name))
        again = parse_event(event.to_wire())
        assert type(again) is type(event)
        assert again.event_id == event.event_id
        assert again.event_time == event.event_time


def test_malformed_known_event_becomes_unknown_with_value_free_error(events: Any) -> None:
    raw = events.raw_message(content="TOP-SECRET-CHAT-TEXT")
    del raw["message"]["author"]
    event = parse_event(raw)
    assert isinstance(event, UnknownEvent)
    assert event.malformed
    assert event.type == "message"
    assert event.parse_error is not None
    assert "message.author" in event.parse_error
    assert "TOP-SECRET-CHAT-TEXT" not in event.parse_error
    assert event.payload["message"]["content"] == "TOP-SECRET-CHAT-TEXT"  # payload stays available


def test_missing_required_envelope_field_is_malformed(raw_event: Any) -> None:
    raw = raw_event("ping")
    del raw["eventId"]
    event = parse_event(raw)
    assert isinstance(event, UnknownEvent)
    assert event.malformed


@pytest.mark.parametrize("bad", [None, 3, "message", ["type"], b"{}"])
def test_parse_event_rejects_non_mappings(bad: Any) -> None:
    with pytest.raises(ProtocolError):
        parse_event(bad)


@pytest.mark.parametrize("type_", [None, 5, "", ["message"], {"a": 1}])
def test_parse_event_requires_a_string_type(type_: Any) -> None:
    with pytest.raises(ProtocolError):
        parse_event({"type": type_, "eventId": "x"})
    with pytest.raises(ProtocolError):
        parse_event({"eventId": "x"})


# ---------------------------------------------------------------------- EventPage
def test_event_page_from_wire(raw_event: Any) -> None:
    page = EventPage.from_wire(
        {
            "anarchy:statuscode": 0,
            "anarchy:timestamp": "2026-11-11T12:00:00.123Z",
            "eventList": [
                raw_event("message"),
                raw_event("interaction"),
                raw_event("unknown_future_type"),
            ],
            "cursor": "17",
            "missed": False,
        }
    )
    assert page.cursor == "17"
    assert page.missed is False
    assert len(page) == 3
    assert [type(e) for e in page] == [MessageEvent, InteractionEvent, UnknownEvent]


def test_event_page_cursor_may_be_an_int_but_is_kept_as_text() -> None:
    page = EventPage.from_wire({"eventList": [], "cursor": 17})
    assert page.cursor == "17"
    assert page.events == []
    assert page.missed is False


def test_event_page_missed_flag() -> None:
    assert EventPage.from_wire({"eventList": [], "cursor": "0", "missed": True}).missed is True
    assert EventPage.from_wire({"eventList": [], "cursor": "0", "missed": "yes"}).missed is False


@pytest.mark.parametrize(
    "bad",
    [
        None,
        [],
        {"cursor": "1"},
        {"eventList": {}, "cursor": "1"},
        {"eventList": [], "cursor": None},
        {"eventList": [], "cursor": True},
        {"eventList": [], "cursor": ["1"]},
        {"eventList": []},
    ],
)
def test_event_page_rejects_malformed_pages(bad: Any) -> None:
    with pytest.raises(ProtocolError):
        EventPage.from_wire(bad)


def test_event_page_never_wedges_on_a_poisoned_entry(raw_event: Any) -> None:
    page = EventPage.from_wire(
        {"eventList": [raw_event("ping"), "garbage", {"no": "type"}, 7, None], "cursor": "9"}
    )
    assert len(page) == 5
    assert isinstance(page.events[0], PingEvent)
    for broken in page.events[1:]:
        assert isinstance(broken, UnknownEvent)
        assert broken.parse_error


# ---------------------------------------------------------------------- hypothesis
_json = st.recursive(
    st.none() | st.booleans() | st.integers() | st.floats(allow_nan=False) | st.text(max_size=20),
    lambda children: (
        st.lists(children, max_size=4) | st.dictionaries(st.text(max_size=12), children, max_size=5)
    ),
    max_leaves=12,
)


@settings(max_examples=200, deadline=None)
@given(st.dictionaries(st.text(max_size=12), _json, max_size=8))
def test_parse_event_never_crashes_on_arbitrary_mappings(obj: dict[str, Any]) -> None:
    try:
        event = parse_event(obj)
    except ProtocolError:
        assert not isinstance(obj.get("type"), str) or not obj.get("type")
        return
    assert isinstance(event, Event)
    assert event.type == obj["type"]


@settings(max_examples=200, deadline=None)
@given(
    type_=st.sampled_from(sorted(EXPECTED_CLASS)),
    extras=st.dictionaries(st.text(min_size=1, max_size=10), _json, max_size=4),
    drop=st.lists(
        st.sampled_from(["eventId", "eventTime", "botId", "threadId", "message", "user"]),
        max_size=3,
    ),
)
def test_known_types_with_random_extras_and_missing_keys_never_crash(
    type_: str, extras: dict[str, Any], drop: list[str]
) -> None:
    base: dict[str, Any] = {
        "type": type_,
        "eventId": "e",
        "eventTime": "2026-11-11T12:00:00Z",
        "botId": "b",
        "threadId": "1",
        "messageId": "2",
        "buttonId": "a",
        "message": {"messageId": "2", "content": "x", "author": {"uid": "u"}},
        "user": {"uid": "u"},
        "speaker": True,
    }
    obj = {**extras, **base}
    for key in drop:
        obj.pop(key, None)
    event = parse_event(obj)
    assert isinstance(event, Event)
    assert event.type == type_
