"""Typed models for the Anarchy Bot API v1.

* Response models (:class:`ResponseModel`): lenient, immutable, forward compatible (unknown fields
  in ``.extras``).
* Builders / request bodies (:class:`Button`, :class:`Embed`, :class:`SendMessageRequest`,
  :class:`ProfileUpdate`...): strict, immutable, raise
  :class:`AnarchyBot.exceptions.ValidationError`.
"""

from __future__ import annotations

from AnarchyBot.models._base import (
    AnarchyModel,
    BuilderModel,
    RequestModel,
    ResponseModel,
    convert_validation_error,
)
from AnarchyBot.models._types import parse_uuid
from AnarchyBot.models.bot import BotIdentity, BotInfo, BotKind, EventsMode, WebhookHealth
from AnarchyBot.models.button import Button, buttons_to_wire, coerce_buttons
from AnarchyBot.models.command import CommandInfo
from AnarchyBot.models.embed import Embed, EmbedAuthor, EmbedField, EmbedFooter
from AnarchyBot.models.envelope import ApiEnvelope
from AnarchyBot.models.live import ChannelType, LiveGrant, LiveRoom
from AnarchyBot.models.media import MediaUpload
from AnarchyBot.models.message import (
    BotExtension,
    ChatMessage,
    EditMessageRequest,
    EventMessage,
    Message,
    MessageExtensions,
    SendMessageRequest,
)
from AnarchyBot.models.profile import (
    GalleryAdded,
    GalleryEntry,
    GalleryItem,
    Profile,
    ProfileResult,
    ProfileUpdate,
    normalize_cover_animation,
)
from AnarchyBot.models.thread import Thread
from AnarchyBot.models.user import MessageAuthor, User
from AnarchyBot.models.webhook import (
    DeliveryReason,
    DeliveryResult,
    DeliveryVia,
    PingInfo,
    TestDelivery,
    WebhookFailure,
    WebhookFailures,
)

__all__ = [
    "AnarchyModel",
    "ApiEnvelope",
    "BotExtension",
    "BotIdentity",
    "BotInfo",
    "BotKind",
    "BuilderModel",
    "Button",
    "ChannelType",
    "ChatMessage",
    "CommandInfo",
    "DeliveryReason",
    "DeliveryResult",
    "DeliveryVia",
    "EditMessageRequest",
    "Embed",
    "EmbedAuthor",
    "EmbedField",
    "EmbedFooter",
    "EventMessage",
    "EventsMode",
    "GalleryAdded",
    "GalleryEntry",
    "GalleryItem",
    "LiveGrant",
    "LiveRoom",
    "MediaUpload",
    "Message",
    "MessageAuthor",
    "MessageExtensions",
    "PingInfo",
    "Profile",
    "ProfileResult",
    "ProfileUpdate",
    "RequestModel",
    "ResponseModel",
    "SendMessageRequest",
    "TestDelivery",
    "Thread",
    "User",
    "WebhookFailure",
    "WebhookFailures",
    "WebhookHealth",
    "buttons_to_wire",
    "coerce_buttons",
    "convert_validation_error",
    "normalize_cover_animation",
    "parse_uuid",
]
