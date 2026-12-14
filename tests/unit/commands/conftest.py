"""Fixtures-as-factories for the command framework tests (importlib mode has no sibling imports)."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any

import pytest

from AnarchyBots.commands import CommandApp
from AnarchyBots.events import MessageLikeEvent, parse_event
from AnarchyBots.events.types import InteractionEvent
from AnarchyBots.testing.clock import FakeClock

BOT_ID = "6f1c2b9e-3d4a-4e5f-8a7b-1c2d3e4f5a6b"
STAFF_UID = "0a1b2c3d-4e5f-4a6b-8c7d-9e0f1a2b3c4d"
USER_UID = "11111111-2222-4333-8444-555555555555"
THREAD = "48213"


@dataclass
class FakeMessages:
    """Records ``send`` / ``edit`` calls (the ``CommandClient.messages`` protocol)."""

    sent: list[dict[str, Any]] = field(default_factory=list)
    edits: list[dict[str, Any]] = field(default_factory=list)
    fail_send: BaseException | None = None

    async def send(
        self,
        thread_id: str,
        content: str | None = None,
        *,
        buttons: Any = None,
        embed: Any = None,
        image: Any = None,
        reply_to: str | None = None,
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        if self.fail_send is not None:
            raise self.fail_send
        record = {
            "thread_id": thread_id,
            "content": content,
            "buttons": buttons,
            "embed": embed,
            "image": image,
            "reply_to": reply_to,
            "idempotency_key": idempotency_key,
        }
        self.sent.append(record)
        return {"messageId": str(90000 + len(self.sent))}

    async def edit(self, thread_id: str, message_id: str, **kwargs: Any) -> dict[str, Any]:
        self.edits.append({"thread_id": thread_id, "message_id": message_id, **kwargs})
        return {}

    @property
    def texts(self) -> list[str | None]:
        return [s["content"] for s in self.sent]


class FakeClient:
    def __init__(self) -> None:
        self.messages = FakeMessages()


class EventMaker:
    """Builds typed events like the server would deliver them."""

    def __init__(self) -> None:
        self._n = 0

    def _eid(self) -> str:
        self._n += 1
        return f"7c8d9e0f-1a2b-4c3d-8e4f-{self._n:012d}"

    def message(
        self,
        content: str,
        *,
        role: int | None = 101,
        uid: str = STAFF_UID,
        nickname: str | None = "Ana",
        thread: str = THREAD,
        edited: bool = False,
        command: Any = "auto",
        trigger: str | None = "command",
        event_id: str | None = None,
        bot_id: str = BOT_ID,
        message_id: str = "90210",
        mentions: list[str] | None = None,
    ) -> MessageLikeEvent:
        raw: dict[str, Any] = {
            "type": "message.edited" if edited else "message",
            "threadId": thread,
            "message": {
                "messageId": message_id,
                "content": content,
                "createdTime": "2026-11-11T12:00:00.000Z",
                "mentions": mentions or [],
                "author": {"uid": uid, "nickname": nickname, "role": role, "level": 3},
            },
            "trigger": trigger,
            "ndcId": 12,
            "eventId": event_id or self._eid(),
            "eventTime": "2026-11-11T12:00:00.000Z",
            "botId": bot_id,
        }
        if edited:
            raw["message"]["editedTime"] = "2026-11-11T12:01:00.000Z"
        parsed_command = command
        if command == "auto":
            match = re.match(r"^!([^\W\d_][\w-]*)(?:\s+(.*))?$", content, re.DOTALL)
            parsed_command = (
                None
                if match is None
                else {
                    "name": match.group(1),
                    "args": (match.group(2) or "").split(),
                    "text": (match.group(2) or "").strip(),
                }
            )
        if parsed_command:
            raw["command"] = parsed_command
        event = parse_event(raw)
        assert isinstance(event, MessageLikeEvent)
        return event

    def interaction(
        self,
        button_id: str,
        *,
        uid: str = USER_UID,
        nickname: str | None = "Bo",
        message_id: str = "90211",
        thread: str = THREAD,
        bot_id: str = BOT_ID,
        event_id: str | None = None,
    ) -> InteractionEvent:
        event = parse_event(
            {
                "type": "interaction",
                "threadId": thread,
                "messageId": message_id,
                "buttonId": button_id,
                "label": "Press",
                "user": {"uid": uid, "nickname": nickname},
                "ndcId": 12,
                "eventId": event_id or self._eid(),
                "eventTime": "2026-11-11T12:00:00.000Z",
                "botId": bot_id,
            }
        )
        assert isinstance(event, InteractionEvent)
        return event


@pytest.fixture
def make() -> EventMaker:
    return EventMaker()


@pytest.fixture
def client() -> FakeClient:
    return FakeClient()


@pytest.fixture
def clock() -> FakeClock:
    return FakeClock()


@pytest.fixture
def app(client: FakeClient, clock: FakeClock) -> CommandApp:
    # these tests check notice *content* with several notices from one user at one instant, so the
    # automatic-notice throttle (tests/security/audit2) is switched off here
    return CommandApp(client, clock=clock, bot_id=BOT_ID, notice_cooldowns=None)
