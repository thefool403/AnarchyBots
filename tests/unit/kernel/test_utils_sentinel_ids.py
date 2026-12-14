"""``UNSET`` sentinel and identifier / path helpers (incl. Hypothesis properties)."""

from __future__ import annotations

import copy
import pickle
import uuid
from urllib.parse import unquote

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st
from pydantic import BaseModel, ConfigDict

from AnarchyBots.constants import IDEMPOTENCY_KEY_RE
from AnarchyBots.exceptions import ValidationError
from AnarchyBots.utils.ids import (
    new_idempotency_key,
    normalize_numeric_id,
    normalize_uuid,
    path_segment,
    validate_idempotency_key,
)
from AnarchyBots.utils.sentinel import UNSET, Omittable, _Unset, is_set


# --------------------------------------------------------------------------- UNSET
def test_unset_is_a_falsy_singleton() -> None:
    assert repr(UNSET) == "UNSET"
    assert not UNSET
    assert _Unset() is UNSET
    assert copy.copy(UNSET) is UNSET
    assert copy.deepcopy({"k": UNSET})["k"] is UNSET
    assert pickle.loads(pickle.dumps(UNSET)) is UNSET  # noqa: S301 - our own sentinel


def test_unset_differs_from_none_and_falsy_values() -> None:
    assert UNSET is not None
    assert is_set(None)
    assert is_set(0)
    assert is_set("")
    assert is_set(False)
    assert not is_set(UNSET)


def test_omittable_alias_is_subscriptable() -> None:
    alias = Omittable[int]
    assert int in alias.__args__
    assert _Unset in alias.__args__


def test_unset_works_as_a_pydantic_field_type() -> None:
    class Patch(BaseModel):
        model_config = ConfigDict(arbitrary_types_allowed=False)
        status: str | _Unset | None = UNSET

    assert Patch().status is UNSET
    assert Patch(status=None).status is None
    assert Patch(status="x").status == "x"
    assert Patch(status=UNSET).status is UNSET


# --------------------------------------------------------------------------- numeric ids
@pytest.mark.parametrize(
    "value",
    ["0", "1", "48213", "90211", "00012", "9" * 32, "1" * 19, "12345678901234567890123456789012"],
)
def test_numeric_ids_are_kept_verbatim(value: str) -> None:
    assert normalize_numeric_id(value, name="thread_id") == value


def test_int_is_accepted_and_stringified() -> None:
    assert normalize_numeric_id(48213, name="thread_id") == "48213"
    assert normalize_numeric_id(2**70, name="thread_id") == str(2**70)


def test_ids_beyond_js_safe_integers_are_not_rounded() -> None:
    big = "9007199254740993"  # 2**53 + 1: float(big) would round it
    assert normalize_numeric_id(big, name="x") == big


@pytest.mark.parametrize(
    "bad",
    [
        "",
        " ",
        " 1",
        "1 ",
        "1\n",
        "-1",
        "+1",
        "1.0",
        "1e3",
        "abc",
        "../1",
        "1/2",
        "١٢٣",
        "1" * 33,
        True,
        False,
        1.5,
        None,
        b"1",
        [1],
        -5,
    ],
)
def test_bad_numeric_ids_are_rejected(bad: object) -> None:
    with pytest.raises(ValidationError) as info:
        normalize_numeric_id(bad, name="thread_id")  # type: ignore[arg-type]
    assert info.value.field == "thread_id"


@settings(max_examples=200)
@given(st.text(alphabet="0123456789", min_size=1, max_size=32))
def test_property_valid_numeric_ids_round_trip_unchanged(value: str) -> None:
    assert normalize_numeric_id(value, name="x") == value


@settings(max_examples=300)
@given(st.text(max_size=40))
def test_property_numeric_ids_either_valid_or_validation_error(value: str) -> None:
    try:
        out = normalize_numeric_id(value, name="x")
    except ValidationError:
        assert not (value.isascii() and value.isdigit() and 1 <= len(value) <= 32)
    else:
        assert out == value
        assert value.isascii()
        assert value.isdigit()


# --------------------------------------------------------------------------- uuid
def test_uuid_is_canonicalised_to_lower_case() -> None:
    raw = "6F1C2B9E-3D4A-4E5F-8A7B-1C2D3E4F5A6B"
    assert normalize_uuid(raw, name="bot_id") == raw.lower()
    value = uuid.UUID(raw)
    assert normalize_uuid(value, name="bot_id") == str(value)


@pytest.mark.parametrize(
    "bad",
    [
        "",
        "6f1c2b9e3d4a4e5f8a7b1c2d3e4f5a6b",
        "{6f1c2b9e-3d4a-4e5f-8a7b-1c2d3e4f5a6b}",
        "urn:uuid:6f1c2b9e-3d4a-4e5f-8a7b-1c2d3e4f5a6b",
        "6f1c2b9e-3d4a-4e5f-8a7b-1c2d3e4f5a6",
        "g" * 8 + "-3d4a-4e5f-8a7b-1c2d3e4f5a6b",
        "6f1c2b9e-3d4a-4e5f-8a7b-1c2d3e4f5a6b\n",
        5,
        None,
    ],
)
def test_bad_uuids_are_rejected(bad: object) -> None:
    with pytest.raises(ValidationError):
        normalize_uuid(bad, name="bot_id")  # type: ignore[arg-type]


@settings(max_examples=100)
@given(st.uuids())
def test_property_any_uuid_round_trips(value: uuid.UUID) -> None:
    assert normalize_uuid(str(value).upper(), name="x") == str(value)


# --------------------------------------------------------------------------- idempotency keys
def test_new_keys_are_valid_unique_and_32_hex() -> None:
    keys = {new_idempotency_key() for _ in range(500)}
    assert len(keys) == 500
    for key in keys:
        assert len(key) == 32
        assert IDEMPOTENCY_KEY_RE.fullmatch(key)
        int(key, 16)


@pytest.mark.parametrize("key", ["k", "pedido-42", "A_b-9", "x" * 64])
def test_valid_idempotency_keys(key: str) -> None:
    assert validate_idempotency_key(key) == key


@pytest.mark.parametrize(
    "key", ["", "x" * 65, "has space", "tab\t", "new\n", "k:1", "é", None, 7, b"abc"]
)
def test_invalid_idempotency_keys(key: object) -> None:
    with pytest.raises(ValidationError) as info:
        validate_idempotency_key(key)
    assert info.value.field == "idempotency_key"


@settings(max_examples=300)
@given(st.text(max_size=80))
def test_property_idempotency_key_validation_matches_the_documented_charset(key: str) -> None:
    documented = 1 <= len(key) <= 64 and all(
        ch in "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789_-" for ch in key
    )
    try:
        validate_idempotency_key(key)
    except ValidationError:
        assert not documented
    else:
        assert documented


# --------------------------------------------------------------------------- path segments
def test_path_segment_encodes_reserved_characters() -> None:
    assert path_segment("48213") == "48213"
    assert path_segment("a/b") == "a%2Fb"
    assert path_segment("a?b#c") == "a%3Fb%23c"
    assert path_segment("a b") == "a%20b"
    assert path_segment("a%b") == "a%25b"
    assert path_segment("a\\b") == "a%5Cb"
    assert path_segment("ñ") == "%C3%B1"


@pytest.mark.parametrize(
    "bad", ["", ".", "..", "a\x00b", "a\nb", "a\x7fb", "x" * 257, None, 5, b"x"]
)
def test_path_segment_rejects_dangerous_values(bad: object) -> None:
    with pytest.raises(ValidationError):
        path_segment(bad)  # type: ignore[arg-type]


@pytest.mark.parametrize(
    "sneaky", ["../me", "..%2f..", "a/../b", "%2e%2e", "48213/messages", "x?y=1"]
)
def test_path_segment_never_lets_a_value_escape_its_slot(sneaky: str) -> None:
    out = path_segment(sneaky)
    assert "/" not in out
    assert "?" not in out
    assert "#" not in out
    assert unquote(out) == sneaky


@settings(max_examples=300)
@given(
    st.text(max_size=60).filter(
        lambda s: s not in {"", ".", ".."} and all(0x20 <= ord(c) != 0x7F for c in s)
    )
)
def test_property_path_segment_is_a_single_decodable_segment(value: str) -> None:
    out = path_segment(value)
    assert "/" not in out
    assert "?" not in out
    assert "#" not in out
    assert " " not in out
    assert unquote(out) == value
