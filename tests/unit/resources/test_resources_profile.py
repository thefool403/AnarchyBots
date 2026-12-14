"""Profile and gallery helpers: omitted-vs-null semantics, read-modify-write helpers, local validation."""

from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING, Any

import pytest
from rest_harness import ME_BODY, Script

from AnarchyBots import UNSET
from AnarchyBots.exceptions import InvalidGalleryError, ValidationError
from AnarchyBots.models import GalleryEntry, Profile, ProfileResult

if TYPE_CHECKING:
    from rest_harness import Api

PNG = (Path(__file__).parents[2] / "fixtures" / "images" / "tiny.png").read_bytes()
BOT = {k: v for k, v in ME_BODY["bot"].items() if k not in ("kind", "eventsMode")}


def profile_body(
    *gallery: tuple[str, str | None], bio: str | None = None, added: str | None = None
) -> dict[str, Any]:
    body: dict[str, Any] = {
        "bot": {**BOT, "icon": "https://media.example.test/media/icon.webp"},
        "profile": {
            "bio": bio,
            "cover": None,
            "backgroundColor": None,
            "accentColor": None,
            "coverAnimation": None,
            "gallery": [
                {
                    "url": f"https://media.example.test/media/{ref}.webp",
                    "refId": ref,
                    "caption": cap,
                }
                for ref, cap in gallery
            ],
        },
    }
    if added:
        body["added"] = {"url": f"https://media.example.test/media/{added}.webp", "refId": added}
    return body


async def test_get_reads_the_profile_with_an_empty_patch(api: Api, script: Script) -> None:
    script.push(profile_body(("g1", "Logo"), bio="hola"))
    profile = await api("profile.get")
    assert isinstance(profile, Profile)
    assert profile.bio == "hola"
    assert script.last.method == "PATCH"
    assert Script.path(script.last) == "/me"
    assert Script.json_body(script.last) == {}


async def test_update_distinguishes_omitted_from_null(api: Api, script: Script) -> None:
    script.push(profile_body(), times=3)
    await api("profile.update", name="DJ")
    assert Script.json_body(script.last) == {"name": "DJ"}
    await api("profile.update", status=None, accent_color="#5865F2")
    assert Script.json_body(script.last) == {"status": None, "accentColor": "#5865F2"}
    await api("profile.update", name=UNSET, bio="")  # UNSET == omitted; empty string is a value
    assert Script.json_body(script.last) == {"bio": ""}


async def test_update_without_any_field_is_an_error_not_a_silent_read(
    api: Api, script: Script
) -> None:
    with pytest.raises(ValidationError, match="nothing to update"):
        await api("profile.update")
    with pytest.raises(ValidationError):
        await api("profile.set_colors")
    assert script.requests == []


@pytest.mark.parametrize(
    ("dotted", "args", "kwargs", "wire"),
    [
        ("profile.set_name", ("DJ",), {}, {"name": "DJ"}),
        ("profile.set_status", ("Sonando: lofi",), {}, {"status": "Sonando: lofi"}),
        ("profile.clear_status", (), {}, {"status": None}),
        ("profile.set_command_prefix", ("$",), {}, {"commandPrefix": "$"}),
        ("profile.set_bio", ("hola [B]x[/B]",), {}, {"bio": "hola [B]x[/B]"}),
        ("profile.set_bio", (None,), {}, {"bio": None}),
        ("profile.set_colors", (), {"background": "#112233AA"}, {"backgroundColor": "#112233AA"}),
        ("profile.set_colors", (), {"accent": None}, {"accentColor": None}),
        ("profile.set_cover_animation", (["slow", "blur"],), {}, {"coverAnimation": "slow,blur"}),
        ("profile.set_cover_animation", ("none",), {}, {"coverAnimation": "none"}),
        ("profile.set_cover_animation", (None,), {}, {"coverAnimation": None}),
        ("profile.remove_cover", (), {}, {"cover": None}),
    ],
)
async def test_convenience_setters_send_exactly_one_field(
    dotted: str,
    args: tuple[Any, ...],
    kwargs: dict[str, Any],
    wire: dict[str, Any],
    api: Api,
    script: Script,
) -> None:
    script.push(profile_body())
    result = await api(dotted, *args, **kwargs)
    assert isinstance(result, ProfileResult)
    assert Script.json_body(script.last) == wire


@pytest.mark.parametrize(
    ("dotted", "args", "kwargs"),
    [
        ("profile.set_name", ("x" * 33,), {}),
        ("profile.set_status", ("x" * 41,), {}),
        ("profile.set_command_prefix", ("/",), {}),
        ("profile.set_command_prefix", ("!!!!",), {}),
        ("profile.set_bio", ("x" * 10_001,), {}),
        ("profile.set_colors", (), {"accent": "#12345678"}),
        ("profile.set_colors", (), {"background": "red"}),
        ("profile.set_cover_animation", ("fast",), {}),
        ("profile.update", (), {"cover": "https://x.test/c.png"}),
        ("profile.update", (), {"gallery": ["a", "a"]}),
    ],
)
async def test_local_validation_never_sends(
    dotted: str, args: tuple[Any, ...], kwargs: dict[str, Any], api: Api, script: Script
) -> None:
    with pytest.raises(ValidationError):
        await api(dotted, *args, **kwargs)
    assert script.requests == []


async def test_image_uploads_use_the_documented_routes_and_register_urls(
    api: Api, script: Script
) -> None:
    script.push(profile_body(("g1", None)), times=2)
    await api("profile.set_icon", PNG)
    assert (script.last.method, Script.path(script.last)) == ("PUT", "/me/icon")
    await api("profile.set_cover", PNG)
    assert (script.last.method, Script.path(script.last)) == ("PUT", "/me/cover")
    assert api.client.media.is_trusted("https://media.example.test/media/icon.webp")
    assert api.client.media.is_trusted("https://media.example.test/media/g1.webp")
    script.push(profile_body(("g1", None), ("g2", None), added="g2"))
    result = await api("profile.add_gallery_image", PNG)
    assert (script.last.method, Script.path(script.last)) == ("POST", "/me/gallery")
    assert result.added is not None
    assert result.added.ref_id == "g2"


async def test_a_profile_write_updates_the_cached_identity_but_keeps_kind(
    api: Api, script: Script
) -> None:
    script.push(ME_BODY)
    await api("me")
    body = profile_body()
    body["bot"]["name"] = "Renamed"
    script.push(body)
    await api("profile.set_name", "Renamed")
    identity = api.client.identity
    assert identity is not None
    assert identity.bot.name == "Renamed"
    assert identity.bot.kind == "developer"
    assert identity.bot.events_mode == "polling"


# ----------------------------------------------------------------------------- gallery helpers
GALLERY = (("a", "A cap"), ("b", None), ("c", "C cap"))


async def test_reorder_keeps_unlisted_images_after_the_listed_ones(
    api: Api, script: Script
) -> None:
    script.push(profile_body(*GALLERY))
    script.push(profile_body())
    await api("profile.reorder_gallery", ["c", "a"])
    assert [Script.json_body(r) for r in script.requests] == [
        {},
        {"gallery": [{"refId": "c"}, {"refId": "a"}, {"refId": "b"}]},
    ]


async def test_reorder_can_explicitly_drop_unlisted_images(api: Api, script: Script) -> None:
    script.push(profile_body(*GALLERY))
    script.push(profile_body())
    await api("profile.reorder_gallery", ["b"], drop_unlisted=True)
    assert Script.json_body(script.last) == {"gallery": [{"refId": "b"}]}


async def test_reorder_with_unknown_ref_id_fails_after_reading_but_before_writing(
    api: Api, script: Script
) -> None:
    script.push(profile_body(*GALLERY))
    with pytest.raises(ValidationError, match="unknown gallery refId"):
        await api("profile.reorder_gallery", ["zzz"])
    assert len(script.requests) == 1  # only the read


@pytest.mark.parametrize("bad", ["a", [1], [""], ["a", "a"]])
async def test_reorder_validates_its_argument_without_any_request(
    bad: Any, api: Api, script: Script
) -> None:
    with pytest.raises(ValidationError):
        await api("profile.reorder_gallery", bad)
    assert script.requests == []


async def test_set_caption_changes_one_caption_and_names_every_image(
    api: Api, script: Script
) -> None:
    script.push(profile_body(*GALLERY))
    script.push(profile_body())
    await api("profile.set_gallery_caption", "b", "new")
    assert Script.json_body(script.last) == {
        "gallery": [{"refId": "a"}, {"refId": "b", "caption": "new"}, {"refId": "c"}]
    }
    script.push(profile_body(*GALLERY))
    script.push(profile_body())
    await api("profile.set_gallery_caption", "a", None)  # null removes the caption
    assert Script.json_body(script.last)["gallery"][0] == {"refId": "a", "caption": None}


async def test_remove_gallery_image(api: Api, script: Script) -> None:
    script.push(profile_body(*GALLERY))
    script.push(profile_body())
    await api("profile.remove_gallery_image", "b")
    assert Script.json_body(script.last) == {"gallery": [{"refId": "a"}, {"refId": "c"}]}
    script.push(profile_body(*GALLERY))
    with pytest.raises(ValidationError):
        await api("profile.remove_gallery_image", "nope")


async def test_removing_the_last_image_sends_an_empty_gallery(api: Api, script: Script) -> None:
    script.push(profile_body(("only", None)))
    script.push(profile_body())
    await api("profile.remove_gallery_image", "only")
    assert Script.json_body(script.last) == {"gallery": []}


async def test_server_gallery_rejection_is_mapped(api: Api, script: Script) -> None:
    script.push_error("invalid_gallery", 400)
    with pytest.raises(InvalidGalleryError):
        await api("profile.update", gallery=[GalleryEntry(ref_id="x")])
