"""Helpers for the events unit tests (fixtures-as-factories: importlib mode has no siblings)."""

from __future__ import annotations

import copy
import json
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pytest

from AnarchyBots.events import Event, MessageLikeEvent, parse_event

if TYPE_CHECKING:
    from collections.abc import Callable

FIXTURE_EVENTS = Path(__file__).resolve().parents[2] / "fixtures" / "events"
BOT_ID = "6f1c2b9e-3d4a-4e5f-8a7b-1c2d3e4f5a6b"


@pytest.fixture
def raw_event() -> Callable[[str], dict[str, Any]]:
    """Load a raw event object from tests/fixtures/events (a fresh copy every call)."""

    def load(name: str) -> dict[str, Any]:
        data = json.loads((FIXTURE_EVENTS / f"{name}.json").read_text(encoding="utf-8"))
        return copy.deepcopy(data)  # type: ignore[no-any-return]

    return load


class EventFactory:
    """Builds valid raw events / typed events with unique ids."""

    def __init__(self) -> None:
        self._n = 0

    def _id(self) -> str:
        self._n += 1
        return f"7c8d9e0f-1a2b-4c3d-8e4f-{self._n:012d}"

    def raw_message(
        self,
        *,
        thread_id: str = "48213",
        content: str = "hello",
        event_id: str | None = None,
        bot_id: str = BOT_ID,
        role: int | None = None,
        command: dict[str, Any] | None = None,
        type_: str = "message",
        trigger: str | None = None,
    ) -> dict[str, Any]:
        raw: dict[str, Any] = {
            "type": type_,
            "threadId": thread_id,
            "ndcId": 12,
            "message": {
                "messageId": str(90000 + self._n),
                "content": content,
                "createdTime": "2026-11-11T12:00:00.000Z",
                "mentions": [],
                "author": {
                    "uid": "0a1b2c3d-4e5f-4a6b-8c7d-9e0f1a2b3c4d",
                    "nickname": "Ana",
                    "role": role,
                    "level": 1,
                },
            },
            "eventId": event_id or self._id(),
            "eventTime": "2026-11-11T12:00:00.000Z",
            "botId": bot_id,
        }
        if trigger is not None:
            raw["trigger"] = trigger
        if command is not None:
            raw["command"] = command
        return raw

    def message(self, **kwargs: Any) -> Any:
        event = parse_event(self.raw_message(**kwargs))
        assert isinstance(event, MessageLikeEvent)
        return event

    def raw_ping(self, *, event_id: str | None = None, bot_id: str = BOT_ID) -> dict[str, Any]:
        return {
            "type": "ping",
            "eventId": event_id or self._id(),
            "eventTime": "2026-11-11T12:00:00.000Z",
            "botId": bot_id,
        }

    def ping(self, **kwargs: Any) -> Event:
        return parse_event(self.raw_ping(**kwargs))

    def raw_deleted(
        self, *, thread_id: str = "48213", message_id: str = "90210", event_id: str | None = None
    ) -> dict[str, Any]:
        return {
            "type": "message.deleted",
            "threadId": thread_id,
            "ndcId": 12,
            "messageId": message_id,
            "eventId": event_id or self._id(),
            "eventTime": "2026-11-11T12:00:00.000Z",
            "botId": BOT_ID,
        }


@pytest.fixture
def events() -> EventFactory:
    return EventFactory()


@pytest.fixture
def bot_id() -> str:
    return BOT_ID
