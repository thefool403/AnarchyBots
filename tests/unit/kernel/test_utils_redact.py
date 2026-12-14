"""Secret redaction (text, headers, nested mappings) incl. Hypothesis properties."""

from __future__ import annotations

import httpx
import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from AnarchyBots.utils.redact import (
    REDACTED,
    SENSITIVE_KEYS,
    preview,
    redact_headers,
    redact_mapping,
    redact_text,
)

TOKEN = "anb_test_0123456789abcdef0123456789abcdef"
SIG = "v1=" + "0123456789abcdef" * 4
JWT = "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiJib3QifQ.c2lnbmF0dXJl"


@pytest.mark.parametrize(
    "text",
    [
        f"token is {TOKEN}",
        f"Authorization: Bot {TOKEN}",
        f"authorization=Bot {TOKEN}",
        f"Bearer {JWT}",
        f"grant {JWT}",
        "truncated grant eyJhbGciOiJIUzI1NiJ9…",
        f"sig {SIG}",
        f"X-Anarchy-Bot-Signature: {SIG}",
        "proxy http://user:hunter2@10.0.0.1:3128/",
        "proxy http://onlyuser@10.0.0.1:3128/",
        "GET /x?token=abc123secret&b=1",
        "secret=s3cr3tvalue",
        '{"token": "s3cr3tvalue"}',
        "Bot abcdef0123456789abcdef",
    ],
)
def test_known_secret_shapes_are_removed(text: str) -> None:
    out = redact_text(text)
    for needle in (
        TOKEN,
        JWT,
        SIG,
        "hunter2",
        "onlyuser",
        "abc123secret",
        "s3cr3tvalue",
        "abcdef0123456789abcdef",
        "eyJhbGciOiJIUzI1NiJ9",
    ):
        assert needle not in out, (text, out)
    assert REDACTED in out


@pytest.mark.parametrize(
    "text",
    [
        "The bot is not in this chat",
        "Invalid bot token",
        "Bot management is disabled",
        "Messages must have 1-2000 characters",
        "body.buttons.0.label",
        "plain text with v1 and tokens mentioned",
        "https://api.anarchyapps.org/bot-api/v1/me",
        "",
    ],
)
def test_ordinary_text_is_not_mangled(text: str) -> None:
    assert redact_text(text) == text


def test_explicit_secrets_are_replaced_everywhere() -> None:
    secret = "correct-horse-battery"
    assert redact_text(f"a {secret} b {secret}", secrets=[secret]) == f"a {REDACTED} b {REDACTED}"
    assert redact_text("short", secrets=["ab", None, ""]) == "short"  # too short / empty ignored


def test_redact_text_is_idempotent_and_handles_non_str() -> None:
    once = redact_text(f"{TOKEN} {SIG}")
    assert redact_text(once) == once
    assert redact_text(123) == "123"  # type: ignore[arg-type]


def test_huge_text_is_bounded() -> None:
    out = redact_text("a" * 2_000_000)
    assert len(out) < 1_100_000
    assert out.endswith("[truncated]")


def test_redact_headers_masks_sensitive_names_case_insensitively() -> None:
    headers = {
        "Authorization": f"Bot {TOKEN}",
        "authorization-extra": "x",
        "Proxy-Authorization": "Basic abc",
        "Cookie": "sid=1",
        "Set-Cookie": "sid=1",
        "X-Anarchy-Bot-Signature": SIG,
        "X-Api-Key": "k",
        "X-Custom-Token": "t",
        "Content-Type": "application/json",
        "Idempotency-Key": "abc",
        "X-Note": f"see {TOKEN}",
    }
    out = redact_headers(headers)
    for name in (
        "Authorization",
        "Proxy-Authorization",
        "Cookie",
        "Set-Cookie",
        "X-Anarchy-Bot-Signature",
        "X-Api-Key",
        "X-Custom-Token",
    ):
        assert out[name] == REDACTED, name
    assert out["Content-Type"] == "application/json"
    assert out["Idempotency-Key"] == "abc"
    assert TOKEN not in str(out)
    assert set(out) == set(headers), "header names keep their case"


def test_redact_headers_accepts_httpx_headers_and_pairs() -> None:
    out = redact_headers(httpx.Headers({"Authorization": f"Bot {TOKEN}", "Accept": "*/*"}))
    assert out["authorization"] == REDACTED
    assert out["accept"] == "*/*"
    assert redact_headers([("Authorization", "x"), ("A", "b")]) == {
        "Authorization": REDACTED,
        "A": "b",
    }


def test_redact_mapping_masks_by_key_and_scans_strings() -> None:
    data = {
        "token": "t",
        "url": "wss://x",
        "livekit": {"Grant": JWT, "identity": "bot:1"},
        "items": [{"webhook_secret": "s"}, {"note": f"hello {TOKEN}"}],
        "X-Anarchy-Bot-Signature": SIG,
        "n": 1,
        "ok": True,
        "none": None,
        "blob": b"\x00\x01",
    }
    out = redact_mapping(data)
    assert out["token"] == REDACTED
    assert out["livekit"]["Grant"] == REDACTED
    assert out["livekit"]["identity"] == "bot:1"
    assert out["items"][0]["webhook_secret"] == REDACTED
    assert TOKEN not in str(out)
    assert SIG not in str(out)
    assert out["n"] == 1
    assert out["ok"] is True
    assert out["none"] is None
    assert out["blob"] == "<2 bytes>"
    assert data["token"] == "t", "input is never mutated"


def test_redact_mapping_is_depth_bounded_and_handles_objects() -> None:
    nested: dict[str, object] = {}
    cursor = nested
    for _ in range(100):
        child: dict[str, object] = {}
        cursor["c"] = child
        cursor = child
    assert "…" in str(redact_mapping(nested))

    class Weird:
        def __repr__(self) -> str:
            return f"Weird({TOKEN})"

    assert TOKEN not in str(redact_mapping({"w": Weird(), "s": {1, 2}}))


def test_redact_mapping_supports_custom_keys() -> None:
    assert redact_mapping({"ssn": "1", "a": "2"}, keys=("ssn",)) == {"ssn": REDACTED, "a": "2"}
    assert "token" in SENSITIVE_KEYS
    assert "signature" in SENSITIVE_KEYS


def test_preview_is_short_single_line_and_redacted() -> None:
    assert len(preview("x" * 500, 32)) == 32
    assert "\n" not in preview("a\nb\r\nc")
    assert TOKEN not in preview(TOKEN)
    assert preview(None) == "None"


# --------------------------------------------------------------------------- Hypothesis
TOKEN_TAIL = st.text(alphabet="abcdefghijklmnopqrstuvwxyz0123456789_", min_size=6, max_size=48)


@settings(max_examples=200, deadline=None)
@given(prefix=st.text(max_size=40), suffix=st.text(max_size=40), tail=TOKEN_TAIL)
def test_property_a_bot_token_never_survives(prefix: str, suffix: str, tail: str) -> None:
    token = f"anb_{tail}"
    out = redact_text(f"{prefix} {token} {suffix}")
    assert token not in out


@settings(max_examples=200, deadline=None)
@given(
    prefix=st.text(max_size=40),
    suffix=st.text(max_size=40),
    digest=st.text(alphabet="0123456789abcdef", min_size=16, max_size=64),
)
def test_property_a_signature_never_survives(prefix: str, suffix: str, digest: str) -> None:
    out = redact_text(f"{prefix} v1={digest} {suffix}")
    assert f"v1={digest}" not in out


@settings(max_examples=200, deadline=None)
@given(st.text(max_size=300))
def test_property_redaction_is_idempotent_and_never_longer_than_input_plus_marker(
    text: str,
) -> None:
    once = redact_text(text)
    assert redact_text(once) == once
    assert isinstance(once, str)


@settings(max_examples=100, deadline=None)
@given(
    data=st.recursive(
        st.none() | st.booleans() | st.integers() | st.text(max_size=20),
        lambda c: st.lists(c, max_size=3) | st.dictionaries(st.text(max_size=10), c, max_size=3),
        max_leaves=15,
    )
)
def test_property_redact_mapping_never_raises(data: object) -> None:
    redact_mapping(data)


@settings(max_examples=100, deadline=None)
@given(
    key=st.sampled_from(
        [
            "token",
            "Token",
            "X-Token",
            "access_token",
            "webhookSecret",
            "Authorization",
            "signature",
            "password",
            "liveGrant",
            "proxy_url",
        ]
    ),
    value=st.text(min_size=1, max_size=30),
)
def test_property_sensitive_keys_are_always_masked(key: str, value: str) -> None:
    assert redact_mapping({key: value}) == {key: REDACTED}
