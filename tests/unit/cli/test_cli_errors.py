"""Human-readable, secret-free descriptions of SDK exceptions."""

from __future__ import annotations

import pytest

from AnarchyBots.cli._errors import describe_error
from AnarchyBots.exceptions import (
    AnarchyError,
    CapabilityError,
    CircuitOpenError,
    ClosedClientError,
    ConfigurationError,
    DeliveryUncertainError,
    NetworkError,
    ProtocolError,
    RateLimitQueueFullError,
    RequestTimeoutError,
    ValidationError,
    error_from_response,
)

TOKEN = "anb_test_secretsecretsecret"


def api(cause: str, status: int, **headers: str) -> AnarchyError:
    body = {
        "anarchy:statuscode": status,
        "anarchy:error": cause,
        "anarchy:message": f"server says {TOKEN}",
        "anarchy:field": "body.x",
    }
    return error_from_response(
        http_status=status, body=body, headers=headers, method="GET", endpoint="GET /me"
    )


class TestApiErrors:
    def test_invalid_token(self) -> None:
        report = describe_error(api("invalid_token", 401))
        assert "token was rejected" in report.summary
        assert "invalid_token" in report.summary
        assert "HTTP 401" in report.summary
        assert report.hint is not None
        assert report.cause == "invalid_token"
        assert report.http_status == 401

    def test_webhook_mode(self) -> None:
        report = describe_error(api("webhook_mode", 409))
        assert "polling refused" in report.summary
        assert report.hint is not None
        assert "exclusive" in report.hint

    def test_rate_limited_with_rule_and_retry_after(self) -> None:
        report = describe_error(
            api("rate_limited", 429, **{"Retry-After": "12", "X-RateLimit-Rule": "bot-send"})
        )
        assert "rate limited" in report.summary
        assert "bot-send" in report.summary
        assert "retry after 12" in report.summary

    def test_rate_limited_without_details(self) -> None:
        report = describe_error(api("rate_limited", 429))
        assert report.summary == "rate limited"

    @pytest.mark.parametrize(
        ("cause", "status"), [("unavailable", 503), ("live_unavailable", 503), ("image_busy", 503)]
    )
    def test_service_unavailable(self, cause: str, status: int) -> None:
        report = describe_error(api(cause, status))
        assert report.hint is not None
        assert "try again in a few seconds" in report.hint

    def test_other_api_errors_show_cause_status_and_field(self) -> None:
        report = describe_error(api("invalid_buttons", 400))
        assert "invalid_buttons" in report.summary
        assert "HTTP 400" in report.summary
        assert "[field body.x]" in report.summary

    def test_not_community_bot_hint(self) -> None:
        report = describe_error(api("not_community_bot", 403))
        assert report.hint == "Only community bots can use live rooms."

    def test_unknown_cause_is_still_described(self) -> None:
        report = describe_error(api("brand_new_cause", 418))
        assert "brand_new_cause" in report.summary

    def test_server_text_is_untrusted_and_its_secrets_are_redacted(self) -> None:
        report = describe_error(api("invalid_request", 400))
        assert TOKEN not in report.summary

    def test_hostile_server_text_cannot_inject_terminal_escapes(self) -> None:
        body = {
            "anarchy:statuscode": 400,
            "anarchy:error": "invalid_request",
            "anarchy:message": "\x1b[2Jboom\x07",
        }
        exc = error_from_response(http_status=400, body=body, method="GET", endpoint="GET /me")
        summary = describe_error(exc).summary
        assert "\x1b" not in summary
        assert "\x07" not in summary


class TestLocalErrors:
    def test_timeout(self) -> None:
        exc = RequestTimeoutError("read timed out", phase="read")
        assert "timed out (read)" in describe_error(exc).summary

    def test_network(self) -> None:
        report = describe_error(NetworkError("boom"))
        assert "could not reach the API" in report.summary
        assert report.hint is not None

    def test_uncertain_delivery(self) -> None:
        report = describe_error(
            DeliveryUncertainError("unknown", method="POST", endpoint="POST /x")
        )
        assert "may or may not" in report.summary

    @pytest.mark.parametrize(
        "exc",
        [ProtocolError("bad json"), CircuitOpenError("open"), RateLimitQueueFullError("full")],
    )
    def test_plain_messages(self, exc: AnarchyError) -> None:
        report = describe_error(exc)
        assert str(exc).split()[0] in report.summary
        assert report.type == type(exc).__name__

    @pytest.mark.parametrize(
        "exc", [ConfigurationError("bad config"), ValidationError("bad value", field="a.b")]
    )
    def test_config_and_validation(self, exc: AnarchyError) -> None:
        assert describe_error(exc).summary.startswith(("bad config", "a.b: bad value", "bad value"))

    def test_generic_sdk_errors(self) -> None:
        assert "closed" in describe_error(ClosedClientError("client is closed")).summary.lower()
        assert "capability" in describe_error(CapabilityError("capability missing")).summary.lower()

    def test_unexpected_exceptions_name_their_type(self) -> None:
        report = describe_error(RuntimeError(f"kaboom {TOKEN}"))
        assert report.summary.startswith("unexpected RuntimeError")
        assert TOKEN not in report.summary

    def test_as_dict_shape(self) -> None:
        data = describe_error(api("invalid_token", 401)).as_dict()
        assert set(data) == {"error"}
        assert set(data["error"]) == {"type", "cause", "httpStatus", "message", "hint"}


def test_api_errors_with_no_status_message_or_field_still_read_well() -> None:
    exc = error_from_response(
        http_status=418, body={"anarchy:error": "teapot"}, method="GET", endpoint="GET /me"
    )
    assert describe_error(exc).summary == "teapot (HTTP 418)"
    bare = error_from_response(http_status=None, body=None, method="GET", endpoint="GET /me")  # type: ignore[arg-type]
    assert describe_error(bare).summary == "api_error"
