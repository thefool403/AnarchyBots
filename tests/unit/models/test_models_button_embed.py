"""Button and Embed builders: upstream limits, wire shapes (request vs stored), immutability."""

from __future__ import annotations

# ruff: noqa: PT018  (compound asserts keep related checks together)
from typing import Any

import pytest

from AnarchyBots.constants import Limits
from AnarchyBots.exceptions import ValidationError
from AnarchyBots.models import (
    Button,
    Embed,
    EmbedAuthor,
    EmbedField,
    EmbedFooter,
    MediaUpload,
    buttons_to_wire,
    coerce_buttons,
)

MEDIA_URL = "https://cdn.example.test/media/Qx7b2r1-640-480v2_00.webp"

# The embed of the upstream "Photos and embeds" example (request shape) ...
DOC_EMBED_REQUEST: dict[str, Any] = {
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
    "image": MEDIA_URL,
}
# ... and as stored by the server (``extensions.bot.embed``): ``image`` is an object.
DOC_EMBED_STORED: dict[str, Any] = {**DOC_EMBED_REQUEST, "image": {"url": MEDIA_URL}}


# --------------------------------------------------------------------------- Button
class TestButton:
    def test_wire_shape(self) -> None:
        assert Button(id="pause", label="Pause").to_wire() == {"id": "pause", "label": "Pause"}

    @pytest.mark.parametrize("button_id", ["a", "A", "0", "_", "-", "a-b_C9", "x" * 32])
    def test_valid_ids(self, button_id: str) -> None:
        assert Button(id=button_id, label="ok").id == button_id

    @pytest.mark.parametrize(
        "button_id", ["", "x" * 33, "a b", "a.b", "é", "a/b", "a\n", " a", "a!"]
    )
    def test_invalid_ids(self, button_id: str) -> None:
        with pytest.raises(ValidationError) as info:
            Button(id=button_id, label="ok")
        assert info.value.field == "id"

    def test_id_length_limit_is_reported(self) -> None:
        with pytest.raises(ValidationError) as info:
            Button(id="x" * 33, label="ok")
        assert info.value.limit == Limits.BUTTON_ID_MAX

    @pytest.mark.parametrize("length", [1, 2, 39, 40])
    def test_label_within_limit(self, length: int) -> None:
        assert len(Button(id="a", label="é" * length).label) == length

    @pytest.mark.parametrize("label", ["", "x" * 41])
    def test_label_out_of_range(self, label: str) -> None:
        with pytest.raises(ValidationError) as info:
            Button(id="a", label=label)
        assert info.value.field == "label"

    def test_unknown_key_rejected(self) -> None:
        with pytest.raises(ValidationError):
            Button(id="a", label="b", style="primary")

    def test_hashable_and_equal(self) -> None:
        assert Button(id="a", label="A") == Button(id="a", label="A")
        assert len({Button(id="a", label="A"), Button(id="a", label="A")}) == 1

    @pytest.mark.parametrize(
        "value",
        [Button(id="a", label="A"), {"id": "a", "label": "A"}, ("a", "A")],
    )
    def test_coerce(self, value: Any) -> None:
        assert Button.coerce(value) == Button(id="a", label="A")

    def test_coerce_revalidates_leniently_parsed_buttons(self) -> None:
        bad = Button.model_validate({"id": "bad id", "label": "x"}, context={"lenient": True})
        with pytest.raises(ValidationError):
            Button.coerce(bad)

    @pytest.mark.parametrize("value", [42, "ab", ("a",), ("a", "b", "c"), None])
    def test_coerce_rejects_garbage(self, value: Any) -> None:
        with pytest.raises(ValidationError):
            Button.coerce(value)


class TestCoerceButtons:
    def test_none_is_empty(self) -> None:
        assert coerce_buttons(None) == ()

    def test_mixed_inputs_and_wire(self) -> None:
        buttons = coerce_buttons([Button(id="a", label="A"), {"id": "b", "label": "B"}, ("c", "C")])
        assert [b.id for b in buttons] == ["a", "b", "c"]
        assert buttons_to_wire(buttons)[2] == {"id": "c", "label": "C"}

    def test_five_allowed_six_rejected(self) -> None:
        assert len(coerce_buttons([("a", "A")] * Limits.BUTTONS_MAX)) == 5
        with pytest.raises(ValidationError) as info:
            coerce_buttons([("a", "A")] * 6)
        assert info.value.field == "buttons"
        assert info.value.limit == Limits.BUTTONS_MAX

    def test_error_path_names_the_button(self) -> None:
        with pytest.raises(ValidationError) as info:
            coerce_buttons([("a", "A"), ("b c", "B")])
        assert info.value.field == "buttons.1.id"

    @pytest.mark.parametrize("value", ["abc", b"abc", {"id": "a"}, 5])
    def test_not_a_sequence(self, value: Any) -> None:
        with pytest.raises(ValidationError):
            coerce_buttons(value)


# --------------------------------------------------------------------------- Embed
class TestEmbedWireShapes:
    def test_doc_example_round_trips_in_request_shape(self) -> None:
        embed = Embed.model_validate(DOC_EMBED_REQUEST)
        assert embed.to_wire() == DOC_EMBED_REQUEST

    def test_doc_example_stored_shape_has_image_object(self) -> None:
        embed = Embed.model_validate(DOC_EMBED_STORED)  # parse accepts {"url": ...}
        assert embed.image == MEDIA_URL
        assert embed.to_wire()["image"] == MEDIA_URL
        assert embed.to_stored_wire() == DOC_EMBED_STORED

    def test_request_and_stored_parse_to_equal_models(self) -> None:
        assert Embed.model_validate(DOC_EMBED_REQUEST) == Embed.model_validate(DOC_EMBED_STORED)

    def test_inline_is_only_emitted_when_true(self) -> None:
        wire = (
            Embed(title="t")
            .add_field(name="a", value="b")
            .add_field(name="c", value="d", inline=True)
            .to_wire()
        )
        assert wire["fields"] == [
            {"name": "a", "value": "b"},
            {"name": "c", "value": "d", "inline": True},
        ]

    def test_none_and_empty_parts_are_omitted(self) -> None:
        assert Embed(title="only").to_wire() == {"title": "only"}

    def test_image_accepts_media_upload_object(self) -> None:
        assert Embed(image=MediaUpload(url=MEDIA_URL)).to_wire() == {"image": MEDIA_URL}

    def test_wire_is_json_serialisable(self) -> None:
        import json

        json.dumps(Embed.model_validate(DOC_EMBED_REQUEST).to_wire())


class TestEmbedBuilder:
    def test_fluent_example_from_the_spec(self) -> None:
        embed = (
            Embed(title="Music player")
            .set_description("Currently playing")
            .add_field(name="Queue", value="3 tracks")
            .set_footer("Anarchy Music Bot")
        )
        assert embed.to_wire() == {
            "title": "Music player",
            "description": "Currently playing",
            "footer": {"text": "Anarchy Music Bot"},
            "fields": [{"name": "Queue", "value": "3 tracks"}],
        }

    def test_setters_return_new_objects_and_leave_the_original_untouched(self) -> None:
        base = Embed(title="a")
        changed = base.set_title("b").set_url("https://example.test/x").set_color("#112233")
        assert base.title == "a" and base.url is None and base.color is None
        assert changed.title == "b"
        assert changed is not base

    def test_every_setter(self) -> None:
        embed = (
            Embed(title="t")
            .set_author("me")
            .set_footer("f")
            .set_image(MEDIA_URL)
            .set_color(0x5865F2)
            .set_description("d")
            .set_url("https://example.test/")
            .set_fields(
                [EmbedField(name="n", value="v"), {"name": "n2", "value": "v2", "inline": True}]
            )
        )
        assert embed.author == EmbedAuthor(name="me")
        assert embed.footer == EmbedFooter(text="f")
        assert embed.color == "#5865F2"
        assert len(embed.fields) == 2
        cleared = (
            embed.clear_fields().set_author(None).set_footer(None).set_image(None).set_url(None)
        )
        assert (
            cleared.fields == ()
            and cleared.author is None
            and cleared.footer is None
            and cleared.image is None
        )
        assert cleared.set_title(None).set_description("still ok").title is None

    def test_setters_revalidate(self) -> None:
        with pytest.raises(ValidationError):
            Embed(title="t").set_url("http://insecure.test")
        with pytest.raises(ValidationError):
            Embed(title="t").set_title(None)  # nothing left -> an embed needs content

    def test_hashable(self) -> None:
        assert hash(Embed(title="t").add_field(name="a", value="b")) == hash(
            Embed(title="t").add_field(name="a", value="b")
        )


class TestEmbedLimits:
    @pytest.mark.parametrize(
        ("field", "limit"),
        [
            ("title", Limits.EMBED_TITLE_MAX),
            ("description", Limits.EMBED_DESCRIPTION_MAX),
        ],
    )
    def test_text_boundaries(self, field: str, limit: int) -> None:
        assert len(getattr(Embed(**{field: "é" * limit}), field)) == limit
        with pytest.raises(ValidationError) as info:
            Embed(**{field: "é" * (limit + 1)})
        assert info.value.field == field
        assert info.value.limit == limit
        with pytest.raises(ValidationError):
            Embed(
                **{field: ""}, fields=[{"name": "n", "value": "v"}]
            )  # empty string is not "absent"

    def test_author_footer_boundaries(self) -> None:
        Embed(title="t", author=EmbedAuthor(name="a" * Limits.EMBED_AUTHOR_MAX))
        Embed(title="t", footer=EmbedFooter(text="f" * Limits.EMBED_FOOTER_MAX))
        with pytest.raises(ValidationError) as info:
            Embed(title="t").set_author("a" * (Limits.EMBED_AUTHOR_MAX + 1))
        assert info.value.field == "name"
        with pytest.raises(ValidationError) as info2:
            Embed(title="t", footer={"text": "f" * (Limits.EMBED_FOOTER_MAX + 1)})
        assert info2.value.field == "footer.text"

    def test_field_boundaries_and_paths(self) -> None:
        Embed(
            fields=[
                {
                    "name": "n" * Limits.EMBED_FIELD_NAME_MAX,
                    "value": "v" * Limits.EMBED_FIELD_VALUE_MAX,
                }
            ]
        )
        with pytest.raises(ValidationError) as info:
            Embed(fields=[{"name": "n", "value": "v"}, {"name": "n", "value": "v" * 501}])
        assert info.value.field == "fields.1.value"
        assert info.value.limit == Limits.EMBED_FIELD_VALUE_MAX
        with pytest.raises(ValidationError) as info2:
            Embed(fields=[{"name": "n" * 101, "value": "v"}])
        assert info2.value.field == "fields.0.name"

    def test_field_count(self) -> None:
        ten = [{"name": f"n{i}", "value": "v"} for i in range(Limits.EMBED_FIELDS_MAX)]
        assert len(Embed(fields=ten).fields) == 10
        with pytest.raises(ValidationError) as info:
            Embed(fields=[*ten, {"name": "x", "value": "y"}])
        assert info.value.field == "fields"
        assert info.value.limit == Limits.EMBED_FIELDS_MAX
        with pytest.raises(ValidationError):
            Embed(fields=ten).add_field(name="one", value="too many")

    @pytest.mark.parametrize(
        "url",
        [
            "http://x.test/",
            "ftp://x.test/",
            "javascript:alert(1)",
            "//x.test/",
            "https://",
            "https:///p",
            "https://x.test/a b",
            "https://x.test/\n",
        ],
    )
    def test_url_must_be_https(self, url: str) -> None:
        with pytest.raises(ValidationError) as info:
            Embed(title="t", url=url)
        assert info.value.field == "url"

    def test_url_length(self) -> None:
        ok = "https://x.test/" + "a" * (Limits.EMBED_URL_MAX - len("https://x.test/"))
        assert len(Embed(title="t", url=ok).url or "") == Limits.EMBED_URL_MAX
        with pytest.raises(ValidationError) as info:
            Embed(title="t", url=ok + "a")
        assert info.value.limit == Limits.EMBED_URL_MAX

    @pytest.mark.parametrize("color", ["#000000", "#FFFFFF", "#5865f2", "#5865F2"])
    def test_valid_colors(self, color: str) -> None:
        assert Embed(title="t", color=color).color == color

    @pytest.mark.parametrize(
        "color",
        ["red", "#fff", "#12345", "#1234567", "#12345678", "123456", "#GGGGGG", "", " #123456"],
    )
    def test_invalid_colors(self, color: str) -> None:
        with pytest.raises(ValidationError) as info:
            Embed(title="t", color=color)
        assert info.value.field == "color"

    @pytest.mark.parametrize(
        ("number", "text"), [(0, "#000000"), (0x5865F2, "#5865F2"), (0xFFFFFF, "#FFFFFF")]
    )
    def test_integer_colors(self, number: int, text: str) -> None:
        assert Embed(title="t", color=number).color == text

    @pytest.mark.parametrize("number", [-1, 0x1000000, True])
    def test_integer_colors_out_of_range(self, number: Any) -> None:
        with pytest.raises(ValidationError):
            Embed(title="t", color=number)

    def test_needs_title_description_field_or_image(self) -> None:
        with pytest.raises(ValidationError, match="at least one"):
            Embed()
        with pytest.raises(ValidationError):
            Embed(url="https://x.test/", color="#112233", footer=EmbedFooter(text="only a footer"))
        for ok in (
            Embed(title="t"),
            Embed(description="d"),
            Embed(fields=[{"name": "n", "value": "v"}]),
            Embed(image=MEDIA_URL),
        ):
            assert ok.to_wire()

    @pytest.mark.parametrize(
        "image", ["", "ftp://x.test/a.webp", "not a url", "https://x.test/a b", 5]
    )
    def test_bad_image_values(self, image: Any) -> None:
        with pytest.raises(ValidationError) as info:
            Embed(image=image)
        assert info.value.field == "image"


class TestEmbedCoerce:
    def test_accepts_embed_and_either_wire_shape(self) -> None:
        expected = Embed.model_validate(DOC_EMBED_REQUEST)
        assert Embed.coerce(expected) == expected
        assert Embed.coerce(DOC_EMBED_REQUEST) == expected
        assert Embed.coerce(DOC_EMBED_STORED) == expected

    def test_rejects_other_types(self) -> None:
        with pytest.raises(ValidationError):
            Embed.coerce("embed")  # type: ignore[arg-type]

    def test_revalidates_strictly(self) -> None:
        lenient = Embed.model_validate({"title": "t" * 500}, context={"lenient": True})
        with pytest.raises(ValidationError):
            Embed.coerce(lenient)
