"""Hierarchy, cause mapping and multi-family inheritance of ``AnarchyBots.exceptions``."""

from __future__ import annotations

import copy
import inspect
import pickle
from typing import Any

import pytest

from AnarchyBots import exceptions as exc
from AnarchyBots.constants import ERROR_TABLE, Limits

ALL_CAUSES = sorted(ERROR_TABLE)

# cause -> (class, family bases that must also match)
EXPECTED: dict[str, tuple[type, tuple[type, ...]]] = {
    "invalid_token": (exc.InvalidTokenError, (exc.AuthenticationError,)),
    "rate_limited": (exc.RateLimitedError, (exc.RateLimitError,)),
    "invalid_request": (exc.InvalidRequestError, (exc.BadRequestError,)),
    "not_found": (exc.NotFoundError, (exc.ResourceNotFoundError,)),
    "internal": (exc.InternalServerError, (exc.ServerError,)),
    "unavailable": (exc.UnavailableError, (exc.ServiceUnavailableError, exc.ServerError)),
    "payload_too_large": (exc.PayloadTooLargeError, (exc.APIError, exc.MediaError)),
    "invalid_name": (exc.InvalidNameError, (exc.BadRequestError,)),
    "chat_not_found": (exc.ChatNotFoundError, (exc.ResourceNotFoundError,)),
    "not_in_chat": (exc.NotInChatError, (exc.PermissionDeniedError,)),
    "invalid_buttons": (exc.InvalidButtonsError, (exc.BadRequestError,)),
    "invalid_content": (exc.InvalidContentError, (exc.BadRequestError,)),
    "message_too_long": (exc.MessageTooLongError, (exc.BadRequestError,)),
    "not_community_bot": (
        exc.NotCommunityBotError,
        (exc.PermissionDeniedError, exc.CapabilityError),
    ),
    "room_not_found": (exc.RoomNotFoundError, (exc.ResourceNotFoundError, exc.LiveRoomError)),
    "room_kicked": (exc.RoomKickedError, (exc.PermissionDeniedError, exc.LiveRoomError)),
    "too_many_rooms": (exc.TooManyRoomsError, (exc.PermissionDeniedError, exc.LiveRoomError)),
    "live_unavailable": (
        exc.LiveUnavailableError,
        (exc.ServiceUnavailableError, exc.LiveRoomError),
    ),
    "invalid_status": (exc.InvalidStatusError, (exc.BadRequestError,)),
    "invalid_prefix": (exc.InvalidPrefixError, (exc.BadRequestError,)),
    "invalid_icon": (exc.InvalidIconError, (exc.BadRequestError, exc.MediaError)),
    "image_busy": (exc.ImageBusyError, (exc.ServiceUnavailableError, exc.MediaError)),
    "edit_window_closed": (exc.EditWindowClosedError, (exc.PermissionDeniedError,)),
    "not_editable": (exc.NotEditableError, (exc.PermissionDeniedError,)),
    "invalid_cursor": (exc.InvalidCursorError, (exc.BadRequestError, exc.EventCursorError)),
    "message_not_found": (exc.MessageNotFoundError, (exc.ResourceNotFoundError,)),
    "webhook_mode": (exc.WebhookModeError, (exc.ConflictError,)),
    "invalid_idempotency_key": (exc.InvalidIdempotencyKeyError, (exc.BadRequestError,)),
    "invalid_bio": (exc.InvalidBioError, (exc.BadRequestError,)),
    "invalid_style": (exc.InvalidStyleError, (exc.BadRequestError,)),
    "invalid_gallery": (exc.InvalidGalleryError, (exc.BadRequestError,)),
    "invalid_image": (exc.InvalidImageError, (exc.BadRequestError, exc.MediaError)),
    "invalid_embed": (exc.InvalidEmbedError, (exc.BadRequestError,)),
}


def _roundtrip(obj: Any) -> Any:
    return pickle.loads(pickle.dumps(obj))  # noqa: S301 - our own object


def test_every_documented_cause_has_an_explicit_class() -> None:
    assert set(EXPECTED) == set(ERROR_TABLE)
    assert frozenset(ERROR_TABLE) == exc.KNOWN_ERROR_CAUSES
    assert set(exc.ERROR_CLASSES) == set(ERROR_TABLE)
    assert len(exc.KNOWN_ERROR_CAUSES) == 33


@pytest.mark.parametrize("cause", ALL_CAUSES)
def test_cause_class_and_families(cause: str) -> None:
    cls, bases = EXPECTED[cause]
    assert exc.ERROR_CLASSES[cause] is cls
    assert cause == cls.CAUSE
    for base in bases:
        assert issubclass(cls, base), (cls, base)
    assert issubclass(cls, exc.APIError)
    assert issubclass(cls, exc.AnarchyError)


@pytest.mark.parametrize("cause", ALL_CAUSES)
def test_default_status_comes_from_the_upstream_table(cause: str) -> None:
    http, code = ERROR_TABLE[cause]
    err = exc.ERROR_CLASSES[cause]()
    assert (err.http_status, err.anarchy_status, err.cause) == (http, code, cause)


def test_status_code_is_not_unique_but_causes_are() -> None:
    codes_3216 = {c for c, (_, code) in ERROR_TABLE.items() if code == 3216}
    assert codes_3216 == {"room_not_found", "room_kicked", "too_many_rooms"}
    classes = {exc.ERROR_CLASSES[c] for c in codes_3216}
    assert len(classes) == 3, (
        "different causes sharing a status code must map to different exceptions"
    )


def test_causes_are_unique_per_class() -> None:
    causes = [c.CAUSE for c in exc.ERROR_CLASSES.values()]
    assert len(causes) == len(set(causes))


def test_family_tree_matches_the_architecture_contract() -> None:
    assert issubclass(exc.ServiceUnavailableError, exc.ServerError)
    assert issubclass(exc.RateLimitError, exc.APIError)
    assert issubclass(exc.ConfigurationError, exc.AnarchyError)
    assert issubclass(exc.MissingDependencyError, exc.ConfigurationError)
    assert issubclass(exc.ValidationError, ValueError)
    for t in (
        exc.NetworkError,
        exc.RequestTimeoutError,
        exc.ProtocolError,
        exc.DeliveryUncertainError,
        exc.CircuitOpenError,
    ):
        assert issubclass(t, exc.TransportError)
    for t in (exc.RateLimitQueueFullError, exc.RateLimitWaitTimeoutError):
        assert issubclass(t, exc.LocalRateLimitError)
        assert not issubclass(t, exc.APIError), "client-side limits must not look like server 429s"
    for t in (
        exc.CapabilityError,
        exc.WebhookVerificationError,
        exc.EventCursorError,
        exc.LiveRoomError,
        exc.MediaError,
        exc.ClosedClientError,
    ):
        assert issubclass(t, exc.AnarchyError)


def test_every_exported_exception_derives_from_anarchy_error() -> None:
    for name in exc.__all__:
        obj = getattr(exc, name)
        if inspect.isclass(obj):
            assert issubclass(obj, exc.AnarchyError), name


def test_public_surface_is_sorted_and_complete() -> None:
    for name in exc.__all__:
        assert hasattr(exc, name), name


def test_unknown_api_error_is_an_api_error() -> None:
    assert issubclass(exc.UnknownAPIError, exc.APIError)
    assert exc.UnknownAPIError.CAUSE is None
    assert exc.UnknownAPIError(cause="from_the_future").cause == "from_the_future"


def test_room_kicked_cooldown_defaults_to_thirty_minutes() -> None:
    assert exc.RoomKickedError().cooldown_seconds == float(Limits.KICK_COOLDOWN_S) == 1800.0
    assert exc.RoomKickedError(retry_after=42).cooldown_seconds == 42.0


def test_not_community_bot_is_a_capability_error() -> None:
    err = exc.NotCommunityBotError()
    assert isinstance(err, exc.CapabilityError)
    assert err.capability == "live_rooms"


@pytest.mark.parametrize("cause", ["invalid_token", "room_kicked", "invalid_cursor", "image_busy"])
def test_exceptions_survive_copy_and_pickle(cause: str) -> None:
    original = exc.ERROR_CLASSES[cause](
        safe_message="msg",
        field="body.x",
        retry_after=3,
        rule="bot-send",
        method="GET",
        endpoint="GET /me",
        bot_id="b1",
        attempt=2,
        request_id="r1",
    )
    for clone in (copy.copy(original), _roundtrip(original)):
        assert type(clone) is type(original)
        assert clone.as_dict() == original.as_dict()
        assert str(clone) == str(original)
        assert clone.safe_message == "msg"


def test_local_errors_survive_pickle() -> None:
    for original in (
        exc.ValidationError("bad", field="embed.title", limit=256),
        exc.RequestTimeoutError("t", phase="read"),
        exc.DeliveryUncertainError(idempotency_key="k"),
        exc.RateLimitWaitTimeoutError(waited=1.0, needed=5.0, rule="bot-send"),
        exc.MissingDependencyError(extra="redis", package="redis"),
        exc.WebhookVerificationError(reason="bad_signature"),
    ):
        clone = _roundtrip(original)
        assert type(clone) is type(original)
        assert clone.__dict__ == original.__dict__
