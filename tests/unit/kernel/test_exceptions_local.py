"""Local (non-API) exception types."""

from __future__ import annotations

import pytest

from AnarchyBot import exceptions as exc


def test_validation_error_is_value_error_with_field_prefix() -> None:
    err = exc.ValidationError("too long", field="embed.fields.2.value", limit=500)
    assert isinstance(err, ValueError)
    assert isinstance(err, exc.AnarchyError)
    assert err.field == "embed.fields.2.value"
    assert err.limit == 500
    assert str(err) == "embed.fields.2.value: too long"
    with pytest.raises(ValueError, match="too long"):
        raise err


def test_validation_error_without_message_or_field() -> None:
    assert str(exc.ValidationError(field="x")) == "x: invalid value"
    assert str(exc.ValidationError("plain")) == "plain"
    assert exc.ValidationError().field is None


def test_missing_dependency_error_names_the_extra() -> None:
    err = exc.MissingDependencyError(extra="redis", package="redis")
    assert 'pip install "anarchy-bot-sdk[redis]"' in str(err)
    assert err.extra == "redis"
    assert err.package == "redis"
    assert isinstance(err, exc.ConfigurationError)


def test_missing_dependency_error_without_extra() -> None:
    assert "required" in str(exc.MissingDependencyError(package="foo"))
    assert str(exc.MissingDependencyError("custom text")) == "custom text"


def test_transport_error_context() -> None:
    err = exc.NetworkError(
        "dns failed",
        reason="dns",
        method="GET",
        endpoint="GET /me",
        attempt=3,
        request_id="r",
        bot_id="b",
    )
    assert (err.reason, err.method, err.endpoint, err.attempt, err.request_id, err.bot_id) == (
        "dns",
        "GET",
        "GET /me",
        3,
        "r",
        "b",
    )
    assert isinstance(err, exc.TransportError)


def test_request_timeout_phase() -> None:
    for phase in ("connect", "read", "write", "pool", "total"):
        assert exc.RequestTimeoutError("t", phase=phase).phase == phase


def test_delivery_uncertain_default_message_and_chaining() -> None:
    original = TimeoutError("read timed out")

    def fail() -> None:
        try:
            raise original
        except TimeoutError as inner:
            raise exc.DeliveryUncertainError(
                method="POST", endpoint="POST /threads/:threadId/messages", idempotency_key="k" * 32
            ) from inner

    with pytest.raises(exc.DeliveryUncertainError) as info:
        fail()
    err = info.value
    assert err.__cause__ is original
    assert "unknown" in str(err)
    assert err.idempotency_key == "k" * 32
    assert err.method == "POST"


def test_circuit_open_error() -> None:
    err = exc.CircuitOpenError(retry_in=12.5)
    assert err.retry_in == 12.5
    assert "circuit" in str(err).lower()


def test_protocol_error_fields() -> None:
    err = exc.ProtocolError("bad content type", http_status=200, body_preview="<html>")
    assert err.http_status == 200
    assert err.body_preview == "<html>"
    assert exc.ProtocolError("x").body_preview is None


def test_local_rate_limit_errors() -> None:
    timeout = exc.RateLimitWaitTimeoutError(waited=1.5, needed=30.0, rule="bot-send")
    assert (timeout.waited, timeout.needed, timeout.rule) == (1.5, 30.0, "bot-send")
    assert "maximum wait" in str(timeout)
    full = exc.RateLimitQueueFullError("queue full", rule="bot-read")
    assert full.rule == "bot-read"
    assert not isinstance(full, exc.RateLimitError)


def test_webhook_verification_reason() -> None:
    err = exc.WebhookVerificationError(reason="stale_timestamp")
    assert err.reason == "stale_timestamp"
    assert "stale_timestamp" in str(err)
    assert exc.WebhookVerificationError("custom", reason="bad_signature").message == "custom"
    assert "unknown" in str(exc.WebhookVerificationError())


def test_closed_client_error_default() -> None:
    assert "closed" in str(exc.ClosedClientError())


def test_capability_error_default_attribute() -> None:
    assert exc.CapabilityError("nope").capability is None


def test_repr_never_includes_secrets_and_is_stable() -> None:
    err = exc.AnarchyError("hello")
    assert repr(err) == "AnarchyError('hello')"
    assert exc.AnarchyError().message == ""
