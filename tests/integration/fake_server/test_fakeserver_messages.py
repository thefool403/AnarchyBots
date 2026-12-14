"""Sending, quoting, photos, embeds, idempotency, editing, deleting and reading messages."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

import pytest
from fakeserver_helpers import Api, err, ok

from AnarchyBots.testing.factories import make_embed_payload, make_png

if TYPE_CHECKING:
    from AnarchyBots.testing import FakeAnarchyServer, FakeBot, FakeClock, FakeThread

pytestmark = pytest.mark.integration


def _send(api: Api, chat: FakeThread, **body: Any) -> dict[str, Any]:
    msg: dict[str, Any] = ok(api.send(chat.thread_id, **body))["message"]
    return msg


class TestSendText:
    def test_response_shape(self, api: Api, bot: FakeBot, chat: FakeThread) -> None:
        msg = _send(api, chat, content="¿Quién gana?", buttons=[{"id": "a", "label": "Equipo A"}])
        assert msg["messageId"].isdigit()
        assert msg["threadId"] == chat.thread_id
        assert msg["uid"] == bot.uid
        assert msg["type"] == 0
        assert msg["content"] == "¿Quién gana?"
        assert msg["mediaType"] == 0
        assert msg["mediaValue"] is None
        assert msg["extensions"]["bot"] == {
            "id": bot.bot_id,
            "buttons": [{"id": "a", "label": "Equipo A"}],
        }
        assert "editedTime" not in msg["extensions"]

    def test_ids_are_strings_and_increase(self, api: Api, chat: FakeThread) -> None:
        first = _send(api, chat, content="1")["messageId"]
        second = _send(api, chat, content="2")["messageId"]
        assert isinstance(first, str)
        assert int(second) > int(first)

    def test_content_boundaries(self, api: Api, chat: FakeThread) -> None:
        assert _send(api, chat, content="x")
        assert _send(api, chat, content="y" * 2000)
        err(api.send(chat.thread_id, content="z" * 2001), "message_too_long", status=400)
        err(api.send(chat.thread_id, content=""), "invalid_content")
        err(api.send(chat.thread_id, content="   \n "), "invalid_content")

    def test_none_of_content_image_embed(self, api: Api, chat: FakeThread) -> None:
        err(api.send(chat.thread_id), "invalid_content")
        err(api.send(chat.thread_id, buttons=[{"id": "a", "label": "A"}]), "invalid_content")

    def test_wrong_type_is_a_malformed_request(self, api: Api, chat: FakeThread) -> None:
        assert (
            err(api.send(chat.thread_id, content=5), "invalid_request")["anarchy:field"]
            == "body.content"
        )

    def test_null_optional_fields_are_treated_as_absent(self, api: Api, chat: FakeThread) -> None:
        assert _send(
            api, chat, content="hi", buttons=None, embed=None, image=None, replyMessageId=None
        )

    def test_unicode_and_newlines_survive(self, api: Api, chat: FakeThread) -> None:
        text = "línea 1\nlínea 2 — 日本語 🎉"
        assert _send(api, chat, content=text)["content"] == text


class TestButtons:
    def test_up_to_five(self, api: Api, chat: FakeThread) -> None:
        buttons = [{"id": f"b{i}", "label": f"B{i}"} for i in range(5)]
        assert (
            len(_send(api, chat, content="x", buttons=buttons)["extensions"]["bot"]["buttons"]) == 5
        )
        err(
            api.send(chat.thread_id, content="x", buttons=[*buttons, {"id": "b5", "label": "B5"}]),
            "invalid_buttons",
            status=400,
        )

    def test_empty_list_is_fine(self, api: Api, chat: FakeThread) -> None:
        assert _send(api, chat, content="x", buttons=[])["extensions"]["bot"]["buttons"] == []

    @pytest.mark.parametrize(
        "button",
        [
            {"id": "a b", "label": "x"},
            {"id": "a/b", "label": "x"},
            {"id": "", "label": "x"},
            {"id": "i" * 33, "label": "x"},
            {"id": "ok", "label": ""},
            {"id": "ok", "label": "l" * 41},
        ],
    )
    def test_invalid_buttons(self, api: Api, chat: FakeThread, button: dict[str, str]) -> None:
        err(api.send(chat.thread_id, content="x", buttons=[button]), "invalid_buttons")

    def test_boundaries_and_charset(self, api: Api, chat: FakeThread) -> None:
        assert _send(
            api, chat, content="x", buttons=[{"id": "A-z_09" + "i" * 26, "label": "l" * 40}]
        )

    def test_duplicate_ids(self, api: Api, chat: FakeThread) -> None:
        err(
            api.send(
                chat.thread_id,
                content="x",
                buttons=[{"id": "a", "label": "1"}, {"id": "a", "label": "2"}],
            ),
            "invalid_buttons",
        )

    @pytest.mark.parametrize(
        ("buttons", "field"),
        [
            ("nope", "body.buttons"),
            ([5], "body.buttons.0"),
            ([{"id": "a"}], "body.buttons.0.label"),
            ([{"label": "A"}], "body.buttons.0.id"),
            ([{"id": 1, "label": "A"}], "body.buttons.0.id"),
        ],
    )
    def test_malformed(self, api: Api, chat: FakeThread, buttons: Any, field: str) -> None:
        assert (
            err(api.send(chat.thread_id, content="x", buttons=buttons), "invalid_request")[
                "anarchy:field"
            ]
            == field
        )


class TestThreadChecks:
    def test_unknown_chat(self, api: Api) -> None:
        err(api.send("99999", content="x"), "chat_not_found", status=404)

    def test_bot_not_in_chat(self, server: FakeAnarchyServer, api: Api) -> None:
        other = server.add_thread(title="Other")
        err(api.send(other.thread_id, content="x"), "not_in_chat", status=403)

    def test_removed_from_chat(
        self, server: FakeAnarchyServer, api: Api, bot: FakeBot, chat: FakeThread
    ) -> None:
        _send(api, chat, content="x")
        server.remove_bot_from_thread(bot, chat)
        err(api.send(chat.thread_id, content="x"), "not_in_chat")


class TestReply:
    def test_quote_is_full_when_the_bot_could_have_read_it(
        self, server: FakeAnarchyServer, api: Api, chat: FakeThread
    ) -> None:
        person = server.say(chat, "Ana", "!play lofi")
        msg = _send(api, chat, content="ok", replyMessageId=person.message_id)
        assert msg["replyMessageId"] == person.message_id
        assert msg["replyMessage"]["content"] == "!play lofi"
        assert msg["replyMessage"]["author"]["nickname"] == "Ana"

    def test_quote_is_only_an_id_when_it_cannot_be_read(self, api: Api, chat: FakeThread) -> None:
        msg = _send(api, chat, content="ok", replyMessageId="123")
        assert msg["replyMessageId"] == "123"
        assert "replyMessage" not in msg

    def test_replying_to_own_message_quotes_it(self, api: Api, chat: FakeThread) -> None:
        first = _send(api, chat, content="first")
        second = _send(api, chat, content="second", replyMessageId=first["messageId"])
        assert second["replyMessage"]["content"] == "first"

    def test_non_numeric_reply_id(self, api: Api, chat: FakeThread) -> None:
        err(api.send(chat.thread_id, content="x", replyMessageId="abc"), "invalid_request")


class TestPhotos:
    def test_photo_alone(self, api: Api, chat: FakeThread) -> None:
        url = api.media()
        msg = _send(api, chat, image=url, replyMessageId="5")
        assert msg["content"] is None
        assert msg["mediaValue"] == url
        assert msg["mediaType"] == 100
        assert msg["type"] == 0
        assert msg["extensions"]["bot"]["buttons"] == []
        assert msg["replyMessageId"] == "5"

    @pytest.mark.parametrize(
        "extra",
        [
            {"content": "hi"},
            {"buttons": []},
            {"buttons": [{"id": "a", "label": "A"}]},
            {"embed": {"title": "t"}},
        ],
    )
    def test_photo_goes_alone(self, api: Api, chat: FakeThread, extra: dict[str, Any]) -> None:
        url = api.media()
        err(api.send(chat.thread_id, image=url, **extra), "invalid_request", status=400)

    @pytest.mark.parametrize(
        "url",
        [
            "https://evil.example/pic.png",
            "http://169.254.169.254/latest",
            "https://api.anarchyapps.org/media/forged.webp",
        ],
    )
    def test_only_urls_returned_by_the_media_endpoint(
        self, api: Api, chat: FakeThread, url: str
    ) -> None:
        err(api.send(chat.thread_id, image=url), "invalid_image", status=400)

    def test_image_must_be_a_string(self, api: Api, chat: FakeThread) -> None:
        assert (
            err(api.send(chat.thread_id, image=7), "invalid_request")["anarchy:field"]
            == "body.image"
        )

    def test_media_url_is_reusable_across_sends(self, api: Api, chat: FakeThread) -> None:
        url = api.media()
        assert (
            _send(api, chat, image=url)["mediaValue"] == _send(api, chat, image=url)["mediaValue"]
        )


class TestEmbeds:
    def test_upstream_sample_is_reproduced_exactly(self, api: Api, chat: FakeThread) -> None:
        url = api.media()
        embed = {
            "title": "Partida terminada",
            "description": "Ganó Ana en la ronda final.",
            "url": "https://bot.example/partidas/77",
            "color": "#5865f2",
            "author": {"name": "DJ"},
            "footer": {"text": "Ronda 3 de 3"},
            "fields": [
                {"name": "Puntos", "value": "12", "inline": True},
                {"name": "Racha", "value": "3", "inline": True},
            ],
            "image": url,
        }
        msg = _send(
            api,
            chat,
            content="Resultado:",
            embed=embed,
            buttons=[{"id": "otra", "label": "Otra partida"}],
        )
        # the documented text fallback for apps that cannot draw the card
        assert msg["content"] == (
            "Resultado:\n\nDJ\n「Partida terminada」\nGanó Ana en la ronda final.\n"
            f"Puntos: 12\nRacha: 3\nRonda 3 de 3\nhttps://bot.example/partidas/77\n{url}"
        )
        bot_ext = msg["extensions"]["bot"]
        assert bot_ext["text"] == "Resultado:"
        assert bot_ext["buttons"] == [{"id": "otra", "label": "Otra partida"}]
        assert bot_ext["embed"] == {**embed, "image": {"url": url}}
        assert msg["mediaType"] == 0

    def test_embed_only_has_no_text(self, api: Api, chat: FakeThread) -> None:
        msg = _send(api, chat, embed={"title": "Solo tarjeta"})
        assert msg["content"] == "「Solo tarjeta」"
        assert "text" not in msg["extensions"]["bot"]

    def test_server_cleans_text(self, api: Api, chat: FakeThread) -> None:
        msg = _send(api, chat, embed={"title": "  padded  ", "description": "\n body \n"})
        assert msg["extensions"]["bot"]["embed"] == {"title": "padded", "description": "body"}

    @pytest.mark.parametrize(
        "embed",
        [
            {},
            {"color": "#112233"},
            {"footer": {"text": "only footer"}},
            {"title": "t" * 257},
            {"description": "d" * 2001},
            {"title": "t", "url": "http://insecure.example"},
            {"title": "t", "url": "https://x.example/" + "p" * 512},
            {"title": "t", "url": "javascript:alert(1)"},
            {"title": "t", "url": "https://has space.example"},
            {"title": "t", "color": "#12"},
            {"title": "t", "color": "5865f2"},
            {"title": "t", "author": {"name": "a" * 101}},
            {"title": "t", "footer": {"text": "f" * 201}},
            {"title": "t", "fields": [{"name": "n", "value": "v"}] * 11},
            {"title": "t", "fields": [{"name": "n" * 101, "value": "v"}]},
            {"title": "t", "fields": [{"name": "n", "value": "v" * 501}]},
            {"title": "t", "fields": [{"name": "", "value": "v"}]},
            {"title": "Anarchy Team"},
            {"title": "t", "author": {"name": "Staff"}},
            {"title": "t", "footer": {"text": "Equipo Anarchy"}},
        ],
    )
    def test_invalid_embed(self, api: Api, chat: FakeThread, embed: dict[str, Any]) -> None:
        err(api.send(chat.thread_id, embed=embed), "invalid_embed", status=400)

    @pytest.mark.parametrize(
        "embed",
        [
            {"title": "t" * 256},
            {"description": "d" * 2000},
            {"title": "t", "url": "https://x.example/" + "p" * (512 - 18)},
            {"title": "t", "author": {"name": "a" * 100}, "footer": {"text": "f" * 200}},
            {"title": "t", "fields": [{"name": "n" * 100, "value": "v" * 500}] * 10},
            {"fields": [{"name": "only", "value": "fields", "inline": False}]},
        ],
    )
    def test_limit_boundaries_are_accepted(
        self, api: Api, chat: FakeThread, embed: dict[str, Any]
    ) -> None:
        assert _send(api, chat, embed=embed)["extensions"]["bot"]["embed"]

    def test_image_only_embed(self, api: Api, chat: FakeThread) -> None:
        url = api.media(make_png(2, 2))
        assert _send(api, chat, embed={"image": url})["extensions"]["bot"]["embed"]["image"] == {
            "url": url
        }

    def test_embed_image_must_be_a_server_url(self, api: Api, chat: FakeThread) -> None:
        err(
            api.send(chat.thread_id, embed={"title": "t", "image": "https://evil.example/x.png"}),
            "invalid_image",
        )

    @pytest.mark.parametrize(
        ("embed", "field"),
        [
            ("nope", "body.embed"),
            ({"title": 5}, "body.embed.title"),
            ({"title": "t", "color": 5}, "body.embed.color"),
            ({"title": "t", "author": {}}, "body.embed.author.name"),
            ({"title": "t", "footer": "x"}, "body.embed.footer.text"),
            ({"title": "t", "fields": "x"}, "body.embed.fields"),
            ({"title": "t", "fields": [{"name": "n", "value": 3}]}, "body.embed.fields.0.value"),
            (
                {"title": "t", "fields": [{"name": "n", "value": "v", "inline": "yes"}]},
                "body.embed.fields.0.inline",
            ),
        ],
    )
    def test_malformed_embed_names_the_field(
        self, api: Api, chat: FakeThread, embed: Any, field: str
    ) -> None:
        assert (
            err(api.send(chat.thread_id, embed=embed), "invalid_request")["anarchy:field"] == field
        )

    def test_embed_text_and_content_budget(self, api: Api, chat: FakeThread) -> None:
        msg = _send(api, chat, content="c" * 2000, embed=make_embed_payload(image=api.media()))
        assert len(msg["content"]) == 2000  # the fallback is cut at the 2000-character limit


class TestIdempotency:
    def test_same_key_returns_the_first_message(
        self, server: FakeAnarchyServer, api: Api, chat: FakeThread
    ) -> None:
        first = api.post(
            f"/threads/{chat.thread_id}/messages",
            json={"content": "once"},
            headers={"Idempotency-Key": "k-1"},
        )
        again = api.post(
            f"/threads/{chat.thread_id}/messages",
            json={"content": "once"},
            headers={"Idempotency-Key": "k-1"},
        )
        assert "idempotent-replayed" not in first.headers
        assert again.headers["idempotent-replayed"] == "true"
        assert again.json()["message"]["messageId"] == first.json()["message"]["messageId"]
        assert len(chat.messages) == 1
        assert [r.replayed for r in server.requests_to("POST /threads/:threadId/messages")] == [
            False,
            True,
        ]

    def test_replay_returns_the_first_message_even_if_the_body_changed(
        self, api: Api, chat: FakeThread
    ) -> None:
        h = {"Idempotency-Key": "same"}
        first = api.post(
            f"/threads/{chat.thread_id}/messages", json={"content": "A"}, headers=h
        ).json()
        second = api.post(
            f"/threads/{chat.thread_id}/messages", json={"content": "B"}, headers=h
        ).json()
        assert second["message"]["content"] == "A"
        assert second["message"]["messageId"] == first["message"]["messageId"]

    def test_replay_is_scoped_to_the_chat_and_the_bot(
        self, server: FakeAnarchyServer, api: Api, bot: FakeBot, chat: FakeThread
    ) -> None:
        second_chat = server.add_thread(title="Second")
        server.add_bot_to_thread(bot, second_chat)
        other_bot = server.create_bot(name="other")
        server.add_bot_to_thread(other_bot, chat)
        h = {"Idempotency-Key": "shared"}
        a = api.post(f"/threads/{chat.thread_id}/messages", json={"content": "x"}, headers=h).json()
        b = api.post(
            f"/threads/{second_chat.thread_id}/messages", json={"content": "x"}, headers=h
        ).json()
        other_api = Api(server, other_bot)
        c = other_api.post(
            f"/threads/{chat.thread_id}/messages", json={"content": "x"}, headers=h
        ).json()
        other_api.close()
        assert (
            len({a["message"]["messageId"], b["message"]["messageId"], c["message"]["messageId"]})
            == 3
        )

    def test_key_expires_after_ten_minutes(
        self, clock: FakeClock, api: Api, chat: FakeThread
    ) -> None:
        h = {"Idempotency-Key": "ttl"}
        first = api.post(
            f"/threads/{chat.thread_id}/messages", json={"content": "x"}, headers=h
        ).json()
        clock.advance(599)
        assert (
            api.post(
                f"/threads/{chat.thread_id}/messages", json={"content": "x"}, headers=h
            ).headers["idempotent-replayed"]
            == "true"
        )
        clock.advance(2)  # 601 s since the first send
        later = api.post(f"/threads/{chat.thread_id}/messages", json={"content": "x"}, headers=h)
        assert "idempotent-replayed" not in later.headers
        assert later.json()["message"]["messageId"] != first["message"]["messageId"]

    @pytest.mark.parametrize("key", ["", "a b", "a/b", "k" * 65, "a.b", "a:b"])
    def test_invalid_key(self, api: Api, chat: FakeThread, key: str) -> None:
        res = api.post(
            f"/threads/{chat.thread_id}/messages",
            json={"content": "x"},
            headers={"Idempotency-Key": key},
        )
        err(res, "invalid_idempotency_key", status=400)
        assert chat.messages == {}  # nothing was posted

    def test_key_boundaries(self, api: Api, chat: FakeThread) -> None:
        for key in ("k", "K" * 64, "A-z_09"):
            res = api.post(
                f"/threads/{chat.thread_id}/messages",
                json={"content": "x"},
                headers={"Idempotency-Key": key},
            )
            assert res.status_code == 200

    def test_replay_of_a_deleted_message_posts_again(self, api: Api, chat: FakeThread) -> None:
        h = {"Idempotency-Key": "del"}
        first = api.post(
            f"/threads/{chat.thread_id}/messages", json={"content": "x"}, headers=h
        ).json()["message"]
        ok(api.delete(f"/threads/{chat.thread_id}/messages/{first['messageId']}"))
        again = api.post(f"/threads/{chat.thread_id}/messages", json={"content": "x"}, headers=h)
        assert again.json()["message"]["messageId"] != first["messageId"]

    def test_replay_is_charged_by_the_rate_limiter(
        self, server: FakeAnarchyServer, api: Api, chat: FakeThread
    ) -> None:
        server.enable_rate_limits()
        h = {"Idempotency-Key": "charged"}
        statuses = [
            api.post(
                f"/threads/{chat.thread_id}/messages", json={"content": "x"}, headers=h
            ).status_code
            for _ in range(6)
        ]
        assert statuses[:3] == [200, 200, 200]
        assert 429 in statuses  # "rate limits are charged ... also on a replayed request"


class TestEditAndDelete:
    def test_edit_text_within_the_window(self, api: Api, chat: FakeThread) -> None:
        sent = _send(api, chat, content="before")
        res = ok(
            api.patch(
                f"/threads/{chat.thread_id}/messages/{sent['messageId']}", json={"content": "after"}
            )
        )
        msg = res["message"]
        assert msg["content"] == "after"
        assert "editedTime" in msg["extensions"]

    def test_edit_window_is_fifteen_minutes(
        self, clock: FakeClock, api: Api, chat: FakeThread
    ) -> None:
        sent = _send(api, chat, content="before", buttons=[{"id": "a", "label": "A"}])
        path = f"/threads/{chat.thread_id}/messages/{sent['messageId']}"
        clock.advance(900)
        assert ok(api.patch(path, json={"content": "at the limit"}))
        clock.advance(1)
        err(api.patch(path, json={"content": "too late"}), "edit_window_closed", status=403)
        # removing buttons works any time ...
        ok(api.patch(path, json={"removeButtons": True}))
        # ... and a combined request fails atomically
        other = _send(api, chat, content="x", buttons=[{"id": "a", "label": "A"}])
        clock.advance(901)
        opath = f"/threads/{chat.thread_id}/messages/{other['messageId']}"
        err(api.patch(opath, json={"content": "y", "removeButtons": True}), "edit_window_closed")
        assert ok(api.get(opath))["message"]["buttons"] == [{"id": "a", "label": "A"}]

    def test_remove_selected_buttons(self, api: Api, chat: FakeThread) -> None:
        buttons = [{"id": i, "label": i.upper()} for i in "abc"]
        sent = _send(api, chat, content="pick", buttons=buttons)
        path = f"/threads/{chat.thread_id}/messages/{sent['messageId']}"
        msg = ok(api.patch(path, json={"removeButtons": ["a", "zzz"]}))["message"]
        assert [b["id"] for b in msg["extensions"]["bot"]["buttons"]] == ["b", "c"]
        assert "editedTime" not in msg["extensions"]  # only a text edit marks the message edited
        msg = ok(api.patch(path, json={"removeButtons": True}))["message"]
        assert msg["extensions"]["bot"]["buttons"] == []

    def test_buttons_can_never_be_added_back(self, api: Api, chat: FakeThread) -> None:
        sent = _send(api, chat, content="x")
        path = f"/threads/{chat.thread_id}/messages/{sent['messageId']}"
        msg = ok(api.patch(path, json={"content": "y", "buttons": [{"id": "n", "label": "N"}]}))[
            "message"
        ]
        assert msg["extensions"]["bot"]["buttons"] == []

    def test_photos_and_embeds_have_no_editable_text(self, api: Api, chat: FakeThread) -> None:
        photo = _send(api, chat, image=api.media())
        card = _send(api, chat, embed={"title": "t"}, buttons=[{"id": "a", "label": "A"}])
        for sent in (photo, card):
            err(
                api.patch(
                    f"/threads/{chat.thread_id}/messages/{sent['messageId']}",
                    json={"content": "new"},
                ),
                "not_editable",
                status=403,
            )
        # but removing buttons works
        ok(
            api.patch(
                f"/threads/{chat.thread_id}/messages/{card['messageId']}",
                json={"removeButtons": True},
            )
        )

    @pytest.mark.parametrize(
        ("payload", "cause"),
        [
            ({}, "invalid_request"),
            ({"removeButtons": False}, "invalid_request"),
            ({"content": ""}, "invalid_content"),
            ({"content": "x" * 2001}, "message_too_long"),
            ({"removeButtons": "all"}, "invalid_buttons"),
            ({"removeButtons": [1]}, "invalid_buttons"),
        ],
    )
    def test_bad_edit_bodies(
        self, api: Api, chat: FakeThread, payload: dict[str, Any], cause: str
    ) -> None:
        sent = _send(api, chat, content="x")
        err(
            api.patch(f"/threads/{chat.thread_id}/messages/{sent['messageId']}", json=payload),
            cause,
            status=400,
        )

    def test_only_own_messages_can_be_edited_or_deleted(
        self, server: FakeAnarchyServer, api: Api, bot: FakeBot, chat: FakeThread
    ) -> None:
        person = server.say(chat, "Ana", "hello")
        other = server.create_bot(name="other")
        server.add_bot_to_thread(other, chat)
        other_api = Api(server, other)
        theirs = other_api.send(chat.thread_id, content="mine").json()["message"]
        other_api.close()
        for mid in (person.message_id, theirs["messageId"], "424242"):
            err(
                api.patch(f"/threads/{chat.thread_id}/messages/{mid}", json={"content": "x"}),
                "message_not_found",
                status=404,
            )
            err(
                api.delete(f"/threads/{chat.thread_id}/messages/{mid}"),
                "message_not_found",
                status=404,
            )

    def test_delete(self, api: Api, chat: FakeThread) -> None:
        sent = _send(api, chat, content="bye")
        path = f"/threads/{chat.thread_id}/messages/{sent['messageId']}"
        body = ok(api.delete(path))
        assert set(body) == {"anarchy:statuscode", "anarchy:timestamp", "anarchy:duration"}
        err(api.delete(path), "message_not_found")
        err(api.get(path), "message_not_found")

    def test_delete_works_after_the_edit_window(
        self, clock: FakeClock, api: Api, chat: FakeThread
    ) -> None:
        sent = _send(api, chat, content="old")
        clock.advance(3600)
        ok(api.delete(f"/threads/{chat.thread_id}/messages/{sent['messageId']}"))

    def test_after_removal_from_the_chat_nothing_works(
        self, server: FakeAnarchyServer, api: Api, bot: FakeBot, chat: FakeThread
    ) -> None:
        sent = _send(api, chat, content="x")
        server.remove_bot_from_thread(bot, chat)
        path = f"/threads/{chat.thread_id}/messages/{sent['messageId']}"
        err(api.delete(path), "not_in_chat")
        err(api.patch(path, json={"removeButtons": True}), "not_in_chat")
        err(api.get(path), "not_in_chat")


class TestReadMessage:
    def test_own_message(self, api: Api, chat: FakeThread) -> None:
        sent = _send(api, chat, content="mine", buttons=[{"id": "a", "label": "A"}])
        msg = ok(api.get(f"/threads/{chat.thread_id}/messages/{sent['messageId']}"))["message"]
        assert msg["own"] is True
        assert msg["content"] == "mine"
        assert msg["buttons"] == [{"id": "a", "label": "A"}]
        assert msg["editedTime"] is None
        assert msg["author"]["nickname"] == "DJ"

    def test_own_photo_and_embed_carry_image_embed_and_text(
        self, api: Api, chat: FakeThread
    ) -> None:
        url = api.media()
        photo = _send(api, chat, image=url)
        got = ok(api.get(f"/threads/{chat.thread_id}/messages/{photo['messageId']}"))["message"]
        assert got["image"] == url
        card = _send(api, chat, content="txt", embed={"title": "t"})
        got = ok(api.get(f"/threads/{chat.thread_id}/messages/{card['messageId']}"))["message"]
        assert got["embed"] == {"title": "t"}
        assert got["text"] == "txt"

    def test_a_persons_message_after_the_bot_was_added(
        self, server: FakeAnarchyServer, api: Api, chat: FakeThread
    ) -> None:
        person = server.say(chat, server.create_user("Ana", role=101, level=7), "hola")
        msg = ok(api.get(f"/threads/{chat.thread_id}/messages/{person.message_id}"))["message"]
        assert msg["own"] is False
        assert msg["author"] == {
            "uid": msg["author"]["uid"],
            "nickname": "Ana",
            "role": 101,
            "level": 7,
        }
        assert "buttons" not in msg

    def test_messages_older_than_a_day_are_invisible(
        self, server: FakeAnarchyServer, clock: FakeClock, api: Api, chat: FakeThread
    ) -> None:
        person = server.say(chat, "Ana", "old")
        clock.advance(86_401)
        err(api.get(f"/threads/{chat.thread_id}/messages/{person.message_id}"), "message_not_found")

    def test_messages_from_before_the_bot_joined_are_invisible(
        self, server: FakeAnarchyServer, clock: FakeClock
    ) -> None:
        room = server.add_thread(title="Earlier")
        early = server.say(room, "Ana", "before")
        clock.advance(5)
        late_bot = server.create_bot(name="late")
        server.add_bot_to_thread(late_bot, room)
        client = Api(server, late_bot)
        err(
            client.get(f"/threads/{room.thread_id}/messages/{early.message_id}"),
            "message_not_found",
        )
        client.close()

    def test_community_bot_without_read_all_sees_only_mentions_and_replies(
        self,
        server: FakeAnarchyServer,
        community_bot: FakeBot,
        community_api: Api,
        chat: FakeThread,
    ) -> None:
        community_api.send(
            chat.thread_id, content="hi"
        )  # nothing to do with the check; ensures membership works
        plain = server.say(chat, "Ana", "just talking")
        command = server.say(chat, "Ana", "!play lofi")
        mention = server.say(chat, "Ana", "hey @radio", mentions=[community_bot.uid])
        own = community_api.send(chat.thread_id, content="mine").json()["message"]
        reply = server.say(chat, "Ana", "thanks", reply_to=own["messageId"])
        base = f"/threads/{chat.thread_id}/messages/"
        err(community_api.get(base + plain.message_id), "message_not_found")
        err(
            community_api.get(base + command.message_id), "message_not_found"
        )  # a command does not count
        assert (
            ok(community_api.get(base + mention.message_id))["message"]["content"] == "hey @radio"
        )
        assert ok(community_api.get(base + reply.message_id))["message"]["content"] == "thanks"
        assert ok(community_api.get(base + own["messageId"]))["message"]["own"] is True

    def test_community_bot_with_read_all_reads_everything(
        self,
        server: FakeAnarchyServer,
        community_bot: FakeBot,
        community_api: Api,
        chat: FakeThread,
    ) -> None:
        community_bot.read_all_messages = True
        plain = server.say(chat, "Ana", "just talking")
        assert ok(community_api.get(f"/threads/{chat.thread_id}/messages/{plain.message_id}"))

    def test_room_only_community_bot_reads_only_its_own(
        self, server: FakeAnarchyServer, community_bot: FakeBot, community_api: Api
    ) -> None:
        room = server.add_live_room()
        ok(community_api.post(f"/live-rooms/{room.thread_id}/join"))
        person = server.say(room.thread_id, "Ana", "!play")
        own = community_api.send(room.thread_id, content="in the room").json()["message"]
        err(
            community_api.get(f"/threads/{room.thread_id}/messages/{person.message_id}"),
            "message_not_found",
        )
        assert ok(community_api.get(f"/threads/{room.thread_id}/messages/{own['messageId']}"))
