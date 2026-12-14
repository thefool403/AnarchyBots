"""Typed models for the Anarchy Bot API v1.

* Response models (:class:`ResponseModel`): lenient, immutable, forward compatible (unknown fields
  in ``.extras``).
* Builders / request bodies (:class:`Button`, :class:`Embed`, :class:`SendMessageRequest`,
  :class:`ProfileUpdate`...): strict, immutable, raise
  :class:`AnarchyBots.exceptions.ValidationError`.
"""

from __future__ import annotations

from AnarchyBots.models._base import (
    AnarchyModel,
    BuilderModel,
    RequestModel,
    ResponseModel,
    convert_validation_error,
)
from AnarchyBots.models._types import parse_uuid
from AnarchyBots.models.bot import BotIdentity, BotInfo, BotKind, EventsMode, WebhookHealth
from AnarchyBots.models.button import Button, buttons_to_wire, coerce_buttons
from AnarchyBots.models.command import CommandInfo
from AnarchyBots.models.embed import Embed, EmbedAuthor, EmbedField, EmbedFooter
from AnarchyBots.models.envelope import ApiEnvelope
from AnarchyBots.models.live import ChannelType, LiveGrant, LiveRoom
from AnarchyBots.models.media import MediaUpload
from AnarchyBots.models.message import (
    BotExtension,
    ChatMessage,
    EditMessageRequest,
    EventMessage,
    Message,
    MessageExtensions,
    SendMessageRequest,
)
from AnarchyBots.models.profile import (
    GalleryAdded,
    GalleryEntry,
    GalleryItem,
    Profile,
    ProfileResult,
    ProfileUpdate,
    normalize_cover_animation,
)
from AnarchyBots.models.thread import Thread
from AnarchyBots.models.user import MessageAuthor, User
from AnarchyBots.models.webhook import (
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
