"""Unit and property tests for the shared storage validators."""

from __future__ import annotations

import math

import pytest
from hypothesis import given
from hypothesis import strategies as st

from AnarchyBots.exceptions import ValidationError
from AnarchyBots.storage import _validate as v


@pytest.mark.parametrize(
    "good",
    ["6f1c2b9e-3d4a-4e5f-8a7b-1c2d3e4f5a6b", "bot_1", "A.b-c", "0", "x" * 128],
)
def test_bot_id_accepts_uuid_like_values(good: str) -> None:
    assert v.validate_bot_id(good) == good


@pytest.mark.parametrize("bad", ["", "-x", ".x", "a:b", "a b", "a{b", "a*", "x" * 129, "é", "a\n"])
def test_bot_id_rejects_unsafe_values(bad: str) -> None:
    with pytest.raises(ValidationError):
        v.validate_bot_id(bad)


@pytest.mark.parametrize("bad", [None, 5, b"abc", ["a"]])
def test_non_strings_are_rejected(bad: object) -> None:
    for fn in (v.validate_bot_id, v.validate_cursor, v.validate_event_id, v.validate_name):
        with pytest.raises(ValidationError):
            fn(bad)  # type: ignore[arg-type]


def test_namespace_matches_storage_config_charset() -> None:
    assert v.validate_namespace("anarchy") == "anarchy"
    assert v.validate_namespace("a.b_c-d") == "a.b_c-d"
    for bad in ("", "a:b", "a b", "x" * 65, "a*"):
        with pytest.raises(ValidationError):
            v.validate_namespace(bad)


def test_ttl_rules() -> None:
    assert v.validate_ttl(None) is None
    assert v.validate_ttl(5) == 5.0
    assert v.validate_required_ttl(0.5) == 0.5
    with pytest.raises(ValidationError):
        v.validate_ttl(None, allow_none=False)
    for bad in (0, -1, math.nan, math.inf, v.MAX_LEASE_TTL + 1, True, "1"):
        with pytest.raises(ValidationError):
            v.validate_ttl(bad)  # type: ignore[arg-type]


def test_payload_normalisation() -> None:
    assert v.validate_payload("é", max_bytes=10) == "é".encode()
    assert v.validate_payload(bytearray(b"ab"), max_bytes=10) == b"ab"
    assert v.validate_payload(memoryview(b"ab"), max_bytes=10) == b"ab"
    with pytest.raises(ValidationError):
        v.validate_payload(b"abc", max_bytes=2)
    with pytest.raises(ValidationError):
        v.validate_payload("", max_bytes=2)
    with pytest.raises(ValidationError):
        v.validate_payload(5, max_bytes=2)  # type: ignore[arg-type]


def test_receipts_validation() -> None:
    assert v.validate_receipts(["1", "00000000000000000002"]) == ["1", "00000000000000000002"]
    assert v.validate_receipts(("a",)) == ["a"]
    for bad in ("abc", b"abc", 5, [1], ["a b"], ["x" * 65]):
        with pytest.raises(ValidationError):
            v.validate_receipts(bad)  # type: ignore[arg-type]


def test_limit_and_state_value() -> None:
    assert v.validate_limit(5) == 5
    for bad in (0, 1001, True, 1.5):
        with pytest.raises(ValidationError):
            v.validate_limit(bad)  # type: ignore[arg-type]
    assert v.validate_state_value("ok") == "ok"
    with pytest.raises(ValidationError):
        v.validate_state_value(5)  # type: ignore[arg-type]


def test_validation_errors_never_echo_the_offending_value() -> None:
    secret = "anb_super_secret_token_value!"
    with pytest.raises(ValidationError) as exc:
        v.validate_bot_id(secret)
    assert secret not in str(exc.value)
    assert exc.value.field == "bot_id"


@given(st.text(max_size=200))
def test_property_accepted_bot_ids_contain_no_separator_or_glob(value: str) -> None:
    try:
        out = v.validate_bot_id(value)
    except ValidationError:
        return
    assert out == value
    assert not set(out) & set(":{}*?[]\\/ \n\r\t\x00")
    assert 1 <= len(out) <= 128


@given(st.text(max_size=200))
def test_property_accepted_cursors_are_printable_ascii_without_space(value: str) -> None:
    try:
        out = v.validate_cursor(value)
    except ValidationError:
        return
    assert out.isascii()
    assert out.isprintable()
    assert " " not in out


def test_event_id_rules() -> None:
    assert v.validate_event_id("7c8d9e0f-1a2b-4c3d-8e4f-000000000001")
    for bad in ("", "a b", "x" * 129, "a/b"):
        with pytest.raises(ValidationError):
            v.validate_event_id(bad)
