"""SecretToken, token validation and the Authorization header."""

from __future__ import annotations

import copy
import hmac
import logging
import pickle
import string

import pytest
from hypothesis import given
from hypothesis import strategies as st
from pydantic import BaseModel

from AnarchyBots.auth import (
    SecretToken,
    authorization_header,
    looks_like_bot_token,
    validate_token,
)
from AnarchyBots.exceptions import ConfigurationError

TOKEN = "anb_test_0123456789abcdef0123456789abcdef"
PRINTABLE_NO_SPACE = [c for c in string.printable if c.isprintable() and not c.isspace()]


# --------------------------------------------------------------------------- never revealing


def test_repr_str_format_never_show_the_secret() -> None:
    token = SecretToken(TOKEN)
    expected = "SecretToken('anb_…***')"
    assert repr(token) == expected
    assert str(token) == expected
    assert f"{token}" == expected
    assert f"{token!r}" == expected
    assert f"{token:>40}".strip() == expected
    assert "%s" % token == expected  # noqa: UP031 - exercising %-formatting on purpose
    assert "%r" % token == expected  # noqa: UP031
    assert "{}".format(token) == expected  # noqa: UP032
    assert TOKEN not in repr([token]) + repr({"k": token}) + repr((token,))
    assert "0123456789" not in repr(token)


def test_token_without_documented_prefix_is_fully_masked() -> None:
    token = SecretToken("some-other-format-token")
    assert repr(token) == "SecretToken('***')"
    assert "other" not in repr(token)


def test_reveal_returns_the_raw_token() -> None:
    assert SecretToken(TOKEN).reveal() == TOKEN


def test_fingerprint_is_short_stable_and_not_the_token() -> None:
    a, b = SecretToken(TOKEN), SecretToken(TOKEN)
    assert a.fingerprint == b.fingerprint
    assert len(a.fingerprint) == 8
    assert a.fingerprint not in TOKEN
    assert SecretToken("anb_other_token_value").fingerprint != a.fingerprint


def test_logging_a_token_does_not_leak(caplog: pytest.LogCaptureFixture) -> None:
    token = SecretToken(TOKEN)
    with caplog.at_level(logging.DEBUG):
        logging.getLogger("t").info("token=%s repr=%r obj=%s", token, token, [token])
    assert TOKEN not in caplog.text


def test_exception_messages_never_contain_the_token() -> None:
    with pytest.raises(ConfigurationError) as exc_info:
        SecretToken(TOKEN + " ")
    assert TOKEN not in str(exc_info.value)
    assert TOKEN not in repr(exc_info.value)


def test_vars_and_dir_do_not_expose_a_dict() -> None:
    token = SecretToken(TOKEN)
    assert not hasattr(token, "__dict__")
    assert token.__slots__ == ("_digest", "_value")


# ------------------------------------------------------------------- immutability / copy / pickle


def test_token_is_immutable() -> None:
    token = SecretToken(TOKEN)
    with pytest.raises(AttributeError, match="immutable"):
        token._value = "x"  # type: ignore[misc]
    with pytest.raises(AttributeError, match="immutable"):
        token.new_attr = 1  # type: ignore[attr-defined]
    with pytest.raises(AttributeError, match="immutable"):
        del token._value
    assert token.reveal() == TOKEN


def test_copy_and_deepcopy_return_the_same_immutable_object() -> None:
    token = SecretToken(TOKEN)
    assert copy.copy(token) is token
    assert copy.deepcopy(token) is token
    assert copy.deepcopy({"t": token})["t"] is token


@pytest.mark.parametrize("protocol", range(pickle.HIGHEST_PROTOCOL + 1))
def test_pickling_is_refused(protocol: int) -> None:
    with pytest.raises(TypeError, match="cannot be pickled"):
        pickle.dumps(SecretToken(TOKEN), protocol=protocol)


# --------------------------------------------------------------------------- equality / hashing


def test_equality_is_by_value_and_only_between_tokens() -> None:
    a, b, c = SecretToken(TOKEN), SecretToken(TOKEN), SecretToken(TOKEN + "x")
    assert a == b
    assert a != c
    assert a != TOKEN  # never equal to a bare string (avoids accidental plaintext comparison)
    assert a != TOKEN
    assert a != object()
    assert (a == 5) is False


def test_equality_uses_a_constant_time_comparison(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[tuple[bytes, bytes]] = []
    real = hmac.compare_digest

    def spy(x: bytes, y: bytes) -> bool:
        calls.append((x, y))
        return real(x, y)

    monkeypatch.setattr("AnarchyBots.auth.hmac.compare_digest", spy)
    assert SecretToken(TOKEN) == SecretToken(TOKEN)
    assert calls == [(TOKEN.encode(), TOKEN.encode())]


def test_hash_is_stable_within_a_process_and_usable_in_sets() -> None:
    a, b = SecretToken(TOKEN), SecretToken(TOKEN)
    assert hash(a) == hash(b)
    assert len({a, b, SecretToken("anb_a_different_token")}) == 2
    assert hash(a) != hash(TOKEN)  # the hash is keyed, not the string hash


# --------------------------------------------------------------------------- validation


@pytest.mark.parametrize(
    ("bad", "fragment"),
    [
        ("", "empty"),
        ("x" * 513, "longer than 512"),
        ("has space", "printable ASCII"),
        (" lead", "printable ASCII"),
        ("trail ", "printable ASCII"),
        ("tab\there", "printable ASCII"),
        ("new\nline", "printable ASCII"),
        ("trailing-newline\n", "printable ASCII"),
        ("car\rriage", "printable ASCII"),
        ("nul\x00byte", "printable ASCII"),
        ("del\x7fchar", "printable ASCII"),
        ("naïve", "printable ASCII"),
        ("emoji😀", "printable ASCII"),
        ("anb_x\r\nX-Injected: 1", "printable ASCII"),
    ],
)
def test_invalid_tokens_are_rejected_without_echoing_them(bad: str, fragment: str) -> None:
    with pytest.raises(ConfigurationError, match=fragment) as exc_info:
        validate_token(bad)
    if len(bad) > 3:
        assert bad not in str(exc_info.value)


@pytest.mark.parametrize("bad", [None, 123, b"anb_bytes", ["anb_x"], object()])
def test_non_string_tokens_are_rejected(bad: object) -> None:
    with pytest.raises(ConfigurationError, match="must be a string"):
        validate_token(bad)  # type: ignore[arg-type]


def test_boundary_lengths() -> None:
    assert validate_token("a").reveal() == "a"
    assert len(validate_token("a" * 512).reveal()) == 512


def test_prefix_is_not_enforced_but_is_advisory() -> None:
    assert validate_token("not-an-anb-token").reveal() == "not-an-anb-token"
    assert looks_like_bot_token(TOKEN)
    assert looks_like_bot_token(SecretToken(TOKEN))
    assert not looks_like_bot_token("not-an-anb-token")
    assert not looks_like_bot_token("anb_")
    assert not looks_like_bot_token("anb_short")
    assert not looks_like_bot_token(None)
    assert not looks_like_bot_token(12345)
    assert not looks_like_bot_token("anb_has space xxxxxxxx")


def test_validate_token_is_idempotent_for_secret_tokens() -> None:
    token = SecretToken(TOKEN)
    assert validate_token(token) is token
    assert SecretToken(token) == token


# --------------------------------------------------------------------------- authorization header


def test_authorization_header_format() -> None:
    assert authorization_header(TOKEN) == f"Bot {TOKEN}"
    assert authorization_header(SecretToken(TOKEN)) == f"Bot {TOKEN}"


@pytest.mark.parametrize("bad", ["", "a b", "a\r\nb"])
def test_authorization_header_validates(bad: str) -> None:
    with pytest.raises(ConfigurationError):
        authorization_header(bad)


# --------------------------------------------------------------------------- pydantic integration


class _Holder(BaseModel):
    token: SecretToken


def test_pydantic_field_validates_and_serializes_masked() -> None:
    holder = _Holder(token=TOKEN)  # type: ignore[arg-type]
    assert isinstance(holder.token, SecretToken)
    assert holder.token.reveal() == TOKEN
    assert TOKEN not in repr(holder)
    assert TOKEN not in holder.model_dump_json()
    assert TOKEN not in str(holder.model_dump())
    assert _Holder(token=SecretToken(TOKEN)).token == holder.token
    with pytest.raises(ConfigurationError):
        _Holder(token="has space")  # type: ignore[arg-type]


# --------------------------------------------------------------------------- property based


@given(st.text(alphabet=st.sampled_from(PRINTABLE_NO_SPACE), min_size=1, max_size=512))
def test_property_printable_ascii_without_whitespace_is_accepted(raw: str) -> None:
    token = validate_token(raw)
    assert token.reveal() == raw
    assert authorization_header(raw) == f"Bot {raw}"
    assert "\r" not in authorization_header(raw)
    assert "\n" not in authorization_header(raw)
    if len(raw) > 6:
        assert raw not in repr(token)


@given(
    prefix=st.text(alphabet=st.sampled_from(PRINTABLE_NO_SPACE), max_size=20),
    bad=st.sampled_from(
        [
            "\r",
            "\n",
            "\r\n",
            " ",
            "\t",
            "\x00",
            "\x0b",
            "\x0c",
            "\x1b",
            "\x7f",
            "\x85",
            "\u2028",
            "é",
            "\u200b",
        ]
    ),
    suffix=st.text(alphabet=st.sampled_from(PRINTABLE_NO_SPACE), max_size=20),
)
def test_property_header_injection_and_control_characters_are_always_rejected(
    prefix: str, bad: str, suffix: str
) -> None:
    raw = prefix + bad + suffix
    with pytest.raises(ConfigurationError) as exc_info:
        validate_token(raw)
    if len(raw) >= 12:  # shorter inputs can coincide with the fixed message text
        assert raw not in str(exc_info.value)


@given(st.text(max_size=600))
def test_property_validation_is_exactly_the_documented_rule(raw: str) -> None:
    expected_ok = 1 <= len(raw) <= 512 and all(0x21 <= ord(c) <= 0x7E for c in raw)
    try:
        validate_token(raw)
    except ConfigurationError:
        assert not expected_ok
    else:
        assert expected_ok


@given(st.text(alphabet=st.sampled_from(PRINTABLE_NO_SPACE), min_size=8, max_size=64))
def test_property_equality_matches_string_equality(raw: str) -> None:
    assert SecretToken(raw) == SecretToken(raw)
    assert SecretToken(raw) != SecretToken(raw + "x")
    assert hash(SecretToken(raw)) == hash(SecretToken(raw))


def test_direct_reduce_is_refused_too() -> None:
    with pytest.raises(TypeError, match="cannot be pickled"):
        SecretToken(TOKEN).__reduce__()
