"""Profile models: omitted-vs-null semantics, every validation rule, doc sample responses."""

from __future__ import annotations

# ruff: noqa: PT018  (compound asserts keep related checks together)
import json
from typing import Any

import pytest

from AnarchyBots.constants import Limits
from AnarchyBots.exceptions import ValidationError
from AnarchyBots.models import (
    GalleryAdded,
    GalleryEntry,
    GalleryItem,
    Profile,
    ProfileResult,
    ProfileUpdate,
    normalize_cover_animation,
)
from AnarchyBots.utils.sentinel import UNSET

DOC_PROFILE_RESPONSE: dict[str, Any] = {
    "bot": {
        "botId": "6f1c2b9e-3d4a-4e5f-8a7b-1c2d3e4f5a6b",
        "uid": "b0715e2c-8a3f-4c6d-9e1b-2a3c4d5e6f70",
        "name": "DJ",
        "webhookUrl": None,
        "status": 0,
        "ndcId": 12,
        "readAllMessages": False,
        "commandPrefix": "!",
        "statusText": None,
        "createdTime": "2026-11-11T12:00:00.000Z",
        "icon": "https://cdn.example.test/media/icon.webp",
    },
    "profile": {
        "bio": "Hola, soy DJ.\n[B]Comandos[/B]: !play, !stop\n[IMG=g7k2p9]",
        "cover": None,
        "backgroundColor": None,
        "accentColor": "#5865F2",
        "coverAnimation": "slow",
        "gallery": [
            {
                "url": "https://cdn.example.test/media/Pq81a.webp",
                "refId": "g7k2p9",
                "caption": "Logo",
            },
            {
                "url": "https://cdn.example.test/media/Lm02b.webp",
                "refId": "h1x0c3",
                "caption": None,
            },
        ],
    },
    "added": {"url": "https://cdn.example.test/media/Lm02b.webp", "refId": "h1x0c3"},
}


class TestOmittedVersusNull:
    def test_empty_update_is_an_empty_body(self) -> None:
        assert ProfileUpdate().to_wire() == {}

    def test_unset_is_never_sent(self) -> None:
        assert ProfileUpdate(name=UNSET, bio=UNSET, cover=UNSET).to_wire() == {}

    def test_none_is_sent_as_null_for_every_nullable_field(self) -> None:
        wire = ProfileUpdate(
            status=None,
            bio=None,
            background_color=None,
            accent_color=None,
            cover_animation=None,
            cover=None,
        ).to_wire()
        assert wire == {
            "status": None,
            "bio": None,
            "backgroundColor": None,
            "accentColor": None,
            "coverAnimation": None,
            "cover": None,
        }
        assert json.dumps(wire)  # serialisable

    def test_doc_example(self) -> None:
        update = ProfileUpdate(
            status="Sonando: lofi",
            bio="Hola, soy DJ.\n[B]Comandos[/B]: !play, !stop\n[IMG=g7k2p9]",
            accent_color="#5865F2",
            cover_animation="slow",
            gallery=[GalleryEntry(ref_id="g7k2p9", caption="Logo")],
        )
        assert update.to_wire() == {
            "status": "Sonando: lofi",
            "bio": "Hola, soy DJ.\n[B]Comandos[/B]: !play, !stop\n[IMG=g7k2p9]",
            "accentColor": "#5865F2",
            "coverAnimation": "slow",
            "gallery": [{"refId": "g7k2p9", "caption": "Logo"}],
        }

    def test_name_and_prefix_cannot_be_null(self) -> None:
        for field in ("name", "command_prefix"):
            with pytest.raises(ValidationError) as info:
                ProfileUpdate(**{field: None})
            assert info.value.field == field

    def test_gallery_caption_omitted_versus_null(self) -> None:
        wire = ProfileUpdate(
            gallery=[
                GalleryEntry(ref_id="a"),
                GalleryEntry(ref_id="b", caption=None),
                GalleryEntry(ref_id="c", caption="x"),
            ]
        ).to_wire()
        assert wire["gallery"] == [
            {"refId": "a"},
            {"refId": "b", "caption": None},
            {"refId": "c", "caption": "x"},
        ]

    def test_empty_gallery_removes_everything(self) -> None:
        assert ProfileUpdate(gallery=[]).to_wire() == {"gallery": []}


class TestFieldRules:
    @pytest.mark.parametrize("length", [1, 31, 32])
    def test_name_boundaries(self, length: int) -> None:
        assert len(ProfileUpdate(name="é" * length).to_wire()["name"]) == length

    @pytest.mark.parametrize("name", ["", "x" * 33])
    def test_name_out_of_range(self, name: str) -> None:
        with pytest.raises(ValidationError) as info:
            ProfileUpdate(name=name)
        assert info.value.field == "name"

    def test_status_boundaries(self) -> None:
        assert len(ProfileUpdate(status="s" * Limits.STATUS_MAX).to_wire()["status"]) == 40
        with pytest.raises(ValidationError) as info:
            ProfileUpdate(status="s" * 41)
        assert info.value.limit == Limits.STATUS_MAX

    def test_bio_boundaries_and_empty_bio_allowed(self) -> None:
        assert len(ProfileUpdate(bio="b" * Limits.BIO_MAX).to_wire()["bio"]) == 10000
        assert ProfileUpdate(bio="").to_wire() == {"bio": ""}
        with pytest.raises(ValidationError):
            ProfileUpdate(bio="b" * 10001)

    @pytest.mark.parametrize(
        "prefix", ["!", "$", "%", "&", "*", "+", "-", "=", "~", ">", ";", "!!", "!$%", ";>~"]
    )
    def test_valid_prefixes(self, prefix: str) -> None:
        assert ProfileUpdate(command_prefix=prefix).to_wire() == {"commandPrefix": prefix}

    @pytest.mark.parametrize("prefix", ["", "!!!!", "a", "1", " ", "/", "!a", "! ", "#", "@", "\\"])
    def test_invalid_prefixes(self, prefix: str) -> None:
        with pytest.raises(ValidationError) as info:
            ProfileUpdate(command_prefix=prefix)
        assert info.value.field == "command_prefix"

    @pytest.mark.parametrize("color", ["#000000", "#ABCDEF", "#abcdef", "#12345678", "#ABCDEF12"])
    def test_background_accepts_rrggbb_and_rrggbbaa(self, color: str) -> None:
        assert ProfileUpdate(background_color=color).to_wire() == {"backgroundColor": color}

    @pytest.mark.parametrize("color", ["#12345678", "#ABCDEF12"])
    def test_accent_rejects_alpha(self, color: str) -> None:
        with pytest.raises(ValidationError) as info:
            ProfileUpdate(accent_color=color)
        assert info.value.field == "accent_color"

    @pytest.mark.parametrize(
        "color", ["red", "#fff", "123456", "#12345", "#1234567", "#GGGGGG", "", 5]
    )
    def test_bad_colors(self, color: Any) -> None:
        for field in ("background_color", "accent_color"):
            with pytest.raises(ValidationError) as info:
                ProfileUpdate(**{field: color})
            assert info.value.field == field

    @pytest.mark.parametrize(
        ("given", "wire"),
        [
            ("none", "none"),
            ("slow", "slow"),
            ("slow,blur", "slow,blur"),
            ("slow, blur", "slow,blur"),
            (("slow", "blur"), "slow,blur"),
            (["none"], "none"),
            ("blur", "blur"),
            (None, None),
        ],
    )
    def test_cover_animation(self, given: Any, wire: str | None) -> None:
        assert normalize_cover_animation(given) == wire
        assert ProfileUpdate(cover_animation=given).to_wire() == {"coverAnimation": wire}

    @pytest.mark.parametrize(
        "given", ["fast", "", "slow,slow", "none,slow", [], ["slow", "zoom"], 5, b"slow"]
    )
    def test_bad_cover_animation(self, given: Any) -> None:
        with pytest.raises(ValidationError) as info:
            ProfileUpdate(cover_animation=given)
        assert info.value.field == "cover_animation"

    def test_cover_can_only_be_removed_here(self) -> None:
        assert ProfileUpdate(cover=None).to_wire() == {"cover": None}
        with pytest.raises(ValidationError, match="PUT /me/cover"):
            ProfileUpdate(cover="https://x.test/c.webp")

    def test_gallery_inputs(self) -> None:
        update = ProfileUpdate(
            gallery=[
                "a",
                {"refId": "b", "caption": "B"},
                {"ref_id": "c"},
                GalleryEntry(ref_id="d", caption=None),
            ]
        )
        assert update.to_wire()["gallery"] == [
            {"refId": "a"},
            {"refId": "b", "caption": "B"},
            {"refId": "c"},
            {"refId": "d", "caption": None},
        ]

    def test_gallery_limits(self) -> None:
        assert (
            len(
                ProfileUpdate(gallery=[f"r{i}" for i in range(Limits.GALLERY_MAX)]).to_wire()[
                    "gallery"
                ]
            )
            == 50
        )
        with pytest.raises(ValidationError) as info:
            ProfileUpdate(gallery=[f"r{i}" for i in range(Limits.GALLERY_MAX + 1)])
        assert info.value.field == "gallery" and info.value.limit == Limits.GALLERY_MAX

    def test_gallery_names_each_ref_once(self) -> None:
        with pytest.raises(ValidationError, match="only once"):
            ProfileUpdate(gallery=["a", "b", "a"])

    def test_caption_limit_and_error_path(self) -> None:
        GalleryEntry(ref_id="a", caption="c" * Limits.CAPTION_MAX)
        with pytest.raises(ValidationError) as info:
            ProfileUpdate(gallery=["ok", {"ref_id": "a", "caption": "c" * 201}])
        assert info.value.field == "gallery.1.caption"
        assert info.value.limit == Limits.CAPTION_MAX

    @pytest.mark.parametrize("entry", [5, None, 1.5, ["a"]])
    def test_bad_gallery_entries(self, entry: Any) -> None:
        with pytest.raises(ValidationError):
            ProfileUpdate(gallery=[entry])

    @pytest.mark.parametrize("gallery", ["abc", b"abc", {"refId": "a"}, 5, None])
    def test_gallery_must_be_a_sequence(self, gallery: Any) -> None:
        with pytest.raises(ValidationError) as info:
            ProfileUpdate(gallery=gallery)
        assert info.value.field == "gallery"

    def test_gallery_entry_requires_ref_id(self) -> None:
        with pytest.raises(ValidationError):
            GalleryEntry(ref_id="")
        with pytest.raises(ValidationError):
            GalleryEntry(ref_id=5)  # type: ignore[arg-type]

    def test_unknown_field_rejected(self) -> None:
        with pytest.raises(ValidationError):
            ProfileUpdate(avatar="x")

    def test_string_fields_do_not_coerce_numbers(self) -> None:
        with pytest.raises(ValidationError):
            ProfileUpdate(bio=123)


class TestResponses:
    def test_doc_profile_answer(self) -> None:
        result = ProfileResult.model_validate(DOC_PROFILE_RESPONSE)
        assert result.bot.name == "DJ" and result.bot.kind is None  # kind is only on GET /me
        assert result.profile.accent_color == "#5865F2" and result.profile.cover is None
        assert result.profile.gallery_ref_ids() == ("g7k2p9", "h1x0c3")
        assert result.profile.gallery[0] == GalleryItem(
            url="https://cdn.example.test/media/Pq81a.webp", ref_id="g7k2p9", caption="Logo"
        )
        assert result.profile.gallery[1].caption is None
        assert result.added == GalleryAdded(
            url="https://cdn.example.test/media/Lm02b.webp", ref_id="h1x0c3"
        )

    def test_added_is_optional(self) -> None:
        wire = {k: v for k, v in DOC_PROFILE_RESPONSE.items() if k != "added"}
        assert ProfileResult.model_validate(wire).added is None

    def test_profile_defaults_and_unknown_fields(self) -> None:
        profile = Profile.model_validate({"coverBlur": 3})
        assert profile.gallery == () and profile.bio is None
        assert profile.extras == {"coverBlur": 3}
