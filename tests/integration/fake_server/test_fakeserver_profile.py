"""GET /me, PATCH /me, icon/cover/gallery/media uploads."""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest
from fakeserver_helpers import Api, err, ok

from AnarchyBots.testing.factories import make_gif, make_jpeg, make_png, make_webp

if TYPE_CHECKING:
    from AnarchyBots.testing import FakeAnarchyServer, FakeBot, FakeThread

pytestmark = pytest.mark.integration


class TestGetMe:
    def test_developer_bot_shape(self, api: Api, bot: FakeBot, chat: FakeThread) -> None:
        body = ok(api.get("/me"))
        b = body["bot"]
        assert b["botId"] == bot.bot_id
        assert b["kind"] == "developer"
        assert b["eventsMode"] == "polling"
        assert b["ndcId"] is None
        assert b["commandPrefix"] == "!"
        assert b["webhookUrl"] is None
        assert b["readAllMessages"] is False
        assert b["icon"] is None
        assert body["threadIds"] == [chat.thread_id]
        assert body["threadList"][0]["threadId"] == chat.thread_id
        assert body["threadList"][0]["addedTime"] is not None
        assert body["webhook"] is None

    def test_community_bot_has_a_community(self, community_api: Api) -> None:
        b = ok(community_api.get("/me"))["bot"]
        assert b["kind"] == "community"
        assert b["ndcId"] == 12

    def test_bot_without_chats_has_empty_lists(self, server: FakeAnarchyServer) -> None:
        lonely = server.create_bot()
        client = Api(server, lonely)
        body = ok(client.get("/me"))
        assert body["threadIds"] == []
        assert body["threadList"] == []
        client.close()

    def test_thread_list_hides_chats_that_no_longer_allow_bots(
        self, server: FakeAnarchyServer, bot: FakeBot, api: Api
    ) -> None:
        closed = server.add_thread(title="Closed", allow_bots=False)
        server.add_bot_to_thread(bot, closed)
        body = ok(api.get("/me"))
        assert closed.thread_id in body["threadIds"]
        assert closed.thread_id not in [t["threadId"] for t in body["threadList"]]

    def test_thread_list_is_capped_at_200(self, server: FakeAnarchyServer, api: Api) -> None:
        many = server.create_bot(name="many")
        for _ in range(205):
            server.add_bot_to_thread(many, server.add_thread(title="c"))
        client = Api(server, many)
        body = ok(client.get("/me"))
        assert len(body["threadIds"]) == 205
        assert len(body["threadList"]) == 200
        client.close()

    def test_room_only_membership_is_not_an_added_chat(
        self, server: FakeAnarchyServer, community_bot: FakeBot, community_api: Api
    ) -> None:
        room = server.add_live_room()
        ok(community_api.post(f"/live-rooms/{room.thread_id}/join"))
        body = ok(community_api.get("/me"))
        assert room.thread_id not in body["threadIds"]
        thread = ok(community_api.get(f"/threads/{room.thread_id}"))["thread"]
        assert thread["addedTime"] is None  # documented: null when only through the live room


class TestPatchMe:
    def test_empty_patch_only_reads_the_profile(self, api: Api) -> None:
        body = ok(api.patch("/me", json={}))
        assert body["profile"] == {
            "bio": None,
            "cover": None,
            "backgroundColor": None,
            "accentColor": None,
            "coverAnimation": None,
            "gallery": [],
        }
        assert "kind" not in body["bot"]  # write responses omit kind/eventsMode, like upstream
        assert "eventsMode" not in body["bot"]

    def test_everything_at_once(self, api: Api) -> None:
        body = ok(
            api.patch(
                "/me",
                json={
                    "name": "DJ",
                    "status": "Sonando: lofi",
                    "commandPrefix": "$",
                    "bio": "Hola, soy DJ.\n[B]Comandos[/B]: !play",
                    "backgroundColor": "#11223344",
                    "accentColor": "#5865F2",
                    "coverAnimation": "slow,blur",
                },
            )
        )
        assert body["bot"]["name"] == "DJ"
        assert body["bot"]["statusText"] == "Sonando: lofi"
        assert body["bot"]["commandPrefix"] == "$"
        assert body["profile"]["bio"].startswith("Hola, soy DJ.")
        assert body["profile"]["backgroundColor"] == "#11223344"
        assert body["profile"]["accentColor"] == "#5865F2"
        assert body["profile"]["coverAnimation"] == "slow,blur"

    def test_omitted_fields_do_not_change_and_null_clears(self, api: Api) -> None:
        api.patch("/me", json={"status": "hi", "accentColor": "#112233", "coverAnimation": "slow"})
        body = ok(api.patch("/me", json={"name": "Renamed"}))
        assert body["bot"]["statusText"] == "hi"  # untouched
        assert body["profile"]["accentColor"] == "#112233"
        body = ok(
            api.patch("/me", json={"status": None, "accentColor": None, "coverAnimation": None})
        )
        assert body["bot"]["statusText"] is None
        assert body["profile"]["accentColor"] is None
        assert body["profile"]["coverAnimation"] is None

    def test_invalid_second_field_applies_nothing(self, api: Api) -> None:
        err(api.patch("/me", json={"name": "Valid name", "accentColor": "red"}), "invalid_style")
        assert ok(api.get("/me"))["bot"]["name"] == "DJ"

    @pytest.mark.parametrize(
        ("payload", "cause"),
        [
            ({"name": "x" * 33}, "invalid_name"),
            ({"name": ""}, "invalid_name"),
            ({"name": "   "}, "invalid_name"),
            ({"name": "Anarchy Team"}, "invalid_name"),
            ({"name": "Staff"}, "invalid_name"),
            ({"status": "s" * 41}, "invalid_status"),
            ({"commandPrefix": "!!!!"}, "invalid_prefix"),
            ({"commandPrefix": ""}, "invalid_prefix"),
            ({"commandPrefix": "a"}, "invalid_prefix"),
            ({"commandPrefix": "/"}, "invalid_prefix"),
            ({"commandPrefix": "1"}, "invalid_prefix"),
            ({"commandPrefix": "! "}, "invalid_prefix"),
            ({"bio": "Team Anarchy official bot"}, "invalid_bio"),
            ({"bio": "bad\x00text"}, "invalid_bio"),
            ({"accentColor": "#12345"}, "invalid_style"),
            ({"accentColor": "#11223344"}, "invalid_style"),  # accent has no alpha
            ({"backgroundColor": "#GGGGGG"}, "invalid_style"),
            ({"backgroundColor": 5}, "invalid_style"),
            ({"coverAnimation": "fast"}, "invalid_style"),
            ({"coverAnimation": "none,slow"}, "invalid_style"),
            ({"coverAnimation": "slow,slow"}, "invalid_style"),
            ({"coverAnimation": 3}, "invalid_style"),
            ({"gallery": [{"refId": "nope"}]}, "invalid_gallery"),
        ],
    )
    def test_documented_causes(self, api: Api, payload: dict[str, object], cause: str) -> None:
        err(api.patch("/me", json=payload), cause, status=400)

    @pytest.mark.parametrize(
        ("payload", "field"),
        [
            ({"name": 5}, "body.name"),
            ({"status": 5}, "body.status"),
            ({"commandPrefix": ["!"]}, "body.commandPrefix"),
            ({"bio": 5}, "body.bio"),
            ({"cover": "https://example.com/c.png"}, "body.cover"),
            ({"gallery": "x"}, "body.gallery"),
            ({"gallery": [1]}, "body.gallery.0.refId"),
        ],
    )
    def test_wrong_types_are_invalid_request_with_a_field(
        self, api: Api, payload: dict[str, object], field: str
    ) -> None:
        assert err(api.patch("/me", json=payload), "invalid_request")["anarchy:field"] == field

    @pytest.mark.parametrize(
        "prefix", ["!", "$", "%", "&", "*", "+", "-", "=", "~", ">", ";", "!!", ">>>", "$%&"]
    )
    def test_allowed_prefixes(self, api: Api, prefix: str) -> None:
        assert (
            ok(api.patch("/me", json={"commandPrefix": prefix}))["bot"]["commandPrefix"] == prefix
        )

    @pytest.mark.parametrize("anim", ["none", "slow", "blur", "slow,blur", "blur,slow"])
    def test_allowed_cover_animations(self, api: Api, anim: str) -> None:
        assert (
            ok(api.patch("/me", json={"coverAnimation": anim}))["profile"]["coverAnimation"] == anim
        )

    def test_bio_is_truncated_not_rejected(self, api: Api) -> None:
        body = ok(api.patch("/me", json={"bio": "a" * 10_050}))
        assert len(body["profile"]["bio"]) == 10_000

    def test_bio_first_text_line_skips_tags_and_symbols(self, api: Api) -> None:
        ok(api.patch("/me", json={"bio": "[C]\n★ ★ ★\nHola"}))
        err(api.patch("/me", json={"bio": "[C]\n★ ★ ★\nOfficial Staff"}), "invalid_bio")

    def test_null_bio_empties_it(self, api: Api) -> None:
        api.patch("/me", json={"bio": "hello"})
        assert ok(api.patch("/me", json={"bio": None}))["profile"]["bio"] is None

    def test_status_boundaries(self, api: Api) -> None:
        assert ok(api.patch("/me", json={"status": "s" * 40}))["bot"]["statusText"] == "s" * 40
        assert ok(api.patch("/me", json={"name": "n" * 32}))["bot"]["name"] == "n" * 32


class TestImages:
    @pytest.mark.parametrize("maker", [make_png, make_gif, make_jpeg, make_webp])
    def test_all_documented_formats_are_accepted(self, api: Api, maker: object) -> None:
        data = maker()  # type: ignore[operator]
        assert ok(api.upload("/media", data))["media"]["url"].startswith("https://")

    def test_icon_cover_and_media_urls_are_on_this_server(
        self, server: FakeAnarchyServer, api: Api
    ) -> None:
        icon = ok(api.upload("/me/icon", make_png(), method="PUT"))
        assert icon["bot"]["icon"].startswith(server.base_url + "/media/")
        assert icon["profile"]["gallery"] == []
        cover = ok(api.upload("/me/cover", make_png(4, 3), method="PUT"))
        assert cover["profile"]["cover"].endswith("-4-3v2_00.webp")  # width/height are sniffed
        assert cover["bot"]["icon"] == icon["bot"]["icon"]

    def test_octet_stream_content_type_is_fine(self, api: Api) -> None:
        # the official TypeScript client sends application/octet-stream
        assert ok(api.upload("/media", make_png(), ctype="application/octet-stream"))["media"][
            "url"
        ]

    def test_exactly_512_kib_is_accepted_and_one_byte_more_is_not(self, api: Api) -> None:
        limit = 512 * 1024
        data = make_png(size=limit)
        assert limit <= len(data) <= limit + 16
        small = data[:limit] if len(data) > limit else data
        assert api.upload("/media", small[:limit]).status_code == 200
        err(api.upload("/media", small[:limit] + b"\x00"), "payload_too_large", status=413)

    @pytest.mark.parametrize(
        ("path", "cause"),
        [
            ("/me/icon", "invalid_icon"),
            ("/me/cover", "invalid_image"),
            ("/me/gallery", "invalid_image"),
            ("/media", "invalid_image"),
        ],
    )
    def test_non_images_and_empty_bodies(self, api: Api, path: str, cause: str) -> None:
        method = "PUT" if path in ("/me/icon", "/me/cover") else "POST"
        err(api.upload(path, b"not an image at all", method=method), cause, status=400)
        err(api.upload(path, b"", method=method), cause, status=400)
        err(api.upload(path, b"RIFF....WAVE", method=method), cause)  # RIFF but not WebP

    def test_oversize_message_is_the_image_limit_text(self, api: Api) -> None:
        body = err(
            api.upload("/media", b"\x89PNG\r\n\x1a\n" + b"x" * (513 * 1024)), "payload_too_large"
        )
        assert body["anarchy:message"] == "The image must be up to 512 KB"

    def test_media_urls_are_unique_per_upload(self, api: Api) -> None:
        assert api.media() != api.media()


class TestGallery:
    def _add(self, api: Api) -> dict[str, str]:
        body = ok(api.upload("/me/gallery", make_png()))
        added: dict[str, str] = body["added"]
        assert body["profile"]["gallery"][-1]["refId"] == added["refId"]
        return added

    def test_add_returns_ref_id_and_url(self, api: Api) -> None:
        added = self._add(api)
        assert len(added["refId"]) == 6
        assert added["url"].startswith("https://")

    def test_reorder_remove_and_captions(self, api: Api) -> None:
        a, b, c = (self._add(api)["refId"] for _ in range(3))
        body = ok(
            api.patch(
                "/me",
                json={"gallery": [{"refId": c, "caption": "third"}, {"refId": a}]},
            )
        )
        gallery = body["profile"]["gallery"]
        assert [g["refId"] for g in gallery] == [c, a]  # b was not named -> removed
        assert gallery[0]["caption"] == "third"
        assert gallery[1]["caption"] is None
        # caption left out keeps the old one; null removes it
        body = ok(api.patch("/me", json={"gallery": [{"refId": c}, {"refId": a}]}))
        assert body["profile"]["gallery"][0]["caption"] == "third"
        body = ok(api.patch("/me", json={"gallery": [{"refId": c, "caption": None}, {"refId": a}]}))
        assert body["profile"]["gallery"][0]["caption"] is None
        assert b not in [g["refId"] for g in body["profile"]["gallery"]]

    def test_cannot_name_an_image_twice_or_unknown(self, api: Api) -> None:
        a = self._add(api)["refId"]
        err(api.patch("/me", json={"gallery": [{"refId": a}, {"refId": a}]}), "invalid_gallery")
        err(api.patch("/me", json={"gallery": [{"refId": "zzzzzz"}]}), "invalid_gallery")

    def test_caption_limits(self, api: Api) -> None:
        a = self._add(api)["refId"]
        assert ok(api.patch("/me", json={"gallery": [{"refId": a, "caption": "c" * 200}]}))
        err(
            api.patch("/me", json={"gallery": [{"refId": a, "caption": "c" * 201}]}),
            "invalid_gallery",
        )
        err(
            api.patch("/me", json={"gallery": [{"refId": a, "caption": "Staff"}]}),
            "invalid_gallery",
        )

    def test_empty_gallery_removes_everything(self, api: Api) -> None:
        self._add(api)
        assert ok(api.patch("/me", json={"gallery": []}))["profile"]["gallery"] == []

    def test_fifty_images_maximum(self, api: Api) -> None:
        for _ in range(50):
            self._add(api)
        err(api.upload("/me/gallery", make_png()), "invalid_gallery", status=400)

    def test_cover_can_be_removed_with_null(self, api: Api) -> None:
        api.upload("/me/cover", make_png(), method="PUT")
        assert ok(api.patch("/me", json={"cover": None}))["profile"]["cover"] is None
