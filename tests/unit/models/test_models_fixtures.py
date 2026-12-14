"""Parse every synthetic upstream fixture (``tests/fixtures``) with the matching model.

Responses are checked for lossless handling of what the models know and for forward compatibility
(nothing unexpected may end up in ``extras`` for documented fields). Request fixtures are checked
against the request models' ``to_wire()`` so the serialised body matches what upstream documents.
"""

from __future__ import annotations

# ruff: noqa: PT018  (compound asserts keep related checks together)
from collections.abc import Callable
from typing import Any

import pytest

from AnarchyBots.models import (
    ApiEnvelope,
    BotIdentity,
    ChatMessage,
    EditMessageRequest,
    LiveGrant,
    LiveRoom,
    MediaUpload,
    Message,
    ProfileResult,
    ProfileUpdate,
    SendMessageRequest,
    TestDelivery,
    Thread,
    WebhookFailures,
)

Loader = Callable[[str], Any]


def _response(fx: Loader, name: str) -> dict[str, Any]:
    body = fx(f"responses/{name}.json")["response"]["body"]
    assert isinstance(body, dict)
    return body


def _request_body(fx: Loader, name: str) -> Any:
    return fx(f"responses/{name}.json")["request"]["body"]


ENVELOPE_OPS = [
    "getMe",
    "getMe__community",
    "getMe__webhook_health",
    "patchMe",
    "patchMe__read_profile",
    "patchMe__clear_fields",
    "patchMe__reorder_gallery",
    "putMeIcon",
    "putMeCover",
    "postMeGallery",
    "postMedia",
    "getThread",
    "getEvents",
    "postEventsTest",
    "postEventsTest__queue",
    "getWebhookFailures",
    "getWebhookFailures__empty",
    "postMessage",
    "postMessage__embed",
    "postMessage__photo",
    "postMessage__reply",
    "postMessage__idempotent_replay",
    "getMessage",
    "getMessage__own",
    "patchMessage",
    "patchMessage__remove_selected_buttons",
    "getLiveRooms",
    "postLiveRoomJoin",
]


@pytest.mark.parametrize("name", ENVELOPE_OPS)
def test_every_success_response_has_a_parseable_envelope(fx: Loader, name: str) -> None:
    envelope = ApiEnvelope.model_validate(_response(fx, name))
    assert envelope.statuscode == 0
    assert envelope.timestamp is not None and envelope.timestamp.utcoffset().total_seconds() == 0  # type: ignore[union-attr]
    assert envelope.duration is not None and not envelope.is_error


@pytest.mark.parametrize("name", ["getMe", "getMe__community", "getMe__webhook_health"])
def test_get_me(fx: Loader, name: str) -> None:
    me = BotIdentity.model_validate(_response(fx, name))
    assert me.bot.kind in ("developer", "community") and me.bot.events_mode in (
        "polling",
        "webhook",
    )
    assert me.extras.keys() <= {"anarchy:statuscode", "anarchy:timestamp", "anarchy:duration"}
    assert me.bot.extras == {}
    assert all(isinstance(t, str) for t in me.thread_ids)
    assert {t.thread_id for t in me.threads} <= set(me.thread_ids)
    if name.endswith("webhook_health"):
        assert me.webhook is not None and me.webhook.paused and me.webhook.last_failure_reason
        assert me.bot.uses_webhook and me.bot.webhook_url


@pytest.mark.parametrize(
    "name",
    [
        "patchMe",
        "patchMe__read_profile",
        "patchMe__clear_fields",
        "patchMe__reorder_gallery",
        "putMeIcon",
        "putMeCover",
        "postMeGallery",
    ],
)
def test_profile_writes(fx: Loader, name: str) -> None:
    result = ProfileResult.model_validate(_response(fx, name))
    assert result.profile.extras == {} and result.bot.extras == {}
    assert result.added is not None if name == "postMeGallery" else result.added is None
    if result.added is not None:
        assert result.added.ref_id in result.profile.gallery_ref_ids()


def test_media_and_thread(fx: Loader) -> None:
    assert MediaUpload.model_validate(_response(fx, "postMedia")["media"]).url.startswith(
        "https://"
    )
    thread = Thread.model_validate(_response(fx, "getThread")["thread"])
    assert thread.thread_id == "48213" and thread.extras == {}


@pytest.mark.parametrize(
    "name",
    [
        "postMessage",
        "postMessage__embed",
        "postMessage__photo",
        "postMessage__reply",
        "postMessage__idempotent_replay",
        "patchMessage",
        "patchMessage__remove_selected_buttons",
    ],
)
def test_message_answers(fx: Loader, name: str) -> None:
    message = Message.model_validate(_response(fx, name)["message"])
    assert isinstance(message.message_id, str) and isinstance(message.thread_id, str)
    assert message.extensions is not None and message.extensions.bot is not None
    if name.endswith("embed"):
        assert message.embed is not None and message.embed.image is not None
    if name.endswith("photo"):
        assert message.is_photo and message.image_url
    if name.startswith("patch"):
        assert message.edited_time is not None or name.endswith("remove_selected_buttons")


@pytest.mark.parametrize("name", ["getMessage", "getMessage__own"])
def test_get_message(fx: Loader, name: str) -> None:
    message = ChatMessage.model_validate(_response(fx, name)["message"])
    assert message.own is name.endswith("own")
    assert message.author.uid


def test_events_test_and_failures(fx: Loader) -> None:
    for name in ("postEventsTest", "postEventsTest__queue"):
        result = TestDelivery.model_validate(_response(fx, name))
        assert result.event.type == "ping" and result.delivery.via in ("webhook", "queue")
    for name in ("getWebhookFailures", "getWebhookFailures__empty"):
        failures = WebhookFailures.model_validate(_response(fx, name))
        assert failures.extras.keys() <= {
            "anarchy:statuscode",
            "anarchy:timestamp",
            "anarchy:duration",
        }


def test_live(fx: Loader) -> None:
    rooms = [LiveRoom.model_validate(r) for r in _response(fx, "getLiveRooms")["roomList"]]
    assert rooms and all(r.channel_type in ("voice", "video") for r in rooms)
    grant = LiveGrant.model_validate(
        {k: v for k, v in _response(fx, "postLiveRoomJoin").items() if not k.startswith("anarchy:")}
    )
    assert grant.reveal_token() not in repr(grant)
    # The doc prints these answers without envelope too.
    bare = fx("responses/postLiveRoomJoin__bare.json")["response"]["body"]
    assert LiveGrant.model_validate(bare).identity.startswith("bot:")


# --------------------------------------------------------------------------- request fixtures
def test_send_message_requests_match_fixture_bodies(fx: Loader) -> None:
    for name in ("postMessage", "postMessage__embed", "postMessage__photo", "postMessage__reply"):
        body = _request_body(fx, name)
        request = SendMessageRequest.model_validate(_to_python_names(body))
        assert request.to_wire() == body, name


def test_edit_requests_match_fixture_bodies(fx: Loader) -> None:
    for name in ("patchMessage", "patchMessage__remove_selected_buttons"):
        body = _request_body(fx, name)
        request = EditMessageRequest.model_validate(
            {("remove_buttons" if k == "removeButtons" else k): v for k, v in body.items()}
        )
        assert request.to_wire() == body, name


def test_profile_requests_match_fixture_bodies(fx: Loader) -> None:
    for name in (
        "patchMe",
        "patchMe__read_profile",
        "patchMe__clear_fields",
        "patchMe__reorder_gallery",
    ):
        body = _request_body(fx, name)
        request = ProfileUpdate.model_validate(_profile_python_names(body))
        assert request.to_wire() == body, name


def _to_python_names(body: dict[str, Any]) -> dict[str, Any]:
    return {("reply_message_id" if k == "replyMessageId" else k): v for k, v in body.items()}


def _profile_python_names(body: dict[str, Any]) -> dict[str, Any]:
    names = {
        "commandPrefix": "command_prefix",
        "backgroundColor": "background_color",
        "accentColor": "accent_color",
        "coverAnimation": "cover_animation",
    }
    return {names.get(k, k): v for k, v in body.items()}
