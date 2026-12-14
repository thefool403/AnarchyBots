"""Property-based tests for signature and header parsing (Hypothesis)."""

# ruff: noqa: PT017
from __future__ import annotations

import json

from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st
from wh_support import NOW, build_delivery

from AnarchyBots.exceptions import WebhookVerificationError
from AnarchyBots.testing import FakeClock
from AnarchyBots.testing.factories import SAMPLE_BOT_ID
from AnarchyBots.testing.signing import compute_signature, reference_verify, sign_webhook
from AnarchyBots.webhook import FAILURE_REASONS, WebhookVerifier
from AnarchyBots.webhook._body import declared_length
from AnarchyBots.webhook._headers import collect_headers

PROFILE = settings(max_examples=150, deadline=None, suppress_health_check=[HealthCheck.too_slow])

secrets_st = st.text(
    alphabet=st.characters(min_codepoint=0x21, max_codepoint=0x7E), min_size=1, max_size=64
)
json_leaf = st.none() | st.booleans() | st.integers(-(2**53), 2**53) | st.text(max_size=20)
json_value = st.recursive(
    json_leaf,
    lambda children: (
        st.lists(children, max_size=4) | st.dictionaries(st.text(max_size=8), children, max_size=4)
    ),
    max_leaves=12,
)
event_ids = st.from_regex(r"[A-Za-z0-9_.:-]{1,64}", fullmatch=True)


def fresh_verifier(*secrets: str) -> WebhookVerifier:
    return WebhookVerifier(list(secrets), clock=FakeClock(wall_start=float(NOW)))


def signed_body(event_id: str, extras: dict[str, object]) -> bytes:
    payload = {**extras, "type": "ping", "eventId": event_id, "botId": SAMPLE_BOT_ID}
    return json.dumps(payload, separators=(",", ":"), ensure_ascii=False).encode()


@PROFILE
@given(
    secret=secrets_st,
    event_id=event_ids,
    extras=st.dictionaries(st.text(max_size=8), json_value, max_size=4),
)
def test_any_correctly_signed_event_verifies(
    secret: str, event_id: str, extras: dict[str, object]
) -> None:
    body = signed_body(event_id, extras)
    headers = sign_webhook(body, secret, NOW)
    delivery = fresh_verifier(secret).verify(body, headers, expected_bot_id=SAMPLE_BOT_ID)
    assert delivery.event_id == event_id
    assert delivery.raw_body == body
    # ... and it agrees with the upstream reference verifier
    assert reference_verify(body, headers, secret, now=NOW) is not None


@PROFILE
@given(secret=secrets_st, event_id=event_ids, data=st.data())
def test_flipping_any_body_byte_breaks_the_signature(
    secret: str, event_id: str, data: st.DataObject
) -> None:
    body = signed_body(event_id, {})
    headers = sign_webhook(body, secret, NOW)
    index = data.draw(st.integers(0, len(body) - 1))
    flip = data.draw(st.integers(1, 255))
    tampered = body[:index] + bytes([body[index] ^ flip]) + body[index + 1 :]
    try:
        fresh_verifier(secret).verify(tampered, headers)
    except WebhookVerificationError as exc:
        assert exc.reason == "bad_signature"
    else:  # pragma: no cover
        raise AssertionError("a tampered body was accepted")


@PROFILE
@given(secret=secrets_st, other=secrets_st, event_id=event_ids)
def test_a_different_secret_never_verifies(secret: str, other: str, event_id: str) -> None:
    body = signed_body(event_id, {})
    headers = sign_webhook(body, other, NOW)
    accepted = True
    try:
        fresh_verifier(secret).verify(body, headers)
    except WebhookVerificationError as exc:
        accepted = False
        assert exc.reason == "bad_signature"
    assert accepted is (secret == other)


@PROFILE
@given(secret=secrets_st, event_id=event_ids, delta=st.integers(-100_000, 100_000))
def test_freshness_window_is_exactly_the_tolerance(secret: str, event_id: str, delta: int) -> None:
    body = signed_body(event_id, {})
    headers = sign_webhook(body, secret, NOW + delta)  # delta > 0: timestamp in the future
    try:
        fresh_verifier(secret).verify(body, headers)
        accepted = True
    except WebhookVerificationError as exc:
        accepted = False
        assert exc.reason == ("future_timestamp" if delta > 0 else "stale_timestamp")
    assert accepted is (abs(delta) <= 300)


@PROFILE
@given(signature=st.text(max_size=140))
def test_arbitrary_signature_headers_never_crash_and_never_verify(signature: str) -> None:
    delivery = build_delivery()
    delivery.headers["X-Anarchy-Bot-Signature"] = signature
    verifier = fresh_verifier("whsec_test_synthetic_0123456789abcdef0123456789abcdef")
    real = delivery.headers["X-Anarchy-Bot-Signature"]
    try:
        verifier.verify(delivery.body, delivery.headers)
    except WebhookVerificationError as exc:
        assert exc.reason in FAILURE_REASONS
    else:
        # the only way to pass is to present exactly the genuine signature
        assert signature == real or signature == "v1=" + compute_signature(
            "whsec_test_synthetic_0123456789abcdef0123456789abcdef", NOW, delivery.body
        )


@PROFILE
@given(length=st.integers(0, 140), char=st.sampled_from("0123456789abcdefABCDEF ,;=g"))
def test_wrong_length_or_alphabet_signatures_are_format_errors(length: int, char: str) -> None:
    delivery = build_delivery()
    delivery.headers["X-Anarchy-Bot-Signature"] = "v1=" + char * length
    try:
        fresh_verifier("whsec_test_synthetic_0123456789abcdef0123456789abcdef").verify(
            delivery.body, delivery.headers
        )
    except WebhookVerificationError as exc:
        if length == 0 or length != 64 or char not in "0123456789abcdef":
            assert exc.reason in {"bad_signature_format", "missing_header"}
        else:
            assert exc.reason == "bad_signature"  # right shape, wrong value


@PROFILE
@given(timestamp=st.text(max_size=20))
def test_arbitrary_timestamps_never_crash(timestamp: str) -> None:
    delivery = build_delivery()
    delivery.headers["X-Anarchy-Bot-Timestamp"] = timestamp
    try:
        fresh_verifier("whsec_test_synthetic_0123456789abcdef0123456789abcdef").verify(
            delivery.body, delivery.headers
        )
    except WebhookVerificationError as exc:
        assert exc.reason in FAILURE_REASONS
        if not (timestamp.isascii() and timestamp.isdigit() and len(timestamp) <= 12):
            assert exc.reason in {"bad_timestamp", "missing_header"}


@PROFILE
@given(body=st.binary(max_size=600))
def test_authentic_arbitrary_bytes_only_ever_produce_a_verification_error(body: bytes) -> None:
    secret = "k"
    headers = sign_webhook(body, secret, NOW)
    try:
        fresh_verifier(secret).verify(body, headers, expected_bot_id=SAMPLE_BOT_ID)
    except WebhookVerificationError as exc:
        assert exc.reason in {"bad_body", "bot_mismatch"}


@PROFILE
@given(
    pairs=st.lists(
        st.tuples(
            st.one_of(st.text(max_size=30), st.binary(max_size=30)),
            st.one_of(st.text(max_size=50), st.binary(max_size=50), st.integers(), st.none()),
        ),
        max_size=12,
    )
)
def test_arbitrary_header_pairs_never_crash_the_parsers(pairs: list[tuple[object, object]]) -> None:
    found = collect_headers(pairs, frozenset({"x-anarchy-bot-timestamp", "content-length"}))  # type: ignore[arg-type]
    assert all(isinstance(v, str) for values in found.values() for v in values)
    length = declared_length(pairs)  # type: ignore[arg-type]
    assert length is None or length >= 0
    verifier = fresh_verifier("k")
    try:
        verifier.verify(b"{}", pairs)  # type: ignore[arg-type]
    except WebhookVerificationError as exc:
        assert exc.reason in FAILURE_REASONS


@PROFILE
@given(secrets=st.lists(secrets_st, min_size=1, max_size=5, unique=True), pick=st.data())
def test_rotation_accepts_exactly_the_configured_secrets(
    secrets: list[str], pick: st.DataObject
) -> None:
    verifier = fresh_verifier(*secrets)
    index = pick.draw(st.integers(0, len(secrets) - 1))
    delivery = build_delivery(secret=secrets[index])
    assert verifier.verify(delivery.body, delivery.headers).secret_index == index
    outsider = build_delivery(secret="outsider-" + "x".join(secrets))
    try:
        verifier.verify(outsider.body, outsider.headers)
    except WebhookVerificationError as exc:
        assert exc.reason == "bad_signature"
    else:  # pragma: no cover
        raise AssertionError("an outsider's signature was accepted")
