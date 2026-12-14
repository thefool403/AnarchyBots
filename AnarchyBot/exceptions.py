"""Structured exception hierarchy of the Anarchy Bot SDK.

Branching rule: **branch on the stable ``anarchy:error`` cause** (``exc.cause`` or the exception
class), never on ``anarchy_status`` -- upstream reuses one status code for several causes
(``room_not_found``, ``room_kicked`` and ``too_many_rooms`` all carry 3216).

Every exception's ``str()``/``repr()`` is redacted: bot tokens, ``Authorization`` values, JWT
grants, webhook signatures and URL credentials never appear in messages, even if a caller
interpolates them by mistake.

Hierarchy (see ``docs/architecture.md`` §4.1)::

    AnarchyError
    ├─ ConfigurationError ── MissingDependencyError
    ├─ ValidationError (also ValueError)
    ├─ ClosedClientError
    ├─ TransportError ── NetworkError, RequestTimeoutError, ProtocolError,
    │                    DeliveryUncertainError, CircuitOpenError
    ├─ LocalRateLimitError ── RateLimitQueueFullError, RateLimitWaitTimeoutError
    ├─ APIError ── AuthenticationError, PermissionDeniedError, ResourceNotFoundError,
    │              BadRequestError, PayloadTooLargeError, ConflictError, RateLimitError,
    │              ServerError ── ServiceUnavailableError, UnknownAPIError
    │              (+ one subclass per documented cause)
    ├─ CapabilityError, WebhookVerificationError, EventCursorError, LiveRoomError, MediaError
"""

from __future__ import annotations

import math
from collections.abc import Mapping
from types import MappingProxyType
from typing import Any, ClassVar, Final

from AnarchyBot.constants import (
    ENVELOPE_ERROR,
    ENVELOPE_FIELD,
    ENVELOPE_MESSAGE,
    ENVELOPE_STATUSCODE,
    ERROR_TABLE,
    HEADER_IDEMPOTENT_REPLAYED,
    HEADER_RATE_LIMIT_RULE,
    HEADER_RETRY_AFTER,
    Limits,
)
from AnarchyBot.utils.redact import clip_redacted, redact_mapping, redact_text

__all__ = [
    "ERROR_CLASSES",
    "KNOWN_ERROR_CAUSES",
    "APIError",
    "AnarchyError",
    "AuthenticationError",
    "BadRequestError",
    "CapabilityError",
    "ChatNotFoundError",
    "CircuitOpenError",
    "ClosedClientError",
    "ConfigurationError",
    "ConflictError",
    "DeliveryUncertainError",
    "EditWindowClosedError",
    "EventCursorError",
    "ImageBusyError",
    "InternalServerError",
    "InvalidBioError",
    "InvalidButtonsError",
    "InvalidContentError",
    "InvalidCursorError",
    "InvalidEmbedError",
    "InvalidGalleryError",
    "InvalidIconError",
    "InvalidIdempotencyKeyError",
    "InvalidImageError",
    "InvalidNameError",
    "InvalidPrefixError",
    "InvalidRequestError",
    "InvalidStatusError",
    "InvalidStyleError",
    "InvalidTokenError",
    "LiveRoomError",
    "LiveUnavailableError",
    "LocalRateLimitError",
    "MediaError",
    "MessageNotFoundError",
    "MessageTooLongError",
    "MissingDependencyError",
    "NetworkError",
    "NotCommunityBotError",
    "NotEditableError",
    "NotFoundError",
    "NotInChatError",
    "PayloadTooLargeError",
    "PermissionDeniedError",
    "ProtocolError",
    "RateLimitError",
    "RateLimitQueueFullError",
    "RateLimitWaitTimeoutError",
    "RateLimitedError",
    "RequestTimeoutError",
    "ResourceNotFoundError",
    "RoomKickedError",
    "RoomNotFoundError",
    "ServerError",
    "ServiceUnavailableError",
    "TooManyRoomsError",
    "TransportError",
    "UnavailableError",
    "UnknownAPIError",
    "ValidationError",
    "WebhookModeError",
    "WebhookVerificationError",
    "error_from_response",
    "parse_retry_after",
]

_MAX_MESSAGE: Final = 500
_MAX_FIELD: Final = 200
_MAX_CAUSE: Final = 64
_MAX_PREVIEW: Final = 200
_MAX_BODY_STR: Final = 2048  # per string leaf kept in ``APIError.body`` (diagnostics only)


# =========================================================================== base
class AnarchyError(Exception):
    """Base class of every error raised by the SDK.

    ``message`` (and therefore ``str(exc)``) is always passed through secret redaction.
    """

    message: str
    bot_id: str | None

    def __init__(self, message: str = "", *, bot_id: str | None = None) -> None:
        self.message = redact_text(message) if message else ""
        self.bot_id = bot_id
        super().__init__(self.message)

    def __str__(self) -> str:
        return self.message

    def __repr__(self) -> str:
        return f"{type(self).__name__}({self.message!r})"


# =========================================================================== local errors
class ConfigurationError(AnarchyError):
    """Invalid or unsafe SDK configuration (bad token format, unapproved proxy, ...)."""


class MissingDependencyError(ConfigurationError):
    """An optional dependency is required for this feature but is not installed."""

    extra: str | None
    package: str | None

    def __init__(
        self,
        message: str = "",
        *,
        extra: str | None = None,
        package: str | None = None,
        bot_id: str | None = None,
    ) -> None:
        if not message:
            pkg = package or extra or "an optional dependency"
            message = f"{pkg!r} is required for this feature."
            if extra:
                message += f' Install it with: pip install "anarchy-bot-sdk[{extra}]"'
        super().__init__(message, bot_id=bot_id)
        self.extra = extra
        self.package = package


class ValidationError(AnarchyError, ValueError):
    """A value failed *local* (pre-flight) validation; no request was sent.

    ``field`` is a dotted path such as ``"embed.fields.2.value"``; ``limit`` is the violated bound,
    if any. The offending value itself is never stored."""

    field: str | None
    limit: int | float | str | None

    def __init__(
        self,
        message: str = "",
        *,
        field: str | None = None,
        limit: int | float | str | None = None,
        bot_id: str | None = None,
    ) -> None:
        if field and message:
            message = f"{field}: {message}"
        elif field:
            message = f"{field}: invalid value"
        super().__init__(message, bot_id=bot_id)
        self.field = field
        self.limit = limit


class ClosedClientError(AnarchyError):
    """The client (or one of its resources) was used after ``close()``/``aclose()``."""

    def __init__(
        self, message: str = "The client is closed.", *, bot_id: str | None = None
    ) -> None:
        super().__init__(message, bot_id=bot_id)


# =========================================================================== transport errors
class TransportError(AnarchyError):
    """The request could not be completed at the HTTP level (no valid API answer)."""

    method: str | None
    endpoint: str | None
    attempt: int | None
    request_id: str | None

    def __init__(
        self,
        message: str = "",
        *,
        method: str | None = None,
        endpoint: str | None = None,
        attempt: int | None = None,
        request_id: str | None = None,
        bot_id: str | None = None,
    ) -> None:
        super().__init__(message, bot_id=bot_id)
        self.method = method
        self.endpoint = endpoint
        self.attempt = attempt
        self.request_id = request_id


class NetworkError(TransportError):
    """DNS, TLS, connect, reset, proxy or pool failure. ``reason`` is a short stable tag."""

    reason: str | None

    def __init__(self, message: str = "", *, reason: str | None = None, **ctx: Any) -> None:
        super().__init__(message, **ctx)
        self.reason = reason


class RequestTimeoutError(TransportError):
    """A timeout elapsed. ``phase`` is one of ``connect|read|write|pool|total``."""

    phase: str | None

    def __init__(self, message: str = "", *, phase: str | None = None, **ctx: Any) -> None:
        super().__init__(message, **ctx)
        self.phase = phase


class ProtocolError(TransportError):
    """The server answered but not with a valid Anarchy response (bad JSON, content-type, size,
    redirect...).
    """

    http_status: int | None
    body_preview: str | None

    def __init__(
        self,
        message: str = "",
        *,
        http_status: int | None = None,
        body_preview: str | None = None,
        **ctx: Any,
    ) -> None:
        super().__init__(message, **ctx)
        self.http_status = http_status
        self.body_preview = clip_redacted(body_preview, _MAX_PREVIEW) if body_preview else None


class DeliveryUncertainError(TransportError):
    """The outcome of a state-changing request is unknown (it may or may not have been applied).

    Chain the original failure with ``raise ... from exc``. If ``idempotency_key`` is set, the
    *same* key may be reused to retry safely inside the server's 10-minute deduplication window."""

    idempotency_key: str | None

    def __init__(
        self,
        message: str = "",
        *,
        idempotency_key: str | None = None,
        **ctx: Any,
    ) -> None:
        if not message:
            message = "The outcome of this request is unknown: it may or may not have been applied."
        super().__init__(message, **ctx)
        self.idempotency_key = idempotency_key


class CircuitOpenError(TransportError):
    """The optional circuit breaker is open; the request was not sent. Chain the last failure as
    ``__cause__``.
    """

    retry_in: float | None

    def __init__(self, message: str = "", *, retry_in: float | None = None, **ctx: Any) -> None:
        if not message:
            message = "The circuit breaker is open: recent requests kept failing."
        super().__init__(message, **ctx)
        self.retry_in = retry_in


# =========================================================================== client-side rate
# limiting
class LocalRateLimitError(AnarchyError):
    """Raised by the *client-side* limiter (not by the server; see :class:`RateLimitError`)."""

    rule: str | None

    def __init__(
        self, message: str = "", *, rule: str | None = None, bot_id: str | None = None
    ) -> None:
        super().__init__(message, bot_id=bot_id)
        self.rule = rule


class RateLimitQueueFullError(LocalRateLimitError):
    """Too many callers are already waiting for quota."""


class RateLimitWaitTimeoutError(LocalRateLimitError):
    """Waiting for quota would exceed ``max_wait``. ``needed`` is the wait that would have been
    required.
    """

    waited: float | None
    needed: float | None

    def __init__(
        self,
        message: str = "",
        *,
        waited: float | None = None,
        needed: float | None = None,
        rule: str | None = None,
        bot_id: str | None = None,
    ) -> None:
        if not message:
            message = "Waiting for rate-limit quota would exceed the configured maximum wait."
        super().__init__(message, rule=rule, bot_id=bot_id)
        self.waited = waited
        self.needed = needed


# =========================================================================== feature-family errors
class CapabilityError(AnarchyError):
    """A feature is not available for this bot (e.g. live rooms need a community bot)."""

    capability: str | None = None


class WebhookVerificationError(AnarchyError):
    """A webhook delivery failed verification. ``reason`` is a stable short tag.

    Known tags (the webhook module may add more): ``missing_header``, ``bad_timestamp``,
    ``stale_timestamp``, ``future_timestamp``, ``bad_signature_format``, ``bad_signature``,
    ``body_too_large``, ``bad_body``, ``bot_mismatch``, ``replay``, ``no_secret``."""

    reason: str | None

    def __init__(
        self, message: str = "", *, reason: str | None = None, bot_id: str | None = None
    ) -> None:
        if not message:
            message = f"Webhook verification failed ({reason or 'unknown'})."
        super().__init__(message, bot_id=bot_id)
        self.reason = reason


class EventCursorError(AnarchyError):
    """The event cursor is unusable (invalid, ahead of the queue, not persistable)."""


class LiveRoomError(AnarchyError):
    """A live-room (community audio) operation failed."""


class MediaError(AnarchyError):
    """A media (image) operation failed validation locally or upstream."""


# =========================================================================== API errors
def parse_retry_after(value: Any) -> float | None:
    """Parse a ``Retry-After`` value in **seconds**; return ``None`` for anything unusable.

    Negative, NaN, infinite, boolean and non-numeric (including HTTP-date) values are ignored.
    """
    if value is None or isinstance(value, bool):
        return None
    try:
        seconds = float(value.strip()) if isinstance(value, str) else float(value)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(seconds) or seconds < 0:
        return None
    return seconds


class APIError(AnarchyError):
    """The server answered with an Anarchy error (or an API-level error inside an HTTP 2xx).

    Attributes:
        http_status: HTTP status of the response.
        anarchy_status: ``anarchy:statuscode`` (not unique per cause!).
        cause: stable ``anarchy:error`` string as received (lower case), or ``None`` if the body had
            none.
        safe_message: server ``anarchy:message`` (redacted, clipped).
        field: ``anarchy:field``, the path of an invalid field (never the value).
        retry_after: seconds from ``Retry-After``.
        rule: ``X-RateLimit-Rule`` of a 429.
        method: HTTP method of the request.
        endpoint: endpoint *template*, e.g. ``"POST /threads/:threadId/messages"``.
        bot_id: the bot the request belonged to (SDK-side correlation).
        attempt: the attempt number that failed (SDK-side correlation).
        request_id: SDK-side correlation id of the request.
        replayed: ``Idempotent-Replayed: true`` was set.
        body: redacted parsed JSON body (if it was an object).
    """

    CAUSE: ClassVar[str | None] = None

    http_status: int | None
    anarchy_status: int | None
    cause: str | None
    safe_message: str | None
    field: str | None
    retry_after: float | None
    rule: str | None
    method: str | None
    endpoint: str | None
    attempt: int | None
    request_id: str | None
    replayed: bool
    body: dict[str, Any] | None

    def __init__(
        self,
        message: str = "",
        *,
        http_status: int | None = None,
        anarchy_status: int | None = None,
        cause: str | None = None,
        safe_message: str | None = None,
        field: str | None = None,
        retry_after: float | None = None,
        rule: str | None = None,
        method: str | None = None,
        endpoint: str | None = None,
        bot_id: str | None = None,
        attempt: int | None = None,
        request_id: str | None = None,
        replayed: bool = False,
        body: Mapping[str, Any] | None = None,
    ) -> None:
        resolved_cause = cause if cause is not None else type(self).CAUSE
        table = ERROR_TABLE.get(resolved_cause) if resolved_cause else None
        if http_status is None and table is not None:
            http_status = table[0]
        if anarchy_status is None and table is not None:
            anarchy_status = table[1]
        safe = clip_redacted(safe_message, _MAX_MESSAGE) if safe_message else None
        if not message:
            message = self._compose(
                cause=resolved_cause,
                http_status=http_status,
                safe_message=safe,
                field=field,
                method=method,
                endpoint=endpoint,
            )
        super().__init__(message, bot_id=bot_id)
        self.http_status = http_status
        self.anarchy_status = anarchy_status
        self.cause = resolved_cause
        self.safe_message = safe
        self.field = clip_redacted(field, _MAX_FIELD) if field else None
        self.retry_after = parse_retry_after(retry_after)
        self.rule = clip_redacted(rule, _MAX_CAUSE) if rule else None
        self.method = method
        self.endpoint = endpoint
        self.attempt = attempt
        self.request_id = request_id
        self.replayed = bool(replayed)
        self.body = (
            redact_mapping(dict(body), max_str=_MAX_BODY_STR) if isinstance(body, Mapping) else None
        )

    @staticmethod
    def _compose(
        *,
        cause: str | None,
        http_status: int | None,
        safe_message: str | None,
        field: str | None,
        method: str | None,
        endpoint: str | None,
    ) -> str:
        head = cause or "api_error"
        if http_status is not None:
            head += f" (HTTP {http_status})"
        parts = [head]
        if safe_message:
            parts.append(safe_message)
        text = ": ".join(parts)
        if field:
            text += f" [field: {field}]"
        if endpoint:
            text += (
                f" [{method + ' ' if method and not endpoint.startswith(method) else ''}{endpoint}]"
            )
        return text

    def as_dict(self) -> dict[str, Any]:
        """A flat, secret-free dict of the diagnostic attributes (for structured logs)."""
        return {
            "error_type": type(self).__name__,
            "cause": self.cause,
            "http_status": self.http_status,
            "anarchy_status": self.anarchy_status,
            "field": self.field,
            "retry_after": self.retry_after,
            "rule": self.rule,
            "method": self.method,
            "endpoint": self.endpoint,
            "bot_id": self.bot_id,
            "attempt": self.attempt,
            "request_id": self.request_id,
            "replayed": self.replayed,
        }

    def __repr__(self) -> str:
        return (
            f"{type(self).__name__}(cause={self.cause!r}, http_status={self.http_status!r}, "
            f"message={self.message!r})"
        )


# ----- family bases (no CAUSE of their own) ---------------------------------
class AuthenticationError(APIError):
    """HTTP 401: the token was rejected. Never retried automatically."""


class PermissionDeniedError(APIError):
    """HTTP 403: authenticated but not allowed."""


class ResourceNotFoundError(APIError):
    """HTTP 404: unknown route, chat, message or room."""


class BadRequestError(APIError):
    """HTTP 400: the request is malformed; ``field`` names the offending field."""


class ConflictError(APIError):
    """HTTP 409."""


class ServerError(APIError):
    """HTTP 5xx."""


class ServiceUnavailableError(ServerError):
    """HTTP 503: the service is restarting or a dependency is busy; honour ``retry_after``."""


class RateLimitError(APIError):
    """HTTP 429 (server-side limit). ``retry_after`` and ``rule`` say how long and which rule."""


class PayloadTooLargeError(APIError, MediaError):
    """HTTP 413 ``payload_too_large``: an image above 512 KB (or body above 1 MB)."""

    CAUSE = "payload_too_large"


# ----- one subclass per documented cause ------------------------------------
class InvalidTokenError(AuthenticationError):
    """``invalid_token``: wrong or rotated token, or the token of a deleted/banned bot."""

    CAUSE = "invalid_token"


class RateLimitedError(RateLimitError):
    """``rate_limited`` (anarchy:statuscode 2105)."""

    CAUSE = "rate_limited"


class InvalidRequestError(BadRequestError):
    """``invalid_request``."""

    CAUSE = "invalid_request"


class NotFoundError(ResourceNotFoundError):
    """``not_found``: no such route."""

    CAUSE = "not_found"


class InternalServerError(ServerError):
    """``internal``: HTTP 500."""

    CAUSE = "internal"


class UnavailableError(ServiceUnavailableError):
    """``unavailable``: the service is restarting; retry after ``Retry-After``."""

    CAUSE = "unavailable"


class InvalidNameError(BadRequestError):
    """``invalid_name``."""

    CAUSE = "invalid_name"


class ChatNotFoundError(ResourceNotFoundError):
    """``chat_not_found``."""

    CAUSE = "chat_not_found"


class NotInChatError(PermissionDeniedError):
    """``not_in_chat``: the bot is not in this chat (or, for community bots, not in the room)."""

    CAUSE = "not_in_chat"


class InvalidButtonsError(BadRequestError):
    """``invalid_buttons``."""

    CAUSE = "invalid_buttons"


class InvalidContentError(BadRequestError):
    """``invalid_content``: text must have 1-2000 characters (or image/embed must be provided)."""

    CAUSE = "invalid_content"


class MessageTooLongError(BadRequestError):
    """``message_too_long``."""

    CAUSE = "message_too_long"


class NotCommunityBotError(PermissionDeniedError, CapabilityError):
    """``not_community_bot``: only community bots can use live rooms."""

    CAUSE = "not_community_bot"
    capability = "live_rooms"


class RoomNotFoundError(ResourceNotFoundError, LiveRoomError):
    """``room_not_found``."""

    CAUSE = "room_not_found"


class RoomKickedError(PermissionDeniedError, LiveRoomError):
    """``room_kicked``: the host removed the bot; it cannot return for 30 minutes."""

    CAUSE = "room_kicked"

    @property
    def cooldown_seconds(self) -> float:
        """Seconds to wait before rejoining: the server's ``Retry-After`` if present, else the
        documented 30 min.
        """
        return self.retry_after if self.retry_after is not None else float(Limits.KICK_COOLDOWN_S)


class TooManyRoomsError(PermissionDeniedError, LiveRoomError):
    """``too_many_rooms``: up to 3 rooms at a time."""

    CAUSE = "too_many_rooms"


class LiveUnavailableError(ServiceUnavailableError, LiveRoomError):
    """``live_unavailable``."""

    CAUSE = "live_unavailable"


class InvalidStatusError(BadRequestError):
    """``invalid_status``."""

    CAUSE = "invalid_status"


class InvalidPrefixError(BadRequestError):
    """``invalid_prefix``."""

    CAUSE = "invalid_prefix"


class InvalidIconError(BadRequestError, MediaError):
    """``invalid_icon``."""

    CAUSE = "invalid_icon"


class ImageBusyError(ServiceUnavailableError, MediaError):
    """``image_busy``: image processing is busy; retry in a few seconds."""

    CAUSE = "image_busy"


class EditWindowClosedError(PermissionDeniedError):
    """``edit_window_closed``: text can only be edited within 15 minutes (removing buttons still
    works).
    """

    CAUSE = "edit_window_closed"


class NotEditableError(PermissionDeniedError):
    """``not_editable``: only plain text messages can be edited."""

    CAUSE = "not_editable"


class InvalidCursorError(BadRequestError, EventCursorError):
    """``invalid_cursor``: ``after`` is ahead of the newest event; call again without ``after``."""

    CAUSE = "invalid_cursor"


class MessageNotFoundError(ResourceNotFoundError):
    """``message_not_found``."""

    CAUSE = "message_not_found"


class WebhookModeError(ConflictError):
    """``webhook_mode`` (HTTP 409): the bot receives events by webhook; polling is refused. Do not
    retry.
    """

    CAUSE = "webhook_mode"


class InvalidIdempotencyKeyError(BadRequestError):
    """``invalid_idempotency_key``."""

    CAUSE = "invalid_idempotency_key"


class InvalidBioError(BadRequestError):
    """``invalid_bio``."""

    CAUSE = "invalid_bio"


class InvalidStyleError(BadRequestError):
    """``invalid_style``: invalid color or cover animation."""

    CAUSE = "invalid_style"


class InvalidGalleryError(BadRequestError):
    """``invalid_gallery``."""

    CAUSE = "invalid_gallery"


class InvalidImageError(BadRequestError, MediaError):
    """``invalid_image``: not a PNG/JPEG/WebP/GIF up to 512 KB, or a URL that is not hosted by
    Anarchy.
    """

    CAUSE = "invalid_image"


class InvalidEmbedError(BadRequestError):
    """``invalid_embed``."""

    CAUSE = "invalid_embed"


# ----- fallback for causes this SDK version does not know -------------------
class UnknownAPIError(APIError):
    """An ``anarchy:error`` cause unknown to this SDK version (the API only grows). ``cause`` keeps
    the string.
    """


class _UnknownBadRequestError(UnknownAPIError, BadRequestError):
    """Unknown cause on HTTP 400 (still a :class:`BadRequestError`)."""


class _UnknownAuthenticationError(UnknownAPIError, AuthenticationError):
    """Unknown cause on HTTP 401."""


class _UnknownPermissionDeniedError(UnknownAPIError, PermissionDeniedError):
    """Unknown cause on HTTP 403."""


class _UnknownNotFoundError(UnknownAPIError, ResourceNotFoundError):
    """Unknown cause on HTTP 404."""


class _UnknownConflictError(UnknownAPIError, ConflictError):
    """Unknown cause on HTTP 409."""


class _UnknownPayloadTooLargeError(UnknownAPIError, PayloadTooLargeError):
    """Unknown cause on HTTP 413."""


class _UnknownRateLimitError(UnknownAPIError, RateLimitError):
    """Unknown cause on HTTP 429."""


class _UnknownServerError(UnknownAPIError, ServerError):
    """Unknown cause on HTTP 5xx."""


class _UnknownServiceUnavailableError(UnknownAPIError, ServiceUnavailableError):
    """Unknown cause on HTTP 503."""


_UNKNOWN_BY_STATUS: Final[Mapping[int, type[UnknownAPIError]]] = MappingProxyType(
    {
        400: _UnknownBadRequestError,
        401: _UnknownAuthenticationError,
        403: _UnknownPermissionDeniedError,
        404: _UnknownNotFoundError,
        409: _UnknownConflictError,
        413: _UnknownPayloadTooLargeError,
        429: _UnknownRateLimitError,
        503: _UnknownServiceUnavailableError,
    }
)


def _unknown_class_for(http_status: int | None) -> type[UnknownAPIError]:
    """Pick the most useful :class:`UnknownAPIError` flavour from the HTTP status.

    An unknown 429 cause is still a :class:`RateLimitError`, an unknown 5xx a :class:`ServerError`,
    and so on, so ``except RateLimitError`` keeps working when upstream adds a new cause."""
    if http_status is None:
        return UnknownAPIError
    known = _UNKNOWN_BY_STATUS.get(http_status)
    if known is not None:
        return known
    if 500 <= http_status <= 599:
        return _UnknownServerError
    return UnknownAPIError


def _index_by_cause(classes: tuple[type[APIError], ...]) -> Mapping[str, type[APIError]]:
    index: dict[str, type[APIError]] = {}
    for cls in classes:
        cause = cls.CAUSE
        if cause is None:  # pragma: no cover - guards future edits of this module
            raise TypeError(f"{cls.__name__} has no CAUSE")
        index[cause] = cls
    return MappingProxyType(index)


ERROR_CLASSES: Final[Mapping[str, type[APIError]]] = _index_by_cause(
    (
        InvalidTokenError,
        RateLimitedError,
        InvalidRequestError,
        NotFoundError,
        InternalServerError,
        UnavailableError,
        PayloadTooLargeError,
        InvalidNameError,
        ChatNotFoundError,
        NotInChatError,
        InvalidButtonsError,
        InvalidContentError,
        MessageTooLongError,
        NotCommunityBotError,
        RoomNotFoundError,
        RoomKickedError,
        TooManyRoomsError,
        LiveUnavailableError,
        InvalidStatusError,
        InvalidPrefixError,
        InvalidIconError,
        ImageBusyError,
        EditWindowClosedError,
        NotEditableError,
        InvalidCursorError,
        MessageNotFoundError,
        WebhookModeError,
        InvalidIdempotencyKeyError,
        InvalidBioError,
        InvalidStyleError,
        InvalidGalleryError,
        InvalidImageError,
        InvalidEmbedError,
    )
)
"""Documented cause -> exception class."""

KNOWN_ERROR_CAUSES: Final[frozenset[str]] = frozenset(ERROR_CLASSES)
"""Every cause documented upstream (as of the 2026-11-29 changelog)."""


# =========================================================================== factory
def _header(headers: Any, name: str) -> str | None:
    """Case-insensitive header lookup that works for ``httpx.Headers`` and plain mappings."""
    if not headers:
        return None
    try:
        value = headers.get(name)
    except Exception:
        value = None
    if value is not None:
        return str(value)
    lowered = name.lower()
    try:
        for key, val in headers.items():
            if str(key).lower() == lowered:
                return str(val)
    except Exception:
        return None
    return None


def error_from_response(
    *,
    http_status: int,
    body: Mapping[str, Any] | None,
    headers: Mapping[str, Any] | None = None,
    method: str | None = None,
    endpoint: str | None = None,
    bot_id: str | None = None,
    attempt: int | None = None,
    request_id: str | None = None,
) -> APIError:
    """Build the right :class:`APIError` subclass from an HTTP response.

    The class is chosen by the stable ``anarchy:error`` cause. An unknown or missing cause yields an
    :class:`UnknownAPIError` flavour that still inherits the family of the HTTP status
    (e.g. an unknown 429 is also a :class:`RateLimitError`). ``body`` may be ``None`` or any
    mapping; ``Retry-After``, ``X-RateLimit-Rule`` and ``Idempotent-Replayed`` are read from
    ``headers``."""
    data: Mapping[str, Any] = body if isinstance(body, Mapping) else {}

    raw_cause = data.get(ENVELOPE_ERROR)
    cause: str | None = None
    if isinstance(raw_cause, str) and raw_cause.strip():
        cause = clip_redacted(raw_cause.strip().lower(), _MAX_CAUSE)

    raw_status = data.get(ENVELOPE_STATUSCODE)
    anarchy_status = (
        raw_status if isinstance(raw_status, int) and not isinstance(raw_status, bool) else None
    )

    raw_message = data.get(ENVELOPE_MESSAGE)
    safe_message = raw_message if isinstance(raw_message, str) else None
    raw_field = data.get(ENVELOPE_FIELD)
    field = raw_field if isinstance(raw_field, str) else None

    cls: type[APIError] | None = ERROR_CLASSES.get(cause) if cause else None
    if cls is None:
        cls = _unknown_class_for(http_status)

    replayed_header = _header(headers, HEADER_IDEMPOTENT_REPLAYED)
    return cls(
        http_status=http_status,
        anarchy_status=anarchy_status,
        cause=cause,
        safe_message=safe_message,
        field=field,
        retry_after=parse_retry_after(_header(headers, HEADER_RETRY_AFTER)),
        rule=_header(headers, HEADER_RATE_LIMIT_RULE),
        method=method,
        endpoint=endpoint,
        bot_id=bot_id,
        attempt=attempt,
        request_id=request_id,
        replayed=bool(replayed_header and replayed_header.strip().lower() == "true"),
        body=data if isinstance(body, Mapping) else None,
    )
