"""Property-based tests (Hypothesis): ids, limits, serialisation round trips, error payloads."""

from __future__ import annotations

# ruff: noqa: PT018  (compound asserts keep related checks together)
import json
import string
from typing import Any

import pydantic
import pytest
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

from AnarchyBots.constants import ALLOWED_PREFIX_SYMBOLS, BUTTON_ID_RE, Limits
from AnarchyBots.exceptions import ValidationError
from AnarchyBots.models import (
    ApiEnvelope,
    BotInfo,
    Button,
    Embed,
    EmbedField,
    Message,
    ProfileUpdate,
    SendMessageRequest,
    Thread,
)
from AnarchyBots.utils.sentinel import UNSET

settings.register_profile(
    "models", max_examples=150, deadline=None, suppress_health_check=[HealthCheck.too_slow]
)
settings.load_profile("models")

MEDIA_URL = "https://cdn.example.test/media/a.webp"

# Printable text without surrogates / NUL (what JSON can carry and chat can contain).
text = st.text(alphabet=st.characters(blacklist_categories=("Cs",), blacklist_characters="\x00"))
button_ids = st.text(
    alphabet=string.ascii_letters + string.digits + "_-", min_size=1, max_size=Limits.BUTTON_ID_MAX
)
hex_digits = "0123456789abcdefABCDEF"


def sized(max_size: int, *, min_size: int = 1) -> st.SearchStrategy[str]:
    return st.text(
        alphabet=st.characters(blacklist_categories=("Cs",), blacklist_characters="\x00"),
        min_size=min_size,
        max_size=max_size,
    )


# --------------------------------------------------------------------------- identifiers
@given(st.text(alphabet=string.digits, min_size=1, max_size=64))
def test_digit_strings_are_never_converted_to_numbers(value: str) -> None:
    assert Thread.model_validate({"threadId": value}).thread_id == value
    message = Message.model_validate({"messageId": value, "threadId": value})
    assert (message.message_id, message.thread_id) == (value, value)
    assert message.to_wire()["messageId"] == value


@given(st.integers(min_value=0, max_value=10**30))
def test_integer_ids_become_their_decimal_string(value: int) -> None:
    assert Thread.model_validate({"threadId": value}).thread_id == str(value)


@given(st.uuids())
def test_uuid_strings_survive_exactly(value: Any) -> None:
    for rendering in (str(value), str(value).upper()):
        assert (
            BotInfo.model_validate({"botId": rendering, "uid": rendering, "name": "x"}).bot_id
            == rendering
        )


# --------------------------------------------------------------------------- button limits
@given(button_ids, sized(Limits.BUTTON_LABEL_MAX))
def test_valid_buttons_round_trip(button_id: str, label: str) -> None:
    button = Button(id=button_id, label=label)
    assert Button.model_validate(button.to_wire()) == button
    assert json.loads(json.dumps(button.to_wire())) == button.to_wire()


@given(text.filter(lambda s: BUTTON_ID_RE.fullmatch(s) is None))
def test_invalid_button_ids_always_raise_sdk_error(button_id: str) -> None:
    with pytest.raises(ValidationError):
        Button(id=button_id, label="ok")


@given(st.integers(min_value=0, max_value=60))
def test_button_label_boundary(length: int) -> None:
    if 1 <= length <= Limits.BUTTON_LABEL_MAX:
        assert len(Button(id="a", label="x" * length).label) == length
    else:
        with pytest.raises(ValidationError):
            Button(id="a", label="x" * length)


# --------------------------------------------------------------------------- message boundaries
@given(st.integers(min_value=0, max_value=2100))
def test_message_content_boundary(length: int) -> None:
    ok = 1 <= length <= Limits.MESSAGE_MAX_CHARS
    if ok:
        assert len(SendMessageRequest(content="x" * length).to_wire()["content"]) == length
    else:
        with pytest.raises(ValidationError):
            SendMessageRequest(content="x" * length)


@given(st.integers(min_value=0, max_value=9))
def test_button_count_boundary(count: int) -> None:
    buttons = [Button(id=f"b{i}", label="x") for i in range(count)]
    if count <= Limits.BUTTONS_MAX:
        assert len(SendMessageRequest(content="x", buttons=buttons).buttons) == count
    else:
        with pytest.raises(ValidationError):
            SendMessageRequest(content="x", buttons=buttons)


# --------------------------------------------------------------------------- embed
embed_fields = st.builds(
    EmbedField,
    name=sized(Limits.EMBED_FIELD_NAME_MAX),
    value=sized(Limits.EMBED_FIELD_VALUE_MAX),
    inline=st.booleans(),
)
colors = st.text(alphabet=hex_digits, min_size=6, max_size=6).map(lambda h: f"#{h}")
https_urls = st.text(alphabet=string.ascii_lowercase + string.digits + "-_./", max_size=40).map(
    lambda p: "https://example.test/" + p
)

valid_embeds_safe = st.one_of(
    st.builds(Embed, title=sized(Limits.EMBED_TITLE_MAX)),
    st.builds(Embed, description=sized(Limits.EMBED_DESCRIPTION_MAX), color=colors),
    st.builds(
        Embed,
        fields=st.lists(embed_fields, min_size=1, max_size=Limits.EMBED_FIELDS_MAX),
        footer=st.builds(dict, text=sized(Limits.EMBED_FOOTER_MAX)),
    ),
    st.builds(
        Embed,
        image=st.just(MEDIA_URL),
        author=st.builds(dict, name=sized(Limits.EMBED_AUTHOR_MAX)),
        url=https_urls,
    ),
)


@given(valid_embeds_safe)
def test_embed_request_and_stored_shapes_round_trip(embed: Embed) -> None:
    request_wire = embed.to_wire()
    stored_wire = embed.to_stored_wire()
    assert Embed.model_validate(json.loads(json.dumps(request_wire))) == embed
    assert Embed.model_validate(json.loads(json.dumps(stored_wire))) == embed
    if embed.image:
        assert isinstance(request_wire["image"], str) and stored_wire["image"] == {
            "url": embed.image
        }


@given(st.integers(min_value=0, max_value=300), st.integers(min_value=0, max_value=2100))
def test_embed_text_boundaries(title_len: int, desc_len: int) -> None:
    title_ok = title_len <= Limits.EMBED_TITLE_MAX
    desc_ok = desc_len <= Limits.EMBED_DESCRIPTION_MAX
    kwargs: dict[str, Any] = {}
    if title_len:
        kwargs["title"] = "t" * title_len
    if desc_len:
        kwargs["description"] = "d" * desc_len
    expect_ok = (title_len or desc_len) and title_ok and desc_ok
    if expect_ok:
        assert Embed(**kwargs).to_wire()
    else:
        with pytest.raises(ValidationError):
            Embed(**kwargs)


@given(st.integers(min_value=0, max_value=15))
def test_embed_field_count_boundary(count: int) -> None:
    fields = [{"name": f"n{i}", "value": "v"} for i in range(count)]
    if 1 <= count <= Limits.EMBED_FIELDS_MAX:
        assert len(Embed(fields=fields).fields) == count
    else:
        with pytest.raises(ValidationError):
            Embed(fields=fields)


@given(
    st.text(alphabet=string.ascii_letters + string.digits + "#", max_size=10).filter(
        lambda s: not (len(s) == 7 and s[0] == "#" and all(c in hex_digits for c in s[1:]))
    )
)
def test_non_rrggbb_colors_are_rejected(color: str) -> None:
    with pytest.raises(ValidationError):
        Embed(title="t", color=color)


@given(st.text(max_size=30).filter(lambda s: not s.startswith("https://")))
def test_embed_url_must_start_with_https(url: str) -> None:
    with pytest.raises(ValidationError):
        Embed(title="t", url=url)


# --------------------------------------------------------------------------- profile
@given(st.text(alphabet=ALLOWED_PREFIX_SYMBOLS, min_size=1, max_size=Limits.PREFIX_MAX))
def test_every_documented_prefix_is_accepted(prefix: str) -> None:
    assert ProfileUpdate(command_prefix=prefix).to_wire() == {"commandPrefix": prefix}


@given(
    text.filter(
        lambda s: (
            not (1 <= len(s) <= Limits.PREFIX_MAX and all(c in ALLOWED_PREFIX_SYMBOLS for c in s))
        )
    )
)
def test_any_other_prefix_is_rejected(prefix: str) -> None:
    with pytest.raises(ValidationError):
        ProfileUpdate(command_prefix=prefix)


@given(st.text(alphabet=hex_digits, min_size=8, max_size=8).map(lambda h: f"#{h}"))
def test_rrggbbaa_only_for_background(color: str) -> None:
    assert ProfileUpdate(background_color=color).to_wire() == {"backgroundColor": color}
    with pytest.raises(ValidationError):
        ProfileUpdate(accent_color=color)


@given(
    st.fixed_dictionaries(
        {},
        optional={
            "name": sized(Limits.BOT_NAME_MAX),
            "status": st.none() | sized(Limits.STATUS_MAX),
            "bio": st.none() | st.text(max_size=200),
            "accent_color": st.none() | colors,
            "cover": st.none(),
        },
    )
)
def test_profile_update_omitted_versus_null(fields: dict[str, Any]) -> None:
    wire = ProfileUpdate(**fields).to_wire()
    renamed = {"accent_color": "accentColor"}
    assert set(wire) == {
        renamed.get(k, k) for k in fields
    }  # exactly what was supplied: omitted stays omitted
    assert all(wire[renamed.get(k, k)] == v for k, v in fields.items())  # None stays None (null)
    assert (
        ProfileUpdate(**fields, **{k: UNSET for k in ("name",) if k not in fields}).to_wire()
        == wire
    )


# --------------------------------------------------------------------------- error payloads, extras
json_scalars = (
    st.none()
    | st.booleans()
    | st.integers()
    | st.floats(allow_nan=False, allow_infinity=False)
    | st.text(max_size=20)
)
json_values = st.recursive(
    json_scalars,
    lambda c: st.lists(c, max_size=3) | st.dictionaries(st.text(max_size=8), c, max_size=3),
    max_leaves=8,
)


@given(
    st.fixed_dictionaries(
        {},
        optional={
            "anarchy:statuscode": json_values,
            "anarchy:timestamp": json_values,
            "anarchy:duration": json_values,
            "anarchy:message": json_values,
            "anarchy:error": json_values,
            "anarchy:field": json_values,
        },
    ),
    st.dictionaries(st.text(max_size=8), json_values, max_size=4),
)
def test_arbitrary_envelopes_either_parse_or_raise_pydantic_validation_error(
    env: dict[str, Any], body: dict[str, Any]
) -> None:
    try:
        envelope = ApiEnvelope.model_validate({**body, **env})
    except pydantic.ValidationError:
        return  # a structurally impossible envelope: the transport turns this into ProtocolError
    assert isinstance(envelope.is_error, bool)


@given(
    st.dictionaries(
        st.text(alphabet=string.ascii_letters, min_size=3, max_size=12).filter(
            lambda k: (
                k
                not in {
                    "threadId",
                    "ndcId",
                    "title",
                    "icon",
                    "addedTime",
                    "thread_id",
                    "ndc_id",
                    "added_time",
                }
            )
        ),
        json_values,
        min_size=1,
        max_size=5,
    )
)
def test_unknown_fields_are_preserved(extra: dict[str, Any]) -> None:
    thread = Thread.model_validate({"threadId": "1", **extra})
    assert thread.extras == extra
    wire = thread.to_wire()
    assert all(wire[k] == v for k, v in extra.items())
    assert Thread.model_validate(wire) == thread


@given(
    st.sampled_from(["developer", "community"]) | st.text(max_size=12),
    st.sampled_from(["polling", "webhook"]) | st.text(max_size=12),
)
def test_unknown_enum_values_never_break_parsing(kind: str, mode: str) -> None:
    bot = BotInfo.model_validate(
        {"botId": "b", "uid": "u", "name": "n", "kind": kind, "eventsMode": mode}
    )
    assert (bot.kind, bot.events_mode) == (kind, mode)
