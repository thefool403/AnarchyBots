"""The signed fixture vectors (agent D) against the verifier and the upstream reference oracle."""

from __future__ import annotations

import pytest
from wh_support import NOW, VECTORS, Vector  # put on sys.path by conftest.py

from AnarchyBots.exceptions import WebhookVerificationError
from AnarchyBots.testing import FakeClock
from AnarchyBots.testing.factories import SAMPLE_BOT_ID
from AnarchyBots.testing.signing import reference_verify
from AnarchyBots.webhook import FAILURE_REASONS, VerifiedDelivery, WebhookVerifier

IDS = [v.name for v in VECTORS]


def _verifier(vector: Vector) -> WebhookVerifier:
    return WebhookVerifier(vector.secrets, clock=FakeClock(wall_start=float(vector.now)))


def test_vectors_were_loaded() -> None:
    assert len(VECTORS) >= 30
    assert {"valid", "bad_signature", "stale_301", "future_301", "other_bot_event"} <= set(IDS)


@pytest.mark.parametrize("vector", VECTORS, ids=IDS)
def test_vector_matches_expected_verdict(vector: Vector) -> None:
    verifier = _verifier(vector)
    expected_bot = vector.expect_bot_id or SAMPLE_BOT_ID
    if vector.expected["valid"]:
        delivery = verifier.verify(vector.body, vector.headers, expected_bot_id=expected_bot)
        assert isinstance(delivery, VerifiedDelivery)
        assert delivery.event_id == vector.expected["event_id"]
        assert delivery.raw_body == vector.body
    else:
        with pytest.raises(WebhookVerificationError) as info:
            verifier.verify(vector.body, vector.headers, expected_bot_id=expected_bot)
        assert info.value.reason in FAILURE_REASONS


@pytest.mark.parametrize("vector", VECTORS, ids=IDS)
def test_signature_layer_agrees_with_expected_signature_validity(vector: Vector) -> None:
    """``signature_valid`` in the fixture == our size/header/freshness/HMAC layer accepts."""
    verifier = _verifier(vector)
    try:
        verifier.verify_signature(vector.body, vector.headers)
        accepted = True
    except WebhookVerificationError:
        accepted = False
    assert accepted is vector.expected["signature_valid"]


@pytest.mark.parametrize("vector", VECTORS, ids=IDS)
def test_signature_layer_agrees_with_the_upstream_reference_verifier(vector: Vector) -> None:
    """Our signature layer accepts exactly what the official ``verify`` accepts (oracle)."""
    verifier = _verifier(vector)
    try:
        verifier.verify_signature(vector.body, vector.headers)
        ours = True
    except WebhookVerificationError:
        ours = False
    oracle = False
    for secret in vector.secrets:
        try:
            oracle = (
                reference_verify(vector.body, vector.headers, secret, now=vector.now) is not None
            )
        except ValueError:  # the signature was fine, the (signed) body just is not JSON
            oracle = True
        if oracle:
            break
    assert ours is oracle


@pytest.mark.parametrize(
    ("name", "reason"),
    [
        ("stale_301", "stale_timestamp"),
        ("future_301", "future_timestamp"),
        ("timestamp_missing", "missing_header"),
        ("signature_missing", "missing_header"),
        ("timestamp_non_digit", "bad_timestamp"),
        ("timestamp_float", "bad_timestamp"),
        ("timestamp_negative", "bad_timestamp"),
        ("timestamp_whitespace", "bad_timestamp"),
        ("signature_no_prefix", "bad_signature_format"),
        ("signature_wrong_prefix", "bad_signature_format"),
        ("signature_too_short", "bad_signature_format"),
        ("signature_too_long", "bad_signature_format"),
        ("signature_uppercase_hex", "bad_signature_format"),
        ("signature_empty", "bad_signature_format"),
        ("bad_signature", "bad_signature"),
        ("wrong_secret", "bad_signature"),
        ("tampered_body", "bad_signature"),
        ("rotation_old_secret_only_new_configured", "bad_signature"),
        ("other_bot_event", "bot_mismatch"),
        ("signed_not_json", "bad_body"),
    ],
)
def test_exact_reason_tags(name: str, reason: str) -> None:
    vector = next(v for v in VECTORS if v.name == name)
    with pytest.raises(WebhookVerificationError) as info:
        _verifier(vector).verify(
            vector.body, vector.headers, expected_bot_id=vector.expect_bot_id or SAMPLE_BOT_ID
        )
    assert info.value.reason == reason


def test_header_event_id_lies_but_the_body_id_is_used() -> None:
    vector = next(v for v in VECTORS if v.name == "valid_header_event_id_lies")
    delivery = _verifier(vector).verify(vector.body, vector.headers, expected_bot_id=SAMPLE_BOT_ID)
    assert delivery.event_id == vector.expected["event_id"]
    assert delivery.header_event_id_unverified == "00000000-0000-4000-8000-000000000000"


def test_rotation_vector_reports_which_secret_matched() -> None:
    vector = next(v for v in VECTORS if v.name == "rotation_old_secret_accepted_during_rotation")
    delivery = _verifier(vector).verify(vector.body, vector.headers, expected_bot_id=SAMPLE_BOT_ID)
    assert delivery.secret_index == 1  # the OLD secret (second in the list) signed it


def test_age_exactly_at_the_tolerance_edge_is_accepted() -> None:
    vector = next(v for v in VECTORS if v.name == "valid_age_exactly_300")
    assert vector.now - int(vector.headers["X-Anarchy-Bot-Timestamp"]) == 300
    assert _verifier(vector).verify_signature(vector.body, vector.headers)[0] == vector.now - 300


def test_reference_time_constant_matches_the_fixtures() -> None:
    assert VECTORS[0].now == NOW
