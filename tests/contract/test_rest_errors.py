"""Every documented ``anarchy:error`` cause, delivered through both real clients, maps to its own exception class."""

from __future__ import annotations

import json
from pathlib import Path
from typing import TYPE_CHECKING

import pytest

from AnarchyBots.config import ClientConfig, RateLimitConfig, RetryConfig
from AnarchyBots.exceptions import (
    ERROR_CLASSES,
    APIError,
    CapabilityError,
    DeliveryUncertainError,
    EditWindowClosedError,
    InvalidCursorError,
    NotCommunityBotError,
    NotInChatError,
    ProtocolError,
    RateLimitError,
    UnknownAPIError,
    WebhookModeError,
)

if TYPE_CHECKING:
    from collections.abc import Callable

    from rest_harness import Api, Script

FIXTURES = Path(__file__).parents[1] / "fixtures"
CAUSES = sorted(p.stem for p in (FIXTURES / "errors").glob("*.json"))
NO_RETRY = ClientConfig(
    rate_limit=RateLimitConfig(enabled=False), retry=RetryConfig(max_attempts=1)
)


def _fx(name: str) -> dict[str, object]:
    return json.loads((FIXTURES / "errors" / name).read_text(encoding="utf-8"))  # type: ignore[no-any-return]


@pytest.mark.contract
@pytest.mark.parametrize("cause", CAUSES)
async def test_documented_cause_maps_to_its_class(
    cause: str, make_api: Callable[..., Api], script: Script
) -> None:
    fx = _fx(f"{cause}.json")
    response = fx["response"]  # type: ignore[index]
    script.push(
        response["body"], status=response["status"], headers=response["headers"], wrap=False
    )  # type: ignore[index]
    api = make_api(config=NO_RETRY)
    try:
        with pytest.raises(APIError) as caught:
            await api("me")
    finally:
        await api.aclose()
    err = caught.value
    assert type(err) is ERROR_CLASSES[cause]
    assert err.cause == cause
    assert err.http_status == response["status"]  # type: ignore[index]
    assert err.endpoint == "GET /me"
    assert "anb_test_" not in str(err)


@pytest.mark.contract
async def test_rate_limited_carries_retry_after_and_rule(
    make_api: Callable[..., Api], script: Script
) -> None:
    fx = _fx("rate_limited.json")
    response = fx["response"]  # type: ignore[index]
    script.push(response["body"], status=429, headers=response["headers"], wrap=False)  # type: ignore[index]
    api = make_api(config=NO_RETRY)
    try:
        with pytest.raises(RateLimitError) as caught:
            await api("messages.send", "48213", "hi")
    finally:
        await api.aclose()
    assert caught.value.retry_after == 2.0
    assert caught.value.rule == "bot-send"


@pytest.mark.contract
async def test_unknown_future_cause_is_unknown_api_error(
    make_api: Callable[..., Api], script: Script
) -> None:
    fx = _fx("_http/unknown_cause__4xx.json")
    response = fx["response"]  # type: ignore[index]
    script.push(
        response["body"], status=response["status"], headers=response["headers"], wrap=False
    )  # type: ignore[index]
    api = make_api(config=NO_RETRY)
    try:
        with pytest.raises(UnknownAPIError) as caught:
            await api("me")
    finally:
        await api.aclose()
    assert caught.value.cause


@pytest.mark.contract
async def test_http_200_carrying_an_api_error_is_raised(
    make_api: Callable[..., Api], script: Script
) -> None:
    fx = _fx("_http/api_error_in_200.json")
    script.push(fx["response"]["body"], status=200, wrap=False)  # type: ignore[index]
    api = make_api(config=NO_RETRY)
    try:
        with pytest.raises(NotInChatError):
            await api("messages.send", "48213", "hi")
    finally:
        await api.aclose()


@pytest.mark.contract
@pytest.mark.parametrize(
    "case", ["malformed_json_200", "json_array_200", "wrong_content_type_200", "non_json_502"]
)
async def test_unusable_answers_are_protocol_errors(
    case: str, make_api: Callable[..., Api], script: Script
) -> None:
    fx = _fx(f"_http/{case}.json")
    response = fx["response"]  # type: ignore[index]
    body_file = response.get("body_file")  # type: ignore[union-attr]
    raw = (FIXTURES / "errors" / "_http" / Path(body_file).name).read_bytes() if body_file else b""
    script.push(None, status=response["status"], headers=response["headers"], raw=raw)  # type: ignore[index]
    api = make_api(config=NO_RETRY)
    try:
        with pytest.raises((ProtocolError, APIError)):
            await api("me")
    finally:
        await api.aclose()


@pytest.mark.contract
async def test_edit_window_closed_and_live_causes_on_their_routes(
    make_api: Callable[..., Api], script: Script
) -> None:
    api = make_api(config=NO_RETRY)
    try:
        for cause, call, expected in (
            ("edit_window_closed", ("messages.edit", "48213", "90211"), EditWindowClosedError),
            ("not_community_bot", ("live.list_rooms",), NotCommunityBotError),
            ("invalid_cursor", ("events.poll",), InvalidCursorError),
            ("webhook_mode", ("events.poll",), WebhookModeError),
        ):
            response = _fx(f"{cause}.json")["response"]  # type: ignore[index]
            script.push(
                response["body"], status=response["status"], headers=response["headers"], wrap=False
            )  # type: ignore[index]
            kwargs = {"content": "late edit"} if cause == "edit_window_closed" else {}
            with pytest.raises(expected):
                await api(*call, **kwargs)
        assert issubclass(NotCommunityBotError, CapabilityError)
    finally:
        await api.aclose()


@pytest.mark.contract
async def test_lost_response_to_a_send_is_delivery_uncertain_and_keeps_the_key(
    make_api: Callable[..., Api], script: Script
) -> None:
    """A send whose answer never arrives must surface the key so the caller can retry the SAME send."""
    import httpx

    def lose_response(_request: httpx.Request) -> httpx.Response:
        raise httpx.ReadError("connection reset")

    script.fallback = lose_response
    api = make_api(config=NO_RETRY)
    try:
        with pytest.raises(DeliveryUncertainError) as caught:
            await api("messages.send", "48213", "hi", idempotency_key="my-send-1")
    finally:
        await api.aclose()
    assert caught.value.idempotency_key == "my-send-1"
