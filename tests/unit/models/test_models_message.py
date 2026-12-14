"""Messages: response models (doc samples) and the send / edit request bodies."""

from __future__ import annotations

# ruff: noqa: PT018  (compound asserts keep related checks together)
from typing import Any

import pytest

from AnarchyBots.constants import Limits
from AnarchyBots.exceptions import ValidationError
from AnarchyBots.models import (
    Button,
    ChatMessage,
    EditMessageRequest,
    Embed,
    EventMessage,
    MediaUpload,
    Message,
    SendMessageRequest,
)
from AnarchyBots.utils.sentinel import UNSET

MEDIA_URL = "https://cdn.example.test/media/Qx7b2r1-640-480v2_00.webp"
BOT_ID = "6f1c2b9e-3d4a-4e5f-8a7b-1c2d3e4f5a6b"

TEXT_MESSAGE: dict[str, Any] = {  # POST send answer in the docs
    "messageId": "90211",
    "threadId": "48213",
    "uid": "b0715e2c-8a3f-4c6d-9e1b-2a3c4d5e6f70",
    "type": 0,
    "content": "¿Quién gana?",
    "createdTime": "2026-11-11T12:00:00.000Z",
    "mediaValue": None,
    "mediaType": 0,
    "extensions": {
        "bot": {
            "id": BOT_ID,
            "buttons": [{"id": "a", "label": "Equipo A"}, {"id": "b", "label": "Equipo B"}],
        }
    },
}
PHOTO_MESSAGE: dict[str, Any] = {
    **TEXT_MESSAGE,
    "content": None,
    "mediaValue": MEDIA_URL,
    "mediaType": 100,
    "extensions": {"bot": {"id": BOT_ID, "buttons": []}},
}
EMBED_MESSAGE: dict[str, Any] = {
    **TEXT_MESSAGE,
    "extensions": {
        "bot": {
            "id": BOT_ID,
            "buttons": [{"id": "otra", "label": "Otra partida"}],
            "embed": {
                "title": "Partida terminada",
                "fields": [{"name": "Puntos", "value": "12", "inline": True}],
                "image": {"url": MEDIA_URL},
            },
            "text": "Resultado:",
        }
    },
}
EDITED_MESSAGE: dict[str, Any] = {
    **TEXT_MESSAGE,
    "content": "Votación cerrada: gana A",
    "extensions": {"bot": {"id": BOT_ID, "buttons": []}, "editedTime": "2026-11-11T12:05:00.000Z"},
}
EVENT_MESSAGE: dict[str, Any] = {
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
}


class TestResponseModels:
    def test_text_message_with_buttons(self) -> None:
        message = Message.model_validate(TEXT_MESSAGE)
        assert message.message_id == "90211" and message.thread_id == "48213"
        assert [b.id for b in message.buttons] == ["a", "b"]
        assert message.embed is None and not message.is_photo and message.image_url is None
        assert message.edited_time is None
        assert (
            message.created_time is not None
            and message.created_time.utcoffset().total_seconds() == 0
        )  # type: ignore[union-attr]

    def test_photo_message(self) -> None:
        message = Message.model_validate(PHOTO_MESSAGE)
        assert message.is_photo and message.image_url == MEDIA_URL
        assert message.content is None and message.buttons == ()

    def test_embed_message_reads_the_stored_shape(self) -> None:
        message = Message.model_validate(EMBED_MESSAGE)
        assert message.embed is not None
        assert message.embed.image == MEDIA_URL  # unwrapped from {"url": ...}
        assert message.extensions is not None and message.extensions.bot is not None
        assert message.extensions.bot.text == "Resultado:"
        assert message.embed.to_stored_wire()["image"] == {"url": MEDIA_URL}

    def test_edited_message_exposes_edited_time(self) -> None:
        message = Message.model_validate(EDITED_MESSAGE)
        assert message.edited_time is not None and message.edited_time.minute == 5
        assert message.buttons == ()

    def test_new_upstream_fields_do_not_break_parsing(self) -> None:
        wire = {
            **TEXT_MESSAGE,
            "replyMessageId": "90210",
            "replyMessage": {"anything": 1},
            "surprise": [1],
        }
        wire["extensions"] = {**TEXT_MESSAGE["extensions"], "newExtension": {"x": 1}}
        message = Message.model_validate(wire)
        assert message.reply_message_id == "90210"
        assert message.reply_message == {"anything": 1}
        assert message.extras == {"surprise": [1]}
        assert message.extensions is not None and message.extensions.extras == {
            "newExtension": {"x": 1}
        }

    def test_message_ids_are_strings_even_when_upstream_sends_numbers(self) -> None:
        message = Message.model_validate({**TEXT_MESSAGE, "messageId": 90211, "threadId": 48213})
        assert (message.message_id, message.thread_id) == ("90211", "48213")

    def test_event_message(self) -> None:
        message = EventMessage.model_validate(EVENT_MESSAGE)
        assert message.author.role == 101 and message.author.is_staff
        assert message.author.level == 7
        assert (
            message.mentions == ()
            and message.reply_message_id is None
            and message.edited_time is None
        )

    def test_event_message_null_content_becomes_empty_string(self) -> None:
        assert EventMessage.model_validate({**EVENT_MESSAGE, "content": None}).content == ""

    def test_chat_message_for_own_message(self) -> None:
        wire = {
            **EVENT_MESSAGE,
            "own": True,
            "buttons": [{"id": "a", "label": "A"}],
            "editedTime": "2026-11-11T12:01:00Z",
        }
        message = ChatMessage.model_validate(wire)
        assert message.own and message.buttons == (Button(id="a", label="A"),)
        assert message.edited_time is not None

    def test_chat_message_of_an_embed(self) -> None:
        wire = {
            **EVENT_MESSAGE,
            "own": True,
            "embed": {"title": "t", "image": {"url": MEDIA_URL}},
            "text": "hi",
        }
        message = ChatMessage.model_validate(wire)
        assert (
            message.embed is not None and message.embed.image == MEDIA_URL and message.text == "hi"
        )

    def test_chat_message_of_someone_else(self) -> None:
        message = ChatMessage.model_validate({**EVENT_MESSAGE, "own": False})
        assert not message.own and message.buttons is None and message.embed is None


# --------------------------------------------------------------------------- SendMessageRequest
class TestSendMessageRequest:
    def test_text_only(self) -> None:
        assert SendMessageRequest(content="hola").to_wire() == {"content": "hola"}

    def test_doc_example_text_buttons_reply(self) -> None:
        request = SendMessageRequest(
            content="¿Quién gana?",
            buttons=[Button(id="a", label="Equipo A"), Button(id="b", label="Equipo B")],
            reply_message_id="90210",
        )
        assert request.to_wire() == {
            "content": "¿Quién gana?",
            "buttons": [{"id": "a", "label": "Equipo A"}, {"id": "b", "label": "Equipo B"}],
            "replyMessageId": "90210",
        }

    def test_photo_alone_with_reply(self) -> None:
        assert SendMessageRequest(image=MEDIA_URL, reply_message_id="1").to_wire() == {
            "replyMessageId": "1",
            "image": MEDIA_URL,
        }

    def test_embed_with_content_and_buttons(self) -> None:
        request = SendMessageRequest(
            content="Resultado:",
            embed=Embed(title="Partida terminada", image=MEDIA_URL),
            buttons=[Button(id="otra", label="Otra partida")],
        )
        assert request.to_wire() == {
            "content": "Resultado:",
            "buttons": [{"id": "otra", "label": "Otra partida"}],
            "embed": {"title": "Partida terminada", "image": MEDIA_URL},
        }

    def test_embed_only(self) -> None:
        assert SendMessageRequest(embed={"title": "t"}).to_wire() == {"embed": {"title": "t"}}

    def test_nothing_to_send(self) -> None:
        with pytest.raises(ValidationError, match="One of content, image or embed"):
            SendMessageRequest()
        with pytest.raises(ValidationError):
            SendMessageRequest(buttons=[Button(id="a", label="A")])

    @pytest.mark.parametrize(
        "extra",
        [
            {"content": "x"},
            {"embed": Embed(title="t")},
            {"buttons": [Button(id="a", label="A")]},
        ],
    )
    def test_photo_goes_alone(self, extra: dict[str, Any]) -> None:
        with pytest.raises(ValidationError, match="goes alone"):
            SendMessageRequest(image=MEDIA_URL, **extra)

    @pytest.mark.parametrize("length", [1, 1999, 2000])
    def test_content_boundaries(self, length: int) -> None:
        assert len(SendMessageRequest(content="é" * length).content or "") == length

    @pytest.mark.parametrize("content", ["", "x" * 2001])
    def test_content_out_of_range(self, content: str) -> None:
        with pytest.raises(ValidationError) as info:
            SendMessageRequest(content=content)
        assert info.value.field == "content"

    def test_content_limit_is_reported(self) -> None:
        with pytest.raises(ValidationError) as info:
            SendMessageRequest(content="x" * 2001)
        assert info.value.limit == Limits.MESSAGE_MAX_CHARS

    def test_button_count(self) -> None:
        five = [Button(id=f"b{i}", label="x") for i in range(5)]
        assert len(SendMessageRequest(content="x", buttons=five).buttons) == 5
        with pytest.raises(ValidationError) as info:
            SendMessageRequest(content="x", buttons=[*five, Button(id="b6", label="x")])
        assert info.value.field == "buttons" and info.value.limit == Limits.BUTTONS_MAX

    def test_button_error_path(self) -> None:
        with pytest.raises(ValidationError) as info:
            SendMessageRequest(
                content="x", buttons=[{"id": "a", "label": "A"}, {"id": "no good", "label": "B"}]
            )
        assert info.value.field == "buttons.1.id"

    def test_embed_error_path_is_nested(self) -> None:
        with pytest.raises(ValidationError) as info:
            SendMessageRequest(
                content="x", embed={"title": "t", "fields": [{"name": "n", "value": "v" * 501}]}
            )
        assert info.value.field == "embed.fields.0.value" or info.value.field == "fields.0.value"

    @pytest.mark.parametrize("reply", ["90210", 90210])
    def test_reply_id_normalised_to_string(self, reply: str | int) -> None:
        assert (
            SendMessageRequest(content="x", reply_message_id=reply).to_wire()["replyMessageId"]
            == "90210"
        )  # type: ignore[arg-type]

    @pytest.mark.parametrize("reply", ["", "9a", "../1", "1/2", -5, True, 1.5])
    def test_reply_id_must_be_digits(self, reply: Any) -> None:
        with pytest.raises(ValidationError) as info:
            SendMessageRequest(content="x", reply_message_id=reply)
        assert info.value.field == "reply_message_id"

    def test_unknown_key_rejected(self) -> None:
        with pytest.raises(ValidationError):
            SendMessageRequest(content="x", replyTo="1")

    def test_none_buttons_mapping_input(self) -> None:
        assert SendMessageRequest.model_validate({"content": "x", "buttons": None}).buttons == ()

    def test_image_accepts_media_upload(self) -> None:
        assert SendMessageRequest(image=MediaUpload(url=MEDIA_URL)).image == MEDIA_URL

    def test_image_must_be_a_url(self) -> None:
        with pytest.raises(ValidationError) as info:
            SendMessageRequest(image="C:/images/x.png")
        assert info.value.field == "image"

    def test_build_helper(self) -> None:
        request = SendMessageRequest.build(
            content="hi",
            buttons=[("a", "A"), {"id": "b", "label": "B"}],
            embed={"title": "t", "image": {"url": MEDIA_URL}},
            reply_to=90210,
        )
        assert request.to_wire() == {
            "content": "hi",
            "buttons": [{"id": "a", "label": "A"}, {"id": "b", "label": "B"}],
            "replyMessageId": "90210",
            "embed": {"title": "t", "image": MEDIA_URL},
        }

    def test_build_rejects_too_many_buttons(self) -> None:
        with pytest.raises(ValidationError):
            SendMessageRequest.build(content="x", buttons=[("a", "A")] * 6)


# --------------------------------------------------------------------------- EditMessageRequest
class TestEditMessageRequest:
    def test_doc_example(self) -> None:
        request = EditMessageRequest(content="Votación cerrada: gana A", remove_buttons=True)
        assert request.to_wire() == {"content": "Votación cerrada: gana A", "removeButtons": True}

    def test_remove_all_only(self) -> None:
        assert EditMessageRequest(remove_buttons=True).to_wire() == {"removeButtons": True}

    def test_remove_selected(self) -> None:
        assert EditMessageRequest(remove_buttons=["a", "b"]).to_wire() == {
            "removeButtons": ["a", "b"]
        }
        assert EditMessageRequest(remove_buttons=("a",)).to_wire() == {"removeButtons": ["a"]}

    def test_content_only(self) -> None:
        assert EditMessageRequest(content="new").to_wire() == {"content": "new"}

    def test_unset_is_omitted(self) -> None:
        assert EditMessageRequest(content="x", remove_buttons=UNSET).to_wire() == {"content": "x"}

    def test_needs_at_least_one(self) -> None:
        with pytest.raises(ValidationError, match="content and/or remove_buttons"):
            EditMessageRequest()
        with pytest.raises(ValidationError):
            EditMessageRequest(content=UNSET, remove_buttons=UNSET)

    @pytest.mark.parametrize("value", [False, [], (), "a", ["ok", "bad id"], [1], b"a"])
    def test_bad_remove_buttons(self, value: Any) -> None:
        with pytest.raises(ValidationError) as info:
            EditMessageRequest(remove_buttons=value)
        assert info.value.field == "remove_buttons"

    @pytest.mark.parametrize("content", ["", "x" * 2001, 5, None])
    def test_bad_content(self, content: Any) -> None:
        with pytest.raises(ValidationError) as info:
            EditMessageRequest(content=content)
        assert info.value.field == "content"

    def test_content_boundary(self) -> None:
        assert len(EditMessageRequest(content="x" * 2000).to_wire()["content"]) == 2000
