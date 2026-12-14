"""Client shortcuts, defensive branches and small helpers of the REST layer."""

from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING, Any

import pytest
from rest_harness import ME_BODY, Script

from AnarchyBots import AnarchyClient, Embed
from AnarchyBots.config import ClientConfig
from AnarchyBots.exceptions import ConfigurationError, ProtocolError
from AnarchyBots.media import MediaCache
from AnarchyBots.resources._context import ClientContext
from AnarchyBots.resources._ops import parse_model

if TYPE_CHECKING:
    from collections.abc import Callable

    from rest_harness import Api

PNG = (Path(__file__).parents[2] / "fixtures" / "images" / "tiny.png").read_bytes()
STORED = {"message": {"messageId": "1", "threadId": "48213", "content": "hi"}}


async def test_client_level_shortcuts_delegate_to_the_namespaces(api: Api, script: Script) -> None:
    script.push(STORED)
    sent = await api("send_message", "48213", "hi", reply_to="9")
    assert sent.message_id == "1"
    assert Script.json_body(script.last) == {"content": "hi", "replyMessageId": "9"}

    script.push(STORED)
    await api("edit_message", "48213", "1", content="hello")
    assert (script.last.method, Script.json_body(script.last)) == ("PATCH", {"content": "hello"})

    script.push({})
    assert await api("delete_message", "48213", "1") is True
    assert script.last.method == "DELETE"

    script.push(
        {
            "message": {
                "messageId": "1",
                "content": "hi",
                "createdTime": "2026-11-11T12:00:00.000Z",
                "mentions": [],
                "author": {
                    "uid": "0a1b2c3d-4e5f-4a6b-8c7d-9e0f1a2b3c4d",
                    "nickname": "Ana",
                    "role": None,
                    "level": 0,
                },
                "own": True,
            }
        }
    )
    assert (await api("get_message", "48213", "1")).own is True

    script.push({"media": {"url": "https://media.example.test/media/x.webp"}})
    assert (await api("upload_media", PNG)).url.endswith("x.webp")


async def test_pool_stats_and_rate_limit_stats_are_available(api: Api, script: Script) -> None:
    script.push(ME_BODY)
    await api("me")
    assert (await api("pool_stats")).requests_total == 1


async def test_media_guard_and_trust_helpers_on_both_flavours(api: Api) -> None:
    url = "https://media.example.test/media/trusted.webp"
    assert not api.client.media.is_trusted(url)
    assert api.client.media.trust_url(url) == url
    assert api.client.media.is_trusted(url)
    assert api.client.media.guard.is_trusted(url)


async def test_a_custom_media_cache_instance_is_used(
    make_api: Callable[..., Api], script: Script
) -> None:
    cache = MediaCache(max_entries=2)
    api = make_api(media_cache=cache)
    try:
        assert api.client.media.cache is cache
        script.push({"media": {"url": "https://media.example.test/media/x.webp"}})
        await api("media.upload", PNG)
        assert len(cache) == 1
    finally:
        await api.aclose()


async def test_an_unregistrable_url_from_the_server_never_breaks_the_call(
    api: Api, script: Script
) -> None:
    body = {
        "bot": {
            **{k: v for k, v in ME_BODY["bot"].items() if k not in ("kind", "eventsMode")},
            "icon": "javascript:alert(1)",
        },
        "profile": {
            "bio": None,
            "cover": "ftp://x.example.test/c.png",
            "backgroundColor": None,
            "accentColor": None,
            "coverAnimation": None,
            "gallery": [],
        },
    }
    script.push(body)
    result = await api("profile.set_icon", PNG)
    assert result.bot.icon == "javascript:alert(1)"  # reported as received...
    assert not api.client.media.is_trusted(
        "javascript:alert(1)"
    )  # ...but never registered as sendable


def test_context_rejects_an_unknown_upload_content_type_mode() -> None:
    from AnarchyBots.observability.logging import InstanceLogger

    with pytest.raises(ConfigurationError, match="upload_content_type"):
        ClientContext(config=ClientConfig(), log=InstanceLogger(), upload_content_type="weird")  # type: ignore[arg-type]
    with pytest.raises(ConfigurationError, match="upload_content_type"):
        AnarchyClient(
            token="anb_test_0123456789abcdef0123456789abcdef", upload_content_type="weird"
        )  # type: ignore[arg-type]


def test_parse_model_turns_builder_validation_errors_into_protocol_errors() -> None:
    from AnarchyBots.transport import ApiResponse

    resp = ApiResponse(200, {}, {}, 0, None, None, False, None, 1, {})
    with pytest.raises(ProtocolError) as caught:
        parse_model(Embed, {"title": "x" * 1000}, "embed", resp)  # strict builder, not lenient
    assert "x" * 50 not in str(caught.value)  # field names only, never values
    assert caught.value.http_status == 200


async def test_listeners_see_every_verified_identity(api: Api, script: Script) -> None:
    seen: list[str] = []
    api.client._ctx.on_identity(lambda identity: seen.append(identity.bot.bot_id))
    script.push(ME_BODY, times=2)
    await api("me")
    await api("me")
    assert seen == [ME_BODY["bot"]["botId"]] * 2


async def test_merge_bot_info_without_identity_is_a_no_op(make_api: Callable[..., Api]) -> None:
    api = make_api()
    try:
        from AnarchyBots.models import BotInfo

        info: Any = BotInfo.model_validate(dict(ME_BODY["bot"]))
        api.client._ctx.merge_bot_info(info)
        assert api.client.identity is None
    finally:
        await api.aclose()
