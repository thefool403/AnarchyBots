"""Messages, media safety, idempotency, edit-window fallback, threads, webhooks and live guards (both clients)."""

from __future__ import annotations

import copy
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pytest
from rest_harness import ME_BODY, Script

from AnarchyBots import Button, Embed
from AnarchyBots.exceptions import (
    CapabilityError,
    ClosedClientError,
    EditWindowClosedError,
    MessageNotFoundError,
    NotCommunityBotError,
    ProtocolError,
    ValidationError,
)
from AnarchyBots.media import MediaCache, UntrustedMediaUrlError
from AnarchyBots.models import MediaUpload
from AnarchyBots.resources.results import EditResult

if TYPE_CHECKING:
    from collections.abc import Callable

    from rest_harness import Api

PNG = (Path(__file__).parents[2] / "fixtures" / "images" / "tiny.png").read_bytes()
MEDIA_URL = "https://media.example.test/media/Qx7b2r1-640-480v2_00.webp"
STORED = {
    "message": {
        "messageId": "90211",
        "threadId": "48213",
        "uid": "b0715e2c-8a3f-4c6d-9e1b-2a3c4d5e6f70",
        "type": 0,
        "content": "hi",
        "createdTime": "2026-11-11T12:00:00.000Z",
        "mediaValue": None,
        "mediaType": 0,
        "extensions": {"bot": {"id": "6f1c2b9e-3d4a-4e5f-8a7b-1c2d3e4f5a6b", "buttons": []}},
    }
}


def community_me() -> dict[str, Any]:
    body = copy.deepcopy(ME_BODY)
    body["bot"]["kind"] = "community"
    return body


# ----------------------------------------------------------------------------------------- sending
async def test_one_idempotency_key_per_logical_send_is_reused_by_every_retry(
    api: Api, script: Script
) -> None:
    script.push_error("unavailable", 503, headers={"Retry-After": "1"})
    script.push_error("unavailable", 503, headers={"Retry-After": "1"})
    script.push(STORED)
    sent = await api("messages.send", "48213", "hi", buttons=[("a", "Yes")])
    assert len(script.requests) == 3
    keys = {r.headers["idempotency-key"] for r in script.requests}
    assert len(keys) == 1
    assert {r.content for r in script.requests} == {
        script.requests[0].content
    }  # byte-identical body
    assert sent.idempotency_key == keys.pop()
    assert sent.replayed is False


async def test_two_logical_sends_get_two_different_keys(api: Api, script: Script) -> None:
    script.push(STORED, times=2)
    await api("messages.send", "48213", "same text")
    await api("messages.send", "48213", "same text")
    assert (
        script.requests[0].headers["idempotency-key"]
        != script.requests[1].headers["idempotency-key"]
    )


async def test_caller_supplied_key_is_validated_and_used(api: Api, script: Script) -> None:
    with pytest.raises(ValidationError):
        await api("messages.send", "48213", "hi", idempotency_key="bad key!")
    assert script.requests == []
    script.push(STORED)
    await api("messages.send", "48213", "hi", idempotency_key="order-42")
    assert script.last.headers["idempotency-key"] == "order-42"


async def test_integer_ids_are_accepted_but_unsafe_ids_never_reach_the_network(
    api: Api, script: Script
) -> None:
    script.push(STORED)
    await api("messages.send", 48213, "hi", reply_to=90210)
    assert Script.path(script.last) == "/threads/48213/messages"
    assert Script.json_body(script.last)["replyMessageId"] == "90210"
    for bad in ("../x", "48213/messages", "", "4 8", "١٢٣", True, 1.5):
        with pytest.raises(ValidationError):
            await api("messages.send", bad, "hi")
    assert len(script.requests) == 1


async def test_local_limits_fail_before_any_request(api: Api, script: Script) -> None:
    with pytest.raises(ValidationError):
        await api("messages.send", "48213", "x" * 2001)
    with pytest.raises(ValidationError):
        await api("messages.send", "48213", "hi", buttons=[("a", "A")] * 6)
    with pytest.raises(ValidationError):
        await api("messages.send", "48213")  # nothing to send
    with pytest.raises(ValidationError):
        await api("messages.send", "48213", "hi", image=MEDIA_URL)  # a photo goes alone
    assert script.requests == []


async def test_reply_and_embed_helpers(api: Api, script: Script) -> None:
    script.push(STORED, times=2)
    await api(
        "messages.reply", "48213", "90210", "pong", buttons=[Button(id="again", label="Again")]
    )
    body = Script.json_body(script.last)
    assert body == {
        "content": "pong",
        "buttons": [{"id": "again", "label": "Again"}],
        "replyMessageId": "90210",
    }
    await api("messages.send_embed", "48213", Embed(title="Card").add_field("Queue", "3 tracks"))
    assert Script.json_body(script.last)["embed"]["fields"] == [
        {"name": "Queue", "value": "3 tracks"}
    ]


# ----------------------------------------------------------------------------------------- images
async def test_external_image_urls_are_refused_before_sending(api: Api, script: Script) -> None:
    with pytest.raises(UntrustedMediaUrlError):
        await api("messages.send", "48213", image="https://evil.example.test/steal.png")
    with pytest.raises(UntrustedMediaUrlError):
        await api(
            "messages.send",
            "48213",
            embed=Embed(title="x", image="https://evil.example.test/a.png"),
        )
    assert script.requests == []
    api.client.media.trust_url(
        "https://evil.example.test/mine.png"
    )  # explicit application decision
    script.push(STORED)
    await api("messages.send", "48213", image="https://evil.example.test/mine.png")
    assert Script.json_body(script.last) == {"image": "https://evil.example.test/mine.png"}


async def test_upload_registers_the_url_and_send_photo_reuses_a_known_upload(
    api: Api, script: Script
) -> None:
    script.push({"media": {"url": MEDIA_URL}})
    upload = await api("media.upload", PNG)
    assert isinstance(upload, MediaUpload)
    assert api.client.media.is_trusted(MEDIA_URL)
    script.push(STORED)
    await api("messages.send_photo", "48213", upload)
    assert Script.json_body(script.last) == {"image": MEDIA_URL}
    assert len(script.requests) == 2


async def test_send_photo_from_bytes_uploads_first_and_sends_second(
    api: Api, script: Script
) -> None:
    script.push({"media": {"url": MEDIA_URL}})
    script.push(STORED)
    await api("messages.send_photo", "48213", PNG, reply_to="90210")
    assert [Script.path(r) for r in script.requests] == ["/media", "/threads/48213/messages"]
    assert script.requests[0].content == PNG
    assert Script.json_body(script.last) == {"image": MEDIA_URL, "replyMessageId": "90210"}


async def test_send_photo_accepts_a_trusted_url_string(api: Api, script: Script) -> None:
    api.client.media.trust_url(MEDIA_URL)
    script.push(STORED)
    await api("messages.send_photo", "48213", MEDIA_URL)
    assert len(script.requests) == 1


async def test_media_cache_skips_a_second_upload_of_identical_bytes(
    make_api: Callable[..., Api], script: Script
) -> None:
    api = make_api(media_cache=True)
    try:
        script.push({"media": {"url": MEDIA_URL}})
        first = await api("media.upload", PNG)
        second = await api("media.upload", PNG)
        assert first.url == second.url == MEDIA_URL
        assert len(script.requests) == 1
        assert isinstance(api.client.media.cache, MediaCache)
        api.client.media.cache.clear()
        script.push({"media": {"url": MEDIA_URL}})
        await api("media.upload", PNG)
        assert len(script.requests) == 2
        script.push({"media": {"url": MEDIA_URL}})
        await api("media.upload", PNG, use_cache=False)
        assert len(script.requests) == 3
    finally:
        await api.aclose()


async def test_media_cache_is_off_by_default(api: Api) -> None:
    assert api.client.media.cache is None


@pytest.mark.parametrize(
    ("source", "error"),
    [
        (b"not an image", "UnsupportedMediaTypeError"),
        (PNG + b"\x00" * (513 * 1024), "MediaTooLargeError"),
        ("https://example.test/a.png", "MediaSourceError"),
        ("file:///etc/passwd", "MediaSourceError"),
    ],
)
async def test_bad_image_sources_are_rejected_locally(
    source: Any, error: str, api: Api, script: Script
) -> None:
    from AnarchyBots import media as media_pkg

    with pytest.raises(getattr(media_pkg, error)):
        await api("media.upload", source)
    with pytest.raises(getattr(media_pkg, error)):
        await api("profile.set_icon", source)
    assert script.requests == []


async def test_upload_from_path_and_binary_stream(api: Api, script: Script, tmp_path: Path) -> None:
    path = tmp_path / "pic.png"
    path.write_bytes(PNG)
    script.push({"media": {"url": MEDIA_URL}}, times=2)
    await api("media.upload", path)
    await api("media.upload", str(path))
    with path.open("rb") as stream:
        script.push({"media": {"url": MEDIA_URL}})
        await api("media.upload", stream)
    assert all(r.content == PNG for r in script.requests)


async def test_octet_stream_upload_mode(make_api: Callable[..., Api], script: Script) -> None:
    api = make_api(upload_content_type="octet-stream")
    try:
        script.push({"media": {"url": MEDIA_URL}})
        await api("media.upload", PNG)
        assert script.last.headers["content-type"] == "application/octet-stream"
    finally:
        await api.aclose()


async def test_default_upload_content_type_is_the_sniffed_mime(api: Api, script: Script) -> None:
    script.push({"media": {"url": MEDIA_URL}})
    await api("media.upload", PNG)
    assert script.last.headers["content-type"] == "image/png"


# ----------------------------------------------------------------------------------------- editing
async def test_edit_requires_something_to_change(api: Api, script: Script) -> None:
    with pytest.raises(ValidationError):
        await api("messages.edit", "48213", "90211")
    with pytest.raises(ValidationError):
        await api("messages.edit", "48213", "90211", remove_buttons=False)
    with pytest.raises(ValidationError):
        await api("messages.edit", "48213", "90211", remove_buttons="a")
    assert script.requests == []


async def test_edit_text_or_remove_buttons_happy_path(api: Api, script: Script) -> None:
    script.push(STORED)
    result = await api("messages.edit_text_or_remove_buttons", "48213", "90211", "closed")
    assert isinstance(result, EditResult)
    assert (result.text_edited, result.edit_window_closed, result.buttons_removed) == (
        True,
        False,
        True,
    )
    assert Script.json_body(script.last) == {"content": "closed", "removeButtons": True}


async def test_edit_window_closed_still_removes_the_buttons(api: Api, script: Script) -> None:
    script.push_error("edit_window_closed", 403)
    script.push(STORED)
    result = await api("messages.edit_text_or_remove_buttons", "48213", "90211", "too late")
    assert (result.text_edited, result.edit_window_closed, result.buttons_removed) == (
        False,
        True,
        True,
    )
    assert [Script.json_body(r) for r in script.requests] == [
        {"content": "too late", "removeButtons": True},
        {"removeButtons": True},
    ]


async def test_edit_window_closed_without_button_removal_propagates(
    api: Api, script: Script
) -> None:
    script.push_error("edit_window_closed", 403)
    with pytest.raises(EditWindowClosedError):
        await api(
            "messages.edit_text_or_remove_buttons", "48213", "90211", "x", remove_buttons=False
        )
    assert len(script.requests) == 1


async def test_remove_selected_buttons_helper(api: Api, script: Script) -> None:
    script.push(STORED, times=2)
    await api("messages.remove_buttons", "48213", "90211")
    assert Script.json_body(script.last) == {"removeButtons": True}
    await api("messages.remove_buttons", "48213", "90211", ["a", "b"])
    assert Script.json_body(script.last) == {"removeButtons": ["a", "b"]}


async def test_delete_semantics(api: Api, script: Script) -> None:
    script.push({})
    assert await api("messages.delete", "48213", "90211") is True
    script.push_error("message_not_found", 404)
    assert await api("messages.delete", "48213", "90211", missing_ok=True) is False
    script.push_error("message_not_found", 404)
    with pytest.raises(MessageNotFoundError):
        await api("messages.delete", "48213", "90211")


async def test_get_message_of_someone_else(api: Api, script: Script) -> None:
    script.push(
        {
            "message": {
                "messageId": "90210",
                "content": "!play lofi",
                "createdTime": "2026-11-11T12:00:00.000Z",
                "mentions": [],
                "author": {
                    "uid": "0a1b2c3d-4e5f-4a6b-8c7d-9e0f1a2b3c4d",
                    "nickname": "Ana",
                    "role": 101,
                    "level": 7,
                },
                "own": False,
            }
        }
    )
    message = await api("messages.get", "48213", "90210")
    assert message.own is False
    assert message.author.role == 101


async def test_malformed_answers_are_protocol_errors_without_values(
    api: Api, script: Script
) -> None:
    script.push({"message": {"threadId": "48213", "content": "secret chat text"}})  # no messageId
    with pytest.raises(ProtocolError) as caught:
        await api("messages.send", "48213", "hi")
    assert "secret chat text" not in str(caught.value)
    assert "message_id" in str(caught.value) or "messageId" in str(caught.value)
    script.push({"nothing": 1})
    with pytest.raises(ProtocolError, match="no 'message' object"):
        await api("messages.get", "48213", "90210")


# ----------------------------------------------------------------------------------------- threads
async def test_threads_get_and_cached_list(api: Api, script: Script) -> None:
    script.push(
        {
            "thread": {
                "threadId": "48213",
                "ndcId": 12,
                "title": "General",
                "icon": None,
                "addedTime": None,
            }
        }
    )
    thread = await api("threads.get", "48213")
    assert thread.title == "General"
    assert thread.added_time is None

    script.push(ME_BODY, times=2)
    first = await api("threads.list")  # nothing cached: GET /me
    second = await api("threads.list")  # cached: no request
    assert [t.thread_id for t in first] == [t.thread_id for t in second] == ["48213"]
    assert len(script.requests) == 2  # thread + one /me
    await api("threads.list", refresh=True)
    assert len(script.requests) == 3


# ----------------------------------------------------------------------------------------- webhooks
async def test_webhook_failures_validation_and_test_and_health(api: Api, script: Script) -> None:
    for bad in (0, 51, True, "5"):
        with pytest.raises(ValidationError):
            await api("webhooks.failures", bad)
    script.push({"webhookUrl": None, "failureList": []})
    failures = await api("webhooks.failures", 50)
    assert failures.failures == ()
    assert dict(script.last.url.params) == {"limit": "50"}

    body = copy.deepcopy(ME_BODY)
    body["webhook"] = {
        "lastSuccessTime": None,
        "lastFailureTime": "2026-11-11T12:00:00.000Z",
        "lastFailureReason": "http_error",
        "failureStreak": 3,
        "paused": False,
    }
    script.push(body)
    health = await api("webhooks.health")
    assert health is not None
    assert health.failure_streak == 3
    assert (await api("webhooks.health")).failure_streak == 3  # cached
    assert len(script.requests) == 2
    script.push(ME_BODY)
    assert await api("webhooks.health", refresh=True) is None


# ----------------------------------------------------------------------------------------- live
async def test_developer_bot_is_refused_before_spending_a_request(api: Api, script: Script) -> None:
    script.push(ME_BODY)  # kind = developer
    await api("me")
    for dotted, args in (("live.join", ("48213",)), ("live.leave", ("48213",))):
        with pytest.raises(CapabilityError) as caught:
            await api(dotted, *args)
        assert caught.value.capability == "live_rooms"
    assert len(script.requests) == 1  # only GET /me


async def test_unknown_identity_lets_the_server_decide(api: Api, script: Script) -> None:
    script.push_error("not_community_bot", 403)
    with pytest.raises(NotCommunityBotError):
        await api("live.join", "48213")
    assert len(script.requests) == 1


async def test_community_bot_rooms_join_leave(api: Api, script: Script) -> None:
    script.push(community_me())
    await api("me")
    script.push(
        {
            "roomList": [
                {
                    "threadId": "48213",
                    "title": "Música",
                    "channelType": "voice",
                    "participantCount": 4,
                    "joined": False,
                }
            ]
        },
        wrap=False,
    )
    rooms = await api("live.list_rooms")
    assert rooms[0].channel_type == "voice"
    script.push(
        {
            "url": "wss://live.example.test",
            "token": "eyJhbGciOiJIUzI1NiJ9.secretpart.sig",
            "identity": "bot:1:2",
        },
        wrap=False,
    )
    grant = await api("live.join", "48213")
    assert "secretpart" not in repr(grant)
    assert "secretpart" not in str(grant)
    assert "secretpart" not in str(grant.model_dump())
    assert grant.reveal_token().endswith(".sig")
    assert grant.is_expired() is False
    script.push({}, wrap=False)
    assert await api("live.leave", "48213") is None
    script.push({"nothing": []}, wrap=False)
    with pytest.raises(ProtocolError, match="roomList"):
        await api("live.list_rooms")


# ----------------------------------------------------------------------------------------- lifecycle
async def test_using_a_closed_client_raises_closed_client_error(
    make_api: Callable[..., Api], script: Script
) -> None:
    api = make_api()
    await api.aclose()
    await api.aclose()  # idempotent
    with pytest.raises(ClosedClientError):
        await api("me")
    with pytest.raises(ClosedClientError):
        await api("messages.send", "48213", "hi")
    assert api.client.closed is True
    assert script.requests == []
