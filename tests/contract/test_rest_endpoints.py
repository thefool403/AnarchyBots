"""Every documented endpoint, driven through BOTH real clients against the synthetic upstream fixtures.

For each ``tests/fixtures/responses/*.json`` the test performs the SDK call that corresponds to the fixture's
request and asserts the **exact** HTTP request that went out (method, path, query, headers, JSON or raw bytes), then
that the fixture's answer was parsed into the documented model.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pytest
from rest_harness import Script

from AnarchyBots import Button, Embed
from AnarchyBots.events.types import EventPage
from AnarchyBots.models import (
    BotIdentity,
    ChatMessage,
    LiveGrant,
    MediaUpload,
    Message,
    Profile,
    ProfileResult,
    TestDelivery,
    Thread,
    WebhookFailures,
)
from AnarchyBots.resources.results import SentMessage

if TYPE_CHECKING:
    from collections.abc import Callable

    from rest_harness import Api

FIXTURES = Path(__file__).parents[1] / "fixtures"
TOKEN = "anb_test_0123456789abcdef0123456789abcdef"
THREAD = "48213"
PNG = (FIXTURES / "images" / "tiny.png").read_bytes()

# fixture stem -> (dotted SDK call, args, kwargs, result type or None) built from the fixture (for ids/keys/bodies)
Case = tuple[str, tuple[Any, ...], dict[str, Any], Any]


def _key(fx: dict[str, Any]) -> str:
    return str(fx["request"]["headers"]["Idempotency-Key"])


CASES: dict[str, Callable[[dict[str, Any]], Case]] = {
    "getMe": lambda fx: ("me", (), {}, BotIdentity),
    "getMe__community": lambda fx: ("me", (), {}, BotIdentity),
    "getMe__webhook_health": lambda fx: ("me", (), {}, BotIdentity),
    "getThread": lambda fx: ("threads.get", (THREAD,), {}, Thread),
    "getMessage": lambda fx: ("messages.get", (THREAD, "90210"), {}, ChatMessage),
    "getMessage__own": lambda fx: ("messages.get", (THREAD, "90211"), {}, ChatMessage),
    "postMessage": lambda fx: (
        "messages.send",
        (THREAD, "¿Quién gana?"),
        {
            "buttons": [Button(id="a", label="Equipo A"), Button(id="b", label="Equipo B")],
            "idempotency_key": _key(fx),
        },
        SentMessage,
    ),
    "postMessage__reply": lambda fx: (
        "messages.send",
        (THREAD, "pong"),
        {"reply_to": "90210", "idempotency_key": _key(fx)},
        SentMessage,
    ),
    "postMessage__idempotent_replay": lambda fx: (
        "messages.send",
        (THREAD, "Ya empezó"),
        {"idempotency_key": _key(fx)},
        SentMessage,
    ),
    "postMessage__embed": lambda fx: (
        "messages.send",
        (THREAD, "Resultado:"),
        {
            "embed": fx["request"]["body"]["embed"],
            "buttons": fx["request"]["body"]["buttons"],
            "idempotency_key": _key(fx),
        },
        SentMessage,
    ),
    "postMessage__photo": lambda fx: (
        "messages.send",
        (THREAD,),
        {"image": fx["request"]["body"]["image"], "idempotency_key": _key(fx)},
        SentMessage,
    ),
    "patchMessage": lambda fx: (
        "messages.edit",
        (THREAD, "90211"),
        {"content": fx["request"]["body"]["content"], "remove_buttons": True},
        Message,
    ),
    "patchMessage__remove_selected_buttons": lambda fx: (
        "messages.remove_buttons",
        (THREAD, "90211", ["a"]),
        {},
        Message,
    ),
    "deleteMessage": lambda fx: ("messages.delete", (THREAD, "90211"), {}, bool),
    "deleteMessage__bare": lambda fx: ("messages.delete", (THREAD, "90211"), {}, bool),
    "postMedia": lambda fx: ("media.upload", (PNG,), {}, MediaUpload),
    "putMeIcon": lambda fx: ("profile.set_icon", (PNG,), {}, ProfileResult),
    "putMeCover": lambda fx: ("profile.set_cover", (PNG,), {}, ProfileResult),
    "postMeGallery": lambda fx: ("profile.add_gallery_image", (PNG,), {}, ProfileResult),
    "patchMe": lambda fx: (
        "profile.update",
        (),
        {
            "status": "Sonando: lofi",
            "bio": fx["request"]["body"]["bio"],
            "accent_color": "#5865F2",
            "cover_animation": "slow",
            "gallery": [{"refId": "g7k2p9", "caption": "Logo"}],
        },
        ProfileResult,
    ),
    "patchMe__clear_fields": lambda fx: (
        "profile.update",
        (),
        {
            "status": None,
            "bio": None,
            "background_color": None,
            "accent_color": None,
            "cover_animation": None,
            "cover": None,
        },
        ProfileResult,
    ),
    "patchMe__read_profile": lambda fx: ("profile.get", (), {}, Profile),
    "patchMe__reorder_gallery": lambda fx: (
        "profile.update",
        (),
        {"gallery": [{"refId": "h1x0c3"}, {"refId": "g7k2p9", "caption": "Logo"}]},
        ProfileResult,
    ),
    "getEvents": lambda fx: ("events.poll", (), {"after": "17"}, EventPage),
    "getEvents__empty": lambda fx: ("events.poll", (), {}, EventPage),
    "getEvents__missed": lambda fx: ("events.poll", (), {"after": "3"}, EventPage),
    "getEvents__long_poll": lambda fx: (
        "events.poll",
        (),
        {"after": "17", "wait": 25, "limit": 50, "types": ["message", "interaction"]},
        EventPage,
    ),
    "postEventsTest": lambda fx: ("events.test", (), {}, TestDelivery),
    "postEventsTest__queue": lambda fx: ("webhooks.test", (), {}, TestDelivery),
    "getWebhookFailures": lambda fx: ("webhooks.failures", (5,), {}, WebhookFailures),
    "getWebhookFailures__empty": lambda fx: ("webhooks.failures", (), {}, WebhookFailures),
    "getLiveRooms": lambda fx: ("live.list_rooms", (), {}, list),
    "getLiveRooms__bare": lambda fx: ("live.list_rooms", (), {}, list),
    "postLiveRoomJoin": lambda fx: ("live.join", (THREAD,), {}, LiveGrant),
    "postLiveRoomJoin__bare": lambda fx: ("live.join", (THREAD,), {}, LiveGrant),
    "postLiveRoomLeave": lambda fx: ("live.leave", (THREAD,), {}, type(None)),
    "postLiveRoomLeave__bare": lambda fx: ("live.leave", (THREAD,), {}, type(None)),
}


def _fixture_stems() -> list[str]:
    return sorted(p.stem for p in (FIXTURES / "responses").glob("*.json"))


def test_every_response_fixture_has_a_case() -> None:
    """A new endpoint fixture without an SDK call here would silently go untested."""
    assert set(_fixture_stems()) == set(CASES)


@pytest.mark.contract
@pytest.mark.parametrize("stem", sorted(CASES))
async def test_endpoint_matches_fixture(stem: str, api: Api, script: Script) -> None:
    fx = json.loads((FIXTURES / "responses" / f"{stem}.json").read_text(encoding="utf-8"))
    request, response = fx["request"], fx["response"]
    dotted, args, kwargs, result_type = CASES[stem](fx)

    script.push(
        response["body"], status=response["status"], headers=response["headers"], wrap=False
    )
    if stem.startswith("postMessage__") and "image" in request.get("body", {}):
        api.client.media.trust_url(request["body"]["image"])
    if "embed" in (request.get("body") or {}):
        api.client.media.trust_url(request["body"]["embed"]["image"])

    result = await api(dotted, *args, **kwargs)

    # ---- the request that went out ------------------------------------------------------------
    assert len(script.requests) == 1
    sent = script.last
    assert sent.method == request["method"]
    assert Script.path(sent) == request["path"]
    assert dict(sent.url.params) == request["query"]
    assert sent.headers["authorization"] == f"Bot {TOKEN}"
    assert "user-agent" in sent.headers
    if request.get("body_file"):
        assert sent.content == (FIXTURES / request["body_file"]).read_bytes()
        assert sent.headers["content-type"] == request["headers"]["Content-Type"]
    elif request.get("body") is not None:
        assert json.loads(sent.content) == request["body"]
        assert sent.headers["content-type"].startswith("application/json")
    else:
        assert sent.content == b""
    if "Idempotency-Key" in request["headers"]:
        assert sent.headers["idempotency-key"] == request["headers"]["Idempotency-Key"]
    else:
        assert "idempotency-key" not in sent.headers

    # ---- the parsed answer ----------------------------------------------------------------------
    if result_type is bool:
        assert result is True
    else:
        assert isinstance(result, result_type)
    if stem == "postMessage__idempotent_replay":
        assert result.replayed is True
        assert result.idempotency_key == "pedido-42"
    elif stem.startswith("postMessage"):
        assert result.replayed is False
        assert result.message_id == response["body"]["message"]["messageId"]
    if stem == "getEvents__missed":
        assert result.missed is True
    if result_type is BotIdentity:
        assert result.bot.bot_id == response["body"]["bot"]["botId"]
        assert all(isinstance(t, str) for t in result.thread_ids)


@pytest.mark.contract
async def test_documented_embed_wire_shape_and_stored_image_shape(api: Api, script: Script) -> None:
    """The embed goes out with ``image`` as a plain URL string and comes back as ``{"url": ...}``."""
    fx = json.loads(
        (FIXTURES / "responses" / "postMessage__embed.json").read_text(encoding="utf-8")
    )
    script.push(fx["response"]["body"], wrap=False)
    url = fx["request"]["body"]["embed"]["image"]
    api.client.media.trust_url(url)
    embed = Embed(title="Partida terminada").set_image(url).set_color("#5865f2")
    sent = await api("messages.send", THREAD, embed=embed)
    body = json.loads(script.last.content)
    assert body["embed"]["image"] == url
    assert sent.embed is not None
    assert sent.embed.image == url
    assert sent.message_id == "90211"
