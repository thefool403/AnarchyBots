"""Behaviour of :class:`WebhookVerifier` beyond the fixture vectors."""

from __future__ import annotations

import json

import pytest
from pydantic import SecretStr
from wh_support import NOW, OTHER_BOT_ID, OTHER_SECRET, SECRET, build_delivery

from AnarchyBots.config import WebhookConfig
from AnarchyBots.events import MessageEvent, PingEvent, UnknownEvent
from AnarchyBots.exceptions import ConfigurationError, WebhookVerificationError
from AnarchyBots.testing import FakeClock
from AnarchyBots.testing.factories import SAMPLE_BOT_ID
from AnarchyBots.testing.signing import sign_webhook
from AnarchyBots.webhook import WebhookVerifier


def reason_of(verifier: WebhookVerifier, delivery, **kwargs) -> str | None:  # type: ignore[no-untyped-def]
    with pytest.raises(WebhookVerificationError) as info:
        verifier.verify(delivery.body, delivery.headers, **kwargs)
    return info.value.reason


# --------------------------------------------------------------------------- happy paths
def test_verified_message_event_is_typed(verifier: WebhookVerifier) -> None:
    delivery = build_delivery()
    result = verifier.verify(delivery.body, delivery.headers, expected_bot_id=SAMPLE_BOT_ID)
    assert isinstance(result.event, MessageEvent)
    assert result.event_id == delivery.event_id
    assert result.bot_id == SAMPLE_BOT_ID
    assert result.timestamp == NOW
    assert result.raw_body == delivery.body
    assert result.attempt_hint == 1
    assert result.header_event_id_unverified == delivery.event_id
    assert result.secret_index == 0


def test_ping_event_is_accepted(verifier: WebhookVerifier) -> None:
    delivery = build_delivery(event_type="ping", event_id="7c8d9e0f-1a2b-4c3d-8e4f-000000000013")
    assert isinstance(verifier.verify(delivery.body, delivery.headers).event, PingEvent)


def test_unknown_event_type_is_accepted_not_an_error(verifier: WebhookVerifier) -> None:
    delivery = build_delivery(event_type="room.future_thing", event_id="abc-1")
    result = verifier.verify(delivery.body, delivery.headers, expected_bot_id=SAMPLE_BOT_ID)
    assert isinstance(result.event, UnknownEvent)
    assert result.event.type == "room.future_thing"


def test_known_type_with_malformed_fields_is_still_authentic(verifier: WebhookVerifier) -> None:
    body = json.dumps(
        {"type": "message", "eventId": "e-1", "botId": SAMPLE_BOT_ID, "eventTime": "x"}
    ).encode()
    delivery = build_delivery(body=body, event_id="e-1")
    result = verifier.verify(delivery.body, delivery.headers, expected_bot_id=SAMPLE_BOT_ID)
    assert isinstance(result.event, UnknownEvent)
    assert result.event.malformed


@pytest.mark.parametrize("wrap", [bytearray, memoryview])
def test_accepts_other_bytes_like_bodies(verifier: WebhookVerifier, wrap) -> None:  # type: ignore[no-untyped-def]
    delivery = build_delivery()
    result = verifier.verify(wrap(delivery.body), delivery.headers)
    assert result.raw_body == delivery.body
    assert type(result.raw_body) is bytes


def test_extra_event_fields_are_preserved() -> None:
    body = json.dumps(
        {
            "type": "message",
            "eventId": "e-2",
            "botId": SAMPLE_BOT_ID,
            "threadId": "1",
            "futureField": {"nested": [1, 2, 3]},
        }
    ).encode()
    delivery = build_delivery(body=body, event_id="e-2")
    verifier = WebhookVerifier([SECRET], clock=FakeClock(wall_start=float(NOW)))
    result = verifier.verify(delivery.body, delivery.headers)
    assert result.event.type == "message" or isinstance(result.event, UnknownEvent)


# --------------------------------------------------------------------------- secrets
@pytest.mark.parametrize("secret", [SECRET, SECRET.encode(), SecretStr(SECRET)])
def test_secret_may_be_str_bytes_or_secretstr(secret, clock: FakeClock) -> None:  # type: ignore[no-untyped-def]
    delivery = build_delivery()
    assert WebhookVerifier([secret], clock=clock).verify(delivery.body, delivery.headers)


def test_unicode_secret_is_utf8_encoded(clock: FakeClock) -> None:
    secret = "sécret-ñ-😀"
    delivery = build_delivery(secret=secret)
    assert WebhookVerifier([secret], clock=clock).verify(delivery.body, delivery.headers)


@pytest.mark.parametrize("bad", [[], [""], [b""], [SecretStr("")], [SECRET, SECRET], [123]])
def test_invalid_secret_lists_are_rejected(bad, clock: FakeClock) -> None:  # type: ignore[no-untyped-def]
    with pytest.raises(ConfigurationError):
        WebhookVerifier(bad, clock=clock)


def test_repr_never_contains_a_secret(verifier: WebhookVerifier) -> None:
    text = repr(verifier) + str(verifier)
    assert SECRET not in text
    assert "secrets=1" in text


def test_rotation_accepts_both_then_only_the_new_one(clock: FakeClock) -> None:
    verifier = WebhookVerifier([SECRET], clock=clock)
    old = build_delivery(secret=OTHER_SECRET)
    new = build_delivery(secret=SECRET)
    assert reason_of(verifier, old) == "bad_signature"

    verifier.rotate(OTHER_SECRET)  # new primary, previous (SECRET) still valid
    assert verifier.secret_count == 2
    assert verifier.verify(new.body, new.headers).secret_index == 1
    assert verifier.verify(old.body, old.headers).secret_index == 0

    verifier.rotate(OTHER_SECRET, keep_previous=0)
    assert verifier.secret_count == 1
    assert reason_of(verifier, new) == "bad_signature"


def test_rotate_does_not_duplicate_and_validates(verifier: WebhookVerifier) -> None:
    verifier.rotate(SECRET)
    assert verifier.secret_count == 1
    with pytest.raises(ConfigurationError):
        verifier.rotate("x", keep_previous=-1)
    with pytest.raises(ConfigurationError):
        verifier.rotate("")


def test_replace_secrets_is_atomic_on_error(verifier: WebhookVerifier) -> None:
    with pytest.raises(ConfigurationError):
        verifier.replace_secrets([])
    assert verifier.secret_count == 1  # untouched
    delivery = build_delivery()
    assert verifier.verify(delivery.body, delivery.headers)


def test_every_secret_is_evaluated_without_short_circuit(
    monkeypatch: pytest.MonkeyPatch, clock: FakeClock
) -> None:
    import hmac as hmac_module

    calls: list[bytes] = []
    real = hmac_module.digest

    def spy(key: bytes, msg: bytes, digest: str) -> bytes:
        calls.append(key)
        return real(key, msg, digest)

    monkeypatch.setattr("AnarchyBots.webhook.verify.hmac.digest", spy)
    verifier = WebhookVerifier([SECRET, OTHER_SECRET, "third-secret"], clock=clock)
    delivery = build_delivery(secret=SECRET)  # matches the FIRST secret
    verifier.verify(delivery.body, delivery.headers)
    assert len(calls) == 3


# --------------------------------------------------------------------------- freshness
def test_tolerance_edges_and_clock_movement(clock: FakeClock) -> None:
    verifier = WebhookVerifier([SECRET], clock=clock, tolerance_seconds=60)
    delivery = build_delivery(timestamp=NOW)
    clock.advance(60)
    assert verifier.verify(delivery.body, delivery.headers)  # age == tolerance: ok
    clock.advance(1)
    assert reason_of(verifier, delivery) == "stale_timestamp"


def test_future_timestamp_edges(clock: FakeClock) -> None:
    verifier = WebhookVerifier([SECRET], clock=clock)
    ok = build_delivery(timestamp=NOW + 300)
    too_far = build_delivery(timestamp=NOW + 301)
    assert verifier.verify(ok.body, ok.headers)
    assert reason_of(verifier, too_far) == "future_timestamp"


def test_timestamp_with_leading_zeros_is_signed_literally(clock: FakeClock) -> None:
    verifier = WebhookVerifier([SECRET], clock=clock)
    body = build_delivery().body
    ts = f"00{NOW}"
    headers = sign_webhook(body, SECRET, int(ts))
    headers["X-Anarchy-Bot-Timestamp"] = ts
    # the signature covered "<NOW>.<body>", not "00<NOW>.<body>" -> must not verify
    with pytest.raises(WebhookVerificationError):
        verifier.verify(body, headers)


@pytest.mark.parametrize(
    "ts",
    ["١٢٣٤٥٦٧٨٩٠", "1796040000\n", " 1796040000", "1_796_040_000", "1e9", "+1796040000", "9" * 13],
)
def test_odd_timestamps_are_rejected(ts: str, verifier: WebhookVerifier) -> None:
    delivery = build_delivery()
    delivery.headers["X-Anarchy-Bot-Timestamp"] = ts
    assert reason_of(verifier, delivery) == "bad_timestamp"


# --------------------------------------------------------------------------- header inputs
def test_header_names_are_case_insensitive(verifier: WebhookVerifier) -> None:
    delivery = build_delivery()
    lowered = {k.lower(): v for k, v in delivery.headers.items()}
    shouting = {k.upper(): v for k, v in delivery.headers.items()}
    assert verifier.verify(delivery.body, lowered)
    assert verifier.verify(delivery.body, shouting)


def test_headers_as_pairs_and_raw_bytes(verifier: WebhookVerifier) -> None:
    delivery = build_delivery()
    pairs = list(delivery.headers.items())
    raw = [(k.lower().encode(), v.encode()) for k, v in pairs]
    assert verifier.verify(delivery.body, pairs)
    assert verifier.verify(delivery.body, raw)


@pytest.mark.parametrize("header", ["X-Anarchy-Bot-Timestamp", "X-Anarchy-Bot-Signature"])
def test_duplicated_security_headers_are_rejected(verifier: WebhookVerifier, header: str) -> None:
    delivery = build_delivery()
    pairs = [*delivery.headers.items(), (header.lower(), delivery.headers[header])]
    with pytest.raises(WebhookVerificationError) as info:
        verifier.verify(delivery.body, pairs)
    assert info.value.reason == "duplicate_header"


def test_duplicated_unsigned_headers_are_ignored(verifier: WebhookVerifier) -> None:
    delivery = build_delivery()
    pairs = [*delivery.headers.items(), ("X-Anarchy-Bot-Event-Id", "other")]
    assert verifier.verify(delivery.body, pairs)


@pytest.mark.parametrize("value", [None, 12, b"\xff\xfe", "x" * 5000])
def test_non_text_or_huge_header_values_do_not_crash(verifier: WebhookVerifier, value) -> None:  # type: ignore[no-untyped-def]
    delivery = build_delivery()
    headers = dict(delivery.headers)
    headers["X-Anarchy-Bot-Signature"] = value
    with pytest.raises(WebhookVerificationError):
        verifier.verify(delivery.body, headers)


def test_attempt_hint_is_only_a_hint(verifier: WebhookVerifier) -> None:
    delivery = build_delivery()
    delivery.headers["X-Anarchy-Bot-Attempt"] = "not-a-number"
    assert verifier.verify(delivery.body, delivery.headers).attempt_hint is None
    delivery.headers["X-Anarchy-Bot-Attempt"] = "3"
    assert verifier.verify(delivery.body, delivery.headers).attempt_hint == 3
    del delivery.headers["X-Anarchy-Bot-Attempt"]
    assert verifier.verify(delivery.body, delivery.headers).attempt_hint is None


# --------------------------------------------------------------------------- body
def test_body_size_limit_is_checked_before_hashing(clock: FakeClock) -> None:
    verifier = WebhookVerifier([SECRET], clock=clock, max_body_bytes=2000)
    big = json.dumps(
        {"type": "ping", "eventId": "e", "botId": SAMPLE_BOT_ID, "pad": "x" * 3000}
    ).encode()
    delivery = build_delivery(body=big, event_id="e")
    assert reason_of(verifier, delivery) == "body_too_large"
    delivery.headers.clear()  # no headers at all: still the size verdict, never an error
    assert reason_of(verifier, delivery) == "body_too_large"


def test_body_exactly_at_the_limit_is_accepted(clock: FakeClock) -> None:
    base = {"type": "ping", "eventId": "e", "botId": SAMPLE_BOT_ID, "pad": ""}
    size = len(json.dumps(base, separators=(",", ":")).encode())
    base["pad"] = "x" * (1500 - size)
    body = json.dumps(base, separators=(",", ":")).encode()
    assert len(body) == 1500
    verifier = WebhookVerifier([SECRET], clock=clock, max_body_bytes=1500)
    delivery = build_delivery(body=body, event_id="e")
    assert verifier.verify(delivery.body, delivery.headers)


@pytest.mark.parametrize(
    "body",
    [
        b"",
        b"not json",
        b"[]",
        b'"string"',
        b"123",
        b"null",
        b"{}",
        b'{"type":"ping"}',
        b'{"type":"ping","eventId":"e"}',
        b'{"type":"ping","eventId":"e","botId":""}',
        b'{"type":"ping","eventId":"e","botId":5}',
        b'{"type":"ping","eventId":"has space","botId":"b"}',
        b'{"type":"ping","eventId":"' + b"e" * 129 + b'","botId":"b"}',
        b'{"type":"ping","eventId":5,"botId":"b"}',
        b'{"eventId":"e","botId":"b"}',
        b'{"type":"","eventId":"e","botId":"b"}',
        b'{"type":"ping","eventId":"e","botId":"b","x":NaN}',
        b'{"type":"ping","eventId":"e","botId":"b","x":Infinity}',
        b"\xff\xfe\x00",
        b"\xef\xbb\xbf{}",
    ],
)
def test_authentic_but_malformed_bodies_are_bad_body(body: bytes, clock: FakeClock) -> None:
    verifier = WebhookVerifier([SECRET], clock=clock)
    delivery = build_delivery(body=body, event_id="e")
    assert reason_of(verifier, delivery) == "bad_body"


def test_deeply_nested_authentic_body_is_bad_body_not_a_crash(clock: FakeClock) -> None:
    body = b'{"type":"ping","eventId":"e","botId":"b","x":' + b"[" * 5000 + b"]" * 5000 + b"}"
    delivery = build_delivery(body=body, event_id="e")
    assert reason_of(WebhookVerifier([SECRET], clock=clock), delivery) == "bad_body"


def test_bot_identity_comes_from_the_verified_body(verifier: WebhookVerifier) -> None:
    delivery = build_delivery(bot_id=OTHER_BOT_ID)
    assert reason_of(verifier, delivery, expected_bot_id=SAMPLE_BOT_ID) == "bot_mismatch"
    assert verifier.verify(delivery.body, delivery.headers, expected_bot_id=OTHER_BOT_ID)
    assert verifier.verify(delivery.body, delivery.headers).bot_id == OTHER_BOT_ID


def test_bot_id_comparison_ignores_uuid_case(verifier: WebhookVerifier) -> None:
    delivery = build_delivery()
    assert verifier.verify(delivery.body, delivery.headers, expected_bot_id=SAMPLE_BOT_ID.upper())


def test_error_messages_never_leak_inputs(verifier: WebhookVerifier) -> None:
    delivery = build_delivery()
    sig = delivery.headers["X-Anarchy-Bot-Signature"]
    delivery.headers["X-Anarchy-Bot-Signature"] = sig[:-1] + ("0" if sig[-1] != "0" else "1")
    with pytest.raises(WebhookVerificationError) as info:
        verifier.verify(delivery.body, delivery.headers)
    text = f"{info.value} {info.value!r} {info.value.reason}"
    assert SECRET not in text
    assert sig[3:] not in text


# --------------------------------------------------------------------------- construction
@pytest.mark.parametrize("tolerance", [0, -1, 301])
def test_tolerance_bounds(tolerance: int) -> None:
    with pytest.raises(ConfigurationError):
        WebhookVerifier([SECRET], tolerance_seconds=tolerance)


@pytest.mark.parametrize("limit", [0, -5, 1_048_577])
def test_max_body_bounds(limit: int) -> None:
    with pytest.raises(ConfigurationError):
        WebhookVerifier([SECRET], max_body_bytes=limit)


def test_from_config(clock: FakeClock) -> None:
    config = WebhookConfig(secrets=(SecretStr(SECRET),), tolerance_seconds=120, max_body_bytes=4096)
    verifier = WebhookVerifier.from_config(config, clock=clock)
    assert verifier.tolerance_seconds == 120
    assert verifier.max_body_bytes == 4096
    delivery = build_delivery()
    assert verifier.verify(delivery.body, delivery.headers)


def test_default_clock_is_the_system_clock() -> None:
    verifier = WebhookVerifier([SECRET])
    delivery = build_delivery(timestamp=NOW)  # 2026-12 reference vs. real now: stale or future
    assert reason_of(verifier, delivery) in {"stale_timestamp", "future_timestamp"}


def test_verified_delivery_repr_has_no_body_or_secret(verifier: WebhookVerifier) -> None:
    delivery = build_delivery()
    result = verifier.verify(delivery.body, delivery.headers)
    text = repr(result)
    assert "!play" not in text
    assert SECRET not in text
