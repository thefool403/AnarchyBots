"""Messages: what events carry, what the API stores, and the send / edit request bodies.

Response side (lenient, immutable): :class:`EventMessage`, :class:`ChatMessage`, :class:`Message`,
:class:`MessageExtensions`, :class:`BotExtension`.

Request side (strict, raises :class:`AnarchyBots.exceptions.ValidationError`):
:class:`SendMessageRequest`, :class:`EditMessageRequest`.
"""

from __future__ import annotations

# ruff: noqa: TC001
# (pydantic resolves field annotations at runtime, so these imports must stay at module level.)
from collections.abc import Mapping, Sequence
from typing import Annotated, Any, Self, cast

from pydantic import AfterValidator, BeforeValidator, ValidationInfo, model_validator
from pydantic_core import PydanticCustomError

from AnarchyBots.constants import BUTTON_ID_RE, MEDIA_TYPE_PHOTO, Limits
from AnarchyBots.exceptions import ValidationError
from AnarchyBots.models._base import RequestModel, ResponseModel
from AnarchyBots.models._types import (
    IdStr,
    UtcDatetime,
    UuidStr,
    bounded,
    is_lenient,
    media_url_validator,
    omittable,
    require_str,
)
from AnarchyBots.models.button import Button, buttons_to_wire
from AnarchyBots.models.embed import Embed, image_in
from AnarchyBots.models.user import MessageAuthor
from AnarchyBots.utils.ids import normalize_numeric_id
from AnarchyBots.utils.sentinel import UNSET, _Unset  # pyright: ignore[reportPrivateUsage]

__all__ = [
    "BotExtension",
    "ChatMessage",
    "EditMessageRequest",
    "EventMessage",
    "Message",
    "MessageExtensions",
    "SendMessageRequest",
]


def _none_to_empty(value: Any) -> Any:
    return "" if value is None else value


# --------------------------------------------------------------------------- response models
class EventMessage(ResponseModel):
    """The ``message`` object of ``message`` / ``message.edited`` events (and of ``GET
    .../messages/:messageId``).

    Every id is a ``str``. ``content`` is ``""`` when upstream sent ``null`` (e.g. a blanked deleted
    message).
    """

    message_id: IdStr
    content: Annotated[str, BeforeValidator(_none_to_empty)] = ""
    created_time: UtcDatetime | None = None
    reply_message_id: IdStr | None = None
    mentions: tuple[str, ...] = ()
    author: MessageAuthor
    edited_time: UtcDatetime | None = None


class ChatMessage(EventMessage):
    """A message read with ``GET /threads/:threadId/messages/:messageId``: the event shape plus
    ``own``.

    For the bot's own messages ``buttons``, ``editedTime`` and — for a photo — ``image`` or — for an
    embed — ``embed`` and ``text`` are present as well.
    """

    own: bool = False
    buttons: tuple[Button, ...] | None = None
    image: str | None = None
    embed: Embed | None = None
    text: str | None = None


class BotExtension(ResponseModel):
    """``extensions.bot`` of a message sent by a bot: its id, buttons and — for embeds — the card
    and your text.
    """

    id: UuidStr | None = None
    buttons: tuple[Button, ...] = ()
    embed: Embed | None = None
    text: str | None = None


class MessageExtensions(ResponseModel):
    """``extensions`` of a stored message (unknown extension keys are preserved in ``extras``)."""

    bot: BotExtension | None = None
    edited_time: UtcDatetime | None = None


class Message(ResponseModel):
    """A stored chat message as returned by send (``POST``) and edit (``PATCH``).

    A bot photo has ``media_type == 100`` and ``media_value`` = the image URL; an embed lives in
    ``extensions.bot.embed``. ``reply_message`` is the full quote, present only if the bot may read
    the quoted message (otherwise only ``reply_message_id`` is set); its shape is not documented, so
    it stays a mapping.
    """

    message_id: IdStr
    thread_id: IdStr | None = None
    uid: UuidStr | None = None
    type: int | None = None
    content: str | None = None
    created_time: UtcDatetime | None = None
    media_value: str | None = None
    media_type: int | None = None
    extensions: MessageExtensions | None = None
    reply_message_id: IdStr | None = None
    reply_message: dict[str, Any] | None = None

    @property
    def buttons(self) -> tuple[Button, ...]:
        """Buttons still attached to the message (empty once removed)."""
        bot = self.extensions.bot if self.extensions else None
        return bot.buttons if bot else ()

    @property
    def embed(self) -> Embed | None:
        bot = self.extensions.bot if self.extensions else None
        return bot.embed if bot else None

    @property
    def is_photo(self) -> bool:
        return self.media_type == MEDIA_TYPE_PHOTO

    @property
    def image_url(self) -> str | None:
        return self.media_value if self.is_photo else None

    @property
    def edited_time(self) -> UtcDatetime | None:
        return self.extensions.edited_time if self.extensions else None


# --------------------------------------------------------------------------- request models
MessageText = Annotated[str, bounded(Limits.MESSAGE_MAX_CHARS)]


def _reply_id(value: Any) -> str:
    try:
        return normalize_numeric_id(value, name="reply_message_id")
    except ValidationError as exc:
        raise PydanticCustomError(
            "id_format", "Must be a string of 1-32 digits (a message id)"
        ) from exc


def _check_button_count(value: tuple[Button, ...], info: ValidationInfo) -> tuple[Button, ...]:
    if not is_lenient(info) and len(value) > Limits.BUTTONS_MAX:
        raise PydanticCustomError(
            "too_long",
            "At most {max_length} buttons per message",
            {"max_length": Limits.BUTTONS_MAX},
        )
    return value


ReplyId = Annotated[str, BeforeValidator(_reply_id)]
ImageRef = Annotated[str, BeforeValidator(image_in), media_url_validator]


class SendMessageRequest(RequestModel):
    """Body of ``POST /threads/:threadId/messages``.

    Rules enforced locally (each is an upstream rule; the server stays authoritative):

    * one of ``content`` / ``image`` / ``embed`` is required (else upstream ``invalid_content``);
    * ``image`` (a photo) goes *alone* — no ``content``, ``buttons`` or ``embed``
      (``invalid_request``); only ``reply_message_id`` may accompany it;
    * ``embed`` may carry ``content`` and ``buttons``; up to 5 buttons; ``content`` 1-2000
      characters.

    ``None`` means "not provided"; the idempotency key is a header and lives on the request spec,
    not here.
    """

    content: MessageText | None = None
    buttons: Annotated[tuple[Button, ...], AfterValidator(_check_button_count)] = ()
    reply_message_id: ReplyId | None = None
    image: ImageRef | None = None
    embed: Embed | None = None

    @model_validator(mode="before")
    @classmethod
    def _normalise_inputs(cls, data: Any) -> Any:
        if isinstance(data, Mapping):
            payload = dict(cast("Mapping[str, Any]", data))
            if payload.get("buttons") is None:
                payload.pop("buttons", None)
            if isinstance(payload.get("embed"), Mapping):
                payload["embed"] = Embed.coerce(payload["embed"])
            return payload
        return data

    @model_validator(mode="after")
    def _check_combination(self, info: ValidationInfo) -> Self:
        if is_lenient(info):
            return self
        if self.content is None and self.image is None and self.embed is None:
            raise PydanticCustomError("send_empty", "One of content, image or embed is required")
        if self.image is not None and (
            self.content is not None or self.buttons or self.embed is not None
        ):
            raise PydanticCustomError(
                "send_image_alone",
                "A photo goes alone: do not combine image with content, buttons or embed "
                "(use an embed with an image for that)",
            )
        return self

    def to_wire(self) -> dict[str, Any]:
        """JSON body exactly as upstream expects it (``replyMessageId`` camelCase, absent keys
        omitted).
        """
        wire: dict[str, Any] = {}
        if self.content is not None:
            wire["content"] = self.content
        if self.buttons:
            wire["buttons"] = buttons_to_wire(self.buttons)
        if self.reply_message_id is not None:
            wire["replyMessageId"] = self.reply_message_id
        if self.image is not None:
            wire["image"] = self.image
        if self.embed is not None:
            wire["embed"] = self.embed.to_wire()
        return wire

    @classmethod
    def build(
        cls,
        *,
        content: str | None = None,
        buttons: Sequence[Button | Mapping[str, Any] | tuple[str, str]] | None = None,
        embed: Embed | Mapping[str, Any] | None = None,
        image: str | Any | None = None,
        reply_to: str | int | None = None,
    ) -> Self:
        """Friendly constructor for the resources layer (``reply_to`` -> ``reply_message_id``)."""
        from AnarchyBots.models.button import coerce_buttons

        return cls(
            content=content,
            buttons=coerce_buttons(buttons),
            embed=None if embed is None else Embed.coerce(embed),
            image=image,
            reply_message_id=None if reply_to is None else str(reply_to),
        )


ButtonIds = tuple[str, ...]


def _message_text(value: Any) -> str:
    text = require_str(value)
    if not 1 <= len(text) <= Limits.MESSAGE_MAX_CHARS:
        raise PydanticCustomError(
            "string_length",
            "Messages must have 1-{max_length} characters",
            {"max_length": Limits.MESSAGE_MAX_CHARS, "limit": Limits.MESSAGE_MAX_CHARS},
        )
    return text


def _check_remove_buttons(value: Any) -> Any:
    if value is True:
        return value
    if value is False:
        raise PydanticCustomError(
            "remove_buttons",
            "remove_buttons must be True or a list of button ids (omit it to keep the buttons)",
        )
    if isinstance(value, (str, bytes)) or not isinstance(value, Sequence):
        raise PydanticCustomError(
            "remove_buttons", "remove_buttons must be True or a list of button ids"
        )
    seq: Sequence[Any] = value  # pyright: ignore[reportUnknownVariableType]
    ids = tuple(seq)
    if not ids:
        raise PydanticCustomError("remove_buttons", "remove_buttons list must not be empty")
    for index, item in enumerate(ids):
        if not isinstance(item, str) or BUTTON_ID_RE.fullmatch(item) is None:
            raise PydanticCustomError(
                "remove_buttons",
                "remove_buttons[{index}] is not a valid button id",
                {"index": index},
            )
    return ids


class EditMessageRequest(RequestModel):
    """Body of ``PATCH /threads/:threadId/messages/:messageId``.

    ``content`` (plain text, editable only within 15 minutes) and/or ``remove_buttons`` (``True`` =
    all, or a list of button ids; any time). At least one is required. Buttons can only be removed,
    never added or relabelled. ``UNSET`` (the default) omits a key.
    """

    content: Annotated[str | _Unset, omittable(_message_text)] = UNSET
    remove_buttons: Annotated[bool | ButtonIds | _Unset, omittable(_check_remove_buttons)] = UNSET

    @model_validator(mode="after")
    def _needs_something(self, info: ValidationInfo) -> Self:
        if not is_lenient(info) and self.content is UNSET and self.remove_buttons is UNSET:
            raise PydanticCustomError("edit_empty", "Provide content and/or remove_buttons")
        return self

    def to_wire(self) -> dict[str, Any]:
        wire: dict[str, Any] = {}
        if self.content is not UNSET:
            wire["content"] = self.content
        remove = self.remove_buttons
        if isinstance(remove, tuple):
            wire["removeButtons"] = list(remove)
        elif remove is True:
            wire["removeButtons"] = True
        return wire
