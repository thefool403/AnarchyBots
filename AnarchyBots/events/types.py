"""Typed events for the Anarchy Bot API v1.

Upstream reference: <https://api.anarchyapps.org/developers/bots#referencia-eventos>.

Design notes
------------
* Every event carries ``type``, ``eventId``, ``eventTime``, ``botId`` and (except ``ping``)
  ``threadId`` and ``ndcId``. Identifiers stay strings; ``ndc_id`` is the only number.
* **Forward compatible.** Unknown fields on known events are preserved (``event.extras``). An
  unknown ``type`` becomes :class:`UnknownEvent`, which keeps the complete payload. A *known*
  type whose payload is malformed also becomes an :class:`UnknownEvent`, with ``parse_error``
  set to a value-free summary, so one poisoned event can never wedge a polling loop. Handlers
  registered for an explicit type never receive such a malformed event (fail closed).
* ``message.edited`` is **not** a :class:`MessageEvent`: it is a sibling class, so
  ``isinstance(event, MessageEvent)`` cannot accidentally run an edited command twice.
* Roles. ``MessageEvent.message.author.role`` is the community role (100 Agent, 101 leader,
  102 curator; ``None`` for non-members). ``InteractionEvent`` carries **no role**: an
  interaction can never be shown to be from staff, so :attr:`Event.is_staff` is ``False``
  for it. Privileged button actions must therefore fail closed unless the application can
  authorize the user through some other verified channel.
"""

from collections.abc import Iterator, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from types import MappingProxyType
from typing import Any, ClassVar, Final, Self, cast

from pydantic import Field
from pydantic import ValidationError as PydanticValidationError

from AnarchyBots.constants import EVENT_TYPES, STAFF_ROLES
from AnarchyBots.exceptions import ProtocolError
from AnarchyBots.models import CommandInfo, EventMessage, ResponseModel, User
from AnarchyBots.models._types import IdStr, UtcDatetime, UuidStr

__all__ = [
    "EVENT_CLASSES",
    "Event",
    "EventPage",
    "EventThread",
    "InteractionEvent",
    "MessageDeletedEvent",
    "MessageEditedEvent",
    "MessageEvent",
    "MessageLikeEvent",
    "PingEvent",
    "RoomEndEvent",
    "RoomJoinEvent",
    "RoomKickedEvent",
    "RoomLeaveEvent",
    "RoomReadyEvent",
    "RoomSpeakerEvent",
    "ThreadAddedEvent",
    "ThreadRemovedEvent",
    "UnknownEvent",
    "is_known_event_type",
    "parse_event",
]

_EPOCH: Final = datetime(1970, 1, 1, tzinfo=UTC)


class _EventModel(ResponseModel):
    """Shared base of every event model (lenient, immutable, camelCase, unknown fields kept)."""


class EventThread(_EventModel):
    """The ``thread`` object of ``thread.added`` (only the title is documented)."""

    title: str | None = None


class Event(_EventModel):
    """Base class of every event.

    Attributes:
        type: Upstream event type, e.g. ``"message"``.
        event_id: UUID string, identical on every retry/redelivery: **deduplicate on it**.
        event_time: When the event happened (timezone-aware UTC).
        bot_id: The bot the event was addressed to.
        thread_id: The chat (a string of digits) or ``None`` (``ping``).
        ndc_id: The community number or ``None``.
    """

    TYPE: ClassVar[str] = ""

    type: str
    event_id: UuidStr
    event_time: UtcDatetime
    bot_id: UuidStr
    thread_id: IdStr | None = None
    ndc_id: int | None = None

    @property
    def is_staff(self) -> bool:
        """Whether the event *proves* its actor is community staff. ``False`` unless proven.

        Only message events carry the author's role. Everything else (notably button
        interactions) returns ``False``: authorization must fail closed.
        """
        return False


# --------------------------------------------------------------------------------------
# message family
# --------------------------------------------------------------------------------------


class MessageLikeEvent(Event):
    """Fields shared by ``message`` and ``message.edited``."""

    thread_id: IdStr  # pyright: ignore[reportGeneralTypeIssues, reportIncompatibleVariableOverride]
    message: EventMessage
    trigger: str | None = None
    """``"command"``, ``"mention"``, ``"reply"`` or ``None`` (read-all). Unknown values are kept."""
    command: CommandInfo | None = None
    """The command already split with the bot's own prefix (``!play lofi`` → ``name="play"``)."""

    @property
    def content(self) -> str:
        """The message text."""
        return self.message.content

    @property
    def is_command(self) -> bool:
        """``True`` when upstream parsed a command out of the text."""
        return self.command is not None

    @property
    def is_staff(self) -> bool:
        """``True`` only when the author's community role is Agent, leader or curator.

        ``role`` is ``None`` for non-members, which is *not* staff (fail closed).
        """
        role = self.message.author.role
        return role is not None and role in STAFF_ROLES


class MessageEvent(MessageLikeEvent):
    """``message``: a new text from a person."""

    TYPE: ClassVar[str] = "message"


class MessageEditedEvent(MessageLikeEvent):
    """``message.edited``: a person edited a text (looks like ``message`` — check the type)."""

    TYPE: ClassVar[str] = "message.edited"


class MessageDeletedEvent(Event):
    """``message.deleted``: delete your own stored copy of ``message_id``."""

    TYPE: ClassVar[str] = "message.deleted"

    thread_id: IdStr  # pyright: ignore[reportGeneralTypeIssues, reportIncompatibleVariableOverride]
    message_id: IdStr


class InteractionEvent(Event):
    """``interaction``: someone pressed a button of the bot's message.

    Carries **no** role information. ``is_staff`` is therefore always ``False``.
    """

    TYPE: ClassVar[str] = "interaction"

    thread_id: IdStr  # pyright: ignore[reportGeneralTypeIssues, reportIncompatibleVariableOverride]
    message_id: IdStr
    button_id: str
    label: str | None = None
    user: User


# --------------------------------------------------------------------------------------
# live-room family (community bots)
# --------------------------------------------------------------------------------------


class RoomJoinEvent(Event):
    """``room.join``: someone joined the room the bot is in."""

    TYPE: ClassVar[str] = "room.join"

    thread_id: IdStr  # pyright: ignore[reportGeneralTypeIssues, reportIncompatibleVariableOverride]
    user: User
    speaker: bool | None = None


class RoomLeaveEvent(Event):
    """``room.leave``: someone left the room."""

    TYPE: ClassVar[str] = "room.leave"

    thread_id: IdStr  # pyright: ignore[reportGeneralTypeIssues, reportIncompatibleVariableOverride]
    user: User


class RoomSpeakerEvent(Event):
    """``room.speaker``: someone moved to speaking (``speaker=True``) or listening."""

    TYPE: ClassVar[str] = "room.speaker"

    thread_id: IdStr  # pyright: ignore[reportGeneralTypeIssues, reportIncompatibleVariableOverride]
    user: User
    speaker: bool


class RoomReadyEvent(Event):
    """``room.ready``: the bot may now publish audio in the room."""

    TYPE: ClassVar[str] = "room.ready"

    thread_id: IdStr  # pyright: ignore[reportGeneralTypeIssues, reportIncompatibleVariableOverride]


class RoomKickedEvent(Event):
    """``room.kicked``: the host removed the bot; it may not return for ``retry_after`` seconds."""

    TYPE: ClassVar[str] = "room.kicked"

    thread_id: IdStr  # pyright: ignore[reportGeneralTypeIssues, reportIncompatibleVariableOverride]
    retry_after: float | None = None


class RoomEndEvent(Event):
    """``room.end``: the room ended (never dropped by the server)."""

    TYPE: ClassVar[str] = "room.end"

    thread_id: IdStr  # pyright: ignore[reportGeneralTypeIssues, reportIncompatibleVariableOverride]


# --------------------------------------------------------------------------------------
# thread + ping
# --------------------------------------------------------------------------------------


class ThreadAddedEvent(Event):
    """``thread.added``: a leader added the bot to a chat."""

    TYPE: ClassVar[str] = "thread.added"

    thread_id: IdStr  # pyright: ignore[reportGeneralTypeIssues, reportIncompatibleVariableOverride]
    thread: EventThread | None = None


class ThreadRemovedEvent(Event):
    """``thread.removed``: the bot was removed from a chat."""

    TYPE: ClassVar[str] = "thread.removed"

    thread_id: IdStr  # pyright: ignore[reportGeneralTypeIssues, reportIncompatibleVariableOverride]


class PingEvent(Event):
    """``ping``: the webhook test (``POST /events/test``); belongs to no chat."""

    TYPE: ClassVar[str] = "ping"


# --------------------------------------------------------------------------------------
# unknown / malformed
# --------------------------------------------------------------------------------------


class UnknownEvent(Event):
    """An event type this SDK version does not know — or a known type that failed validation.

    The complete original payload is available as :attr:`payload`. ``parse_error`` is ``None``
    for a genuinely unknown type and a value-free summary (``"message.author.uid: missing"``) when
    a known type was malformed.
    """

    TYPE: ClassVar[str] = ""

    event_id: UuidStr = ""
    event_time: UtcDatetime = _EPOCH
    bot_id: UuidStr = ""
    payload: dict[str, Any] = Field(default_factory=dict, exclude=True)
    parse_error: str | None = Field(default=None, exclude=True)

    @property
    def malformed(self) -> bool:
        """``True`` when a *known* event type failed validation (never routed to typed handlers)."""
        return self.parse_error is not None and self.type in EVENT_CLASSES

    def to_wire(self) -> dict[str, Any]:
        """The original payload (a copy)."""
        return dict(self.payload)


EVENT_CLASSES: Final[Mapping[str, type[Event]]] = MappingProxyType(
    {
        cls.TYPE: cls
        for cls in (
            MessageEvent,
            MessageEditedEvent,
            MessageDeletedEvent,
            InteractionEvent,
            RoomJoinEvent,
            RoomLeaveEvent,
            RoomSpeakerEvent,
            RoomReadyEvent,
            RoomKickedEvent,
            RoomEndEvent,
            ThreadAddedEvent,
            ThreadRemovedEvent,
            PingEvent,
        )
    }
)
"""``type`` string → event class for every type this SDK version models."""

if set(EVENT_CLASSES) != set(EVENT_TYPES):  # pragma: no cover - import-time self-check
    raise RuntimeError("AnarchyBots.events.types is out of sync with constants.EVENT_TYPES")


def is_known_event_type(event_type: str) -> bool:
    """Whether the SDK models ``event_type`` with a dedicated class."""
    return event_type in EVENT_CLASSES


def _summarize(exc: PydanticValidationError) -> str:
    """A short, **value-free** description of a pydantic error (never echoes chat content)."""
    parts = [
        f"{'.'.join(str(p) for p in err['loc']) or '<root>'}: {err['type']}"
        for err in exc.errors(include_url=False, include_input=False)[:5]
    ]
    return "; ".join(parts)


def _unknown(obj: Mapping[str, Any], parse_error: str | None) -> UnknownEvent:
    # JSON object keys are always strings, but ``parse_event`` also accepts arbitrary mappings:
    # coerce so the fallback itself can never raise (it is the last line of defence).
    payload = {str(key): value for key, value in obj.items()}
    data: dict[str, Any] = {
        "type": str(payload.get("type", "")),
        "payload": payload,
        "parse_error": parse_error,
    }
    for wire, attr in (("eventId", "event_id"), ("botId", "bot_id")):
        value = payload.get(wire)
        if isinstance(value, str):
            data[attr] = value
    thread_id = payload.get("threadId")
    if isinstance(thread_id, (str, int)) and not isinstance(thread_id, bool):
        data["thread_id"] = str(thread_id)
    try:
        return UnknownEvent.model_validate(data)
    except PydanticValidationError:  # pragma: no cover - defensive; all fields above are validated
        return UnknownEvent(type=data["type"], payload=payload, parse_error=parse_error)


def parse_event(obj: Mapping[str, Any]) -> Event:
    """Turn one wire object into a typed event.

    Never raises for an unknown ``type`` (→ :class:`UnknownEvent`) nor for a known type with a
    malformed body (→ :class:`UnknownEvent` with ``parse_error``).

    Raises:
        ProtocolError: ``obj`` is not a mapping or has no non-empty string ``type``.
    """
    if not isinstance(obj, Mapping):  # pyright: ignore[reportUnnecessaryIsInstance]
        raise ProtocolError("An event must be a JSON object")
    event_type = obj.get("type")
    if not isinstance(event_type, str) or not event_type:
        raise ProtocolError("An event must carry a non-empty string 'type'")
    cls = EVENT_CLASSES.get(event_type)
    if cls is None:
        return _unknown(obj, None)
    try:
        return cls.model_validate(dict(obj))
    except PydanticValidationError as exc:
        return _unknown(obj, _summarize(exc))


@dataclass(frozen=True, slots=True)
class EventPage:
    """One ``GET /events`` answer.

    Attributes:
        events: The page's events in order (entries that are not valid event objects appear as
            :class:`UnknownEvent` with ``parse_error`` so the cursor can still advance).
        cursor: Opaque cursor to pass as ``after`` next time (a string, e.g. ``"17"``).
        missed: ``True`` when events were lost between your cursor and this page (they expired
            or exceeded the 1000-event cap). Never ignore it silently.
    """

    events: list[Event] = field(default_factory=list[Event])
    cursor: str = ""
    missed: bool = False

    def __len__(self) -> int:
        return len(self.events)

    def __iter__(self) -> Iterator[Event]:
        return iter(self.events)

    @classmethod
    def from_wire(cls, obj: Mapping[str, Any]) -> Self:
        """Parse the ``GET /events`` answer (envelope keys, if present, are ignored).

        Raises:
            ProtocolError: ``obj`` is not a mapping, ``eventList`` is not a list or ``cursor`` is
                missing / not a string-or-integer.
        """
        if not isinstance(obj, Mapping):  # pyright: ignore[reportUnnecessaryIsInstance]
            raise ProtocolError("An events page must be a JSON object")
        raw_value: object = obj.get("eventList")
        if not isinstance(raw_value, list):
            raise ProtocolError("An events page must carry an 'eventList' array")
        raw_list = cast("list[object]", raw_value)
        cursor = obj.get("cursor")
        if isinstance(cursor, bool) or not isinstance(cursor, (str, int)):
            raise ProtocolError("An events page must carry a 'cursor' string")
        events: list[Event] = []
        item: Any
        for item in raw_list:
            try:
                events.append(parse_event(item))
            except ProtocolError as exc:
                payload: Mapping[str, Any] = {}
                if isinstance(item, Mapping):
                    payload = cast("Mapping[str, Any]", item)
                events.append(_unknown(payload, str(exc)))
        return cls(events=events, cursor=str(cursor), missed=obj.get("missed") is True)
