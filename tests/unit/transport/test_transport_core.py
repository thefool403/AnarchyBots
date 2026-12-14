"""Behavioural tests of the sync and async transports (identical expectations for both flavours)."""

from __future__ import annotations

import json
import socket
from pathlib import Path
from typing import Any

import httpx
import pytest

from AnarchyBots.config import CircuitBreakerConfig
from AnarchyBots.exceptions import (
    ERROR_CLASSES,
    APIError,
    CircuitOpenError,
    ConfigurationError,
    DeliveryUncertainError,
    InvalidRequestError,
    NetworkError,
    NotInChatError,
    ProtocolError,
    RateLimitError,
    RateLimitWaitTimeoutError,
    RequestTimeoutError,
    ServerError,
    ServiceUnavailableError,
    UnknownAPIError,
    ValidationError,
)
from AnarchyBots.transport import RequestSpec

FIXTURES = Path(__file__).resolve().parents[2] / "fixtures"
ERROR_CAUSES = sorted(p.stem for p in (FIXTURES / "errors").glob("*.json"))
HTTP_CASES = sorted(p.stem for p in (FIXTURES / "errors" / "_http").glob("*.json"))


# ============================================================================ wire shape
async def test_get_success_wire_shape(make, transport_kit):
    k = transport_kit
    h = make(k.ok({"bot": {"name": "DJ"}}))
    response = await h.request(k.get_me())

    request = h.script.requests[0]
    assert request.method == "GET"
    assert str(request.url) == "https://api.anarchyapps.org/bot-api/v1/me"
    assert request.headers["authorization"] == f"Bot {k.TOKEN}"
    assert request.headers["accept"] == "application/json"
    assert request.headers["user-agent"].startswith("AnarchyBots/")
    assert "unofficial" in request.headers["user-agent"]
    assert request.headers["accept-encoding"] == "identity"
    assert "idempotency-key" not in request.headers
    assert "content-type" not in request.headers

    assert response.http_status == 200
    assert response.data == {"bot": {"name": "DJ"}}
    assert response.statuscode == 0
    assert response.timestamp == "2026-11-11T12:00:00.123Z"
    assert response.duration == "4"
    assert response.attempts == 1
    assert response.replayed is False
    assert response.request_id
    assert response.raw["anarchy:statuscode"] == 0  # the original object is preserved
    assert "anarchy:statuscode" not in response.data


async def test_json_body_is_compact_utf8_with_keyed_header(make, transport_kit):
    k = transport_kit
    h = make(k.ok({"message": {"messageId": "1"}}))
    await h.request(k.send_message("¿Seguimos? ✓"))
    request = h.script.requests[0]
    assert h.script.bodies[0] == '{"content":"¿Seguimos? ✓"}'.encode()
    assert request.headers["content-type"] == "application/json"
    key = request.headers["idempotency-key"]
    assert len(key) == 32
    assert str(request.url).endswith("/threads/48213/messages")


async def test_raw_upload_sends_bytes_with_declared_content_type(make, transport_kit):
    k = transport_kit
    h = make(k.ok({"media": {"url": "https://x.example.test/media/a.webp"}}))
    payload = b"\x89PNG\r\n\x1a\n" + b"\x00" * 64
    response = await h.request(k.upload_media(payload))
    assert h.script.bodies[0] == payload
    assert h.script.requests[0].headers["content-type"] == "image/png"
    assert response.data["media"]["url"].endswith("a.webp")


async def test_query_parameters_are_encoded(make, transport_kit):
    k = transport_kit
    h = make(k.ok({"eventList": [], "cursor": "0", "missed": False}))
    spec = RequestSpec(
        "GET",
        "GET /events",
        "/events",
        query={"after": "17", "wait": "25", "types": "message,interaction"},
        safety="read",
        long_poll_wait=25,
    )
    await h.request(spec)
    params = h.script.requests[0].url.params
    assert params["after"] == "17"
    assert params["wait"] == "25"
    assert params["types"] == "message,interaction"


async def test_long_poll_read_timeout_is_wait_plus_margin(make, transport_kit):
    k = transport_kit
    seen: list[dict[str, Any]] = []

    def step(request: httpx.Request) -> httpx.Response:
        seen.append(dict(request.extensions["timeout"]))
        return k.ok({"eventList": [], "cursor": "0", "missed": False})

    h = make(step, step)
    poll = RequestSpec("GET", "GET /events", "/events", safety="read", long_poll_wait=25)
    await h.request(poll)
    await h.request(k.get_me())
    assert seen[0]["read"] == pytest.approx(35.0)
    assert seen[0]["connect"] == pytest.approx(5.0)
    assert seen[1]["read"] == pytest.approx(30.0)  # normal calls keep the normal read timeout


async def test_total_timeout_clamps_phase_timeouts(make, transport_kit):
    k = transport_kit
    seen: list[dict[str, Any]] = []

    def step(request: httpx.Request) -> httpx.Response:
        seen.append(dict(request.extensions["timeout"]))
        return k.ok()

    h = make(step, config=k.make_config(http={"total_timeout": 2.0}))
    await h.request(k.get_me())
    assert max(seen[0].values()) <= 2.0


async def test_empty_body_allowed_for_delete(make, transport_kit):
    k = transport_kit
    h = make(httpx.Response(200, content=b""), k.ok({}), httpx.Response(200, json={}))
    for _ in range(3):
        response = await h.request(k.delete_message())
        assert response.data == {}


# ============================================================================ error mapping
@pytest.mark.parametrize("cause", ERROR_CAUSES)
async def test_every_documented_error_cause_maps_to_its_class(cause, make, transport_kit):
    k = transport_kit
    fixture = json.loads((FIXTURES / "errors" / f"{cause}.json").read_text(encoding="utf-8"))
    h = make(k.fixture_response(f"errors/{cause}.json"), config=k.make_config(max_attempts=1))
    with pytest.raises(ERROR_CLASSES[cause]) as info:
        await h.request(k.get_me())
    err = info.value
    assert isinstance(err, APIError)
    assert err.cause == cause
    assert err.http_status == fixture["response"]["status"]
    assert err.anarchy_status == fixture["response"]["body"]["anarchy:statuscode"]
    assert err.method == "GET"
    assert err.endpoint == "GET /me"
    assert err.bot_id == "6f1c2b9e-3d4a-4e5f-8a7b-1c2d3e4f5a6b"
    assert err.attempt == 1
    assert err.request_id


async def test_unknown_4xx_cause_becomes_unknown_api_error(make, transport_kit):
    k = transport_kit
    h = make(
        k.fixture_response("errors/_http/unknown_cause__4xx.json"),
        config=k.make_config(max_attempts=1),
    )
    with pytest.raises(UnknownAPIError) as info:
        await h.request(k.get_me())
    assert info.value.cause
    assert info.value.http_status is not None
    assert 400 <= info.value.http_status < 500


async def test_unknown_5xx_cause_is_a_server_error_family(make, transport_kit):
    k = transport_kit
    h = make(
        k.fixture_response("errors/_http/unknown_cause__5xx.json"),
        config=k.make_config(max_attempts=1),
    )
    with pytest.raises(UnknownAPIError) as info:
        await h.request(k.get_me())
    assert isinstance(info.value, ServerError)
    assert info.value.cause == "upstream_down"


async def test_unknown_cause_with_field_keeps_field(make, transport_kit):
    k = transport_kit
    h = make(
        k.fixture_response("errors/_http/unknown_cause__with_field.json"),
        config=k.make_config(max_attempts=1),
    )
    with pytest.raises(UnknownAPIError) as info:
        await h.request(k.get_me())
    assert info.value.field


async def test_error_without_cause_is_unknown_api_error(make, transport_kit):
    k = transport_kit
    h = make(k.fixture_response("errors/_http/error_without_cause.json"))
    with pytest.raises(UnknownAPIError) as info:
        await h.request(k.get_me())
    assert info.value.cause is None
    assert info.value.http_status == 400
    assert h.script.calls == 1  # a 400 is never retried


async def test_http_status_mismatch_still_branches_on_cause(make, transport_kit):
    k = transport_kit
    h = make(k.fixture_response("errors/_http/error_status_mismatch.json"))
    with pytest.raises(InvalidRequestError):
        await h.request(k.get_me())


async def test_api_error_inside_http_200_is_raised(make, transport_kit):
    k = transport_kit
    h = make(k.fixture_response("errors/_http/api_error_in_200.json"))
    with pytest.raises(NotInChatError) as info:
        await h.request(k.get_me())
    assert info.value.http_status == 200
    assert info.value.cause == "not_in_chat"
    assert h.script.calls == 1


async def test_5xx_cause_inside_http_200_is_still_retried_for_reads(make, transport_kit):
    k = transport_kit
    body = k.envelope()
    body.update(
        {"anarchy:statuscode": 503, "anarchy:error": "unavailable", "anarchy:message": "restarting"}
    )
    h = make(httpx.Response(200, json=body), k.ok())
    response = await h.request(k.get_me())
    assert response.attempts == 2


async def test_non_json_5xx_is_retried_then_raises_protocol_error(make, transport_kit):
    k = transport_kit
    h = make(k.fixture_response("errors/_http/non_json_502.json"), repeat=True)
    with pytest.raises(ProtocolError) as info:
        await h.request(k.get_me())
    assert info.value.http_status == 502
    assert h.script.calls == 3  # gateway errors are retried for reads


async def test_non_json_5xx_recovers_on_retry(make, transport_kit):
    k = transport_kit
    h = make(k.fixture_response("errors/_http/non_json_502.json"), k.ok())
    response = await h.request(k.get_me())
    assert response.attempts == 2
    assert h.clock.sleeps == [0.5]


async def test_empty_500_body_is_protocol_error(make, transport_kit):
    k = transport_kit
    h = make(
        k.fixture_response("errors/_http/empty_body_500.json"), config=k.make_config(max_attempts=1)
    )
    with pytest.raises(ProtocolError) as info:
        await h.request(k.get_me())
    assert info.value.http_status == 500


@pytest.mark.parametrize(
    "case",
    [
        "malformed_json_200",
        "json_array_200",
        "json_scalar_200",
        "invalid_utf8_200",
        "wrong_content_type_200",
        "empty_body_200",
    ],
)
async def test_invalid_success_bodies_raise_protocol_error(case, make, transport_kit):
    k = transport_kit
    h = make(k.fixture_response(f"errors/_http/{case}.json"))
    with pytest.raises(ProtocolError) as info:
        await h.request(k.get_me())
    assert info.value.http_status == 200
    assert h.script.calls == 1  # an unreadable 2xx is not retried for reads either


async def test_missing_envelope_is_rejected_when_expected(make, transport_kit):
    k = transport_kit
    h = make(k.fixture_response("errors/_http/success_missing_envelope_keys.json"))
    with pytest.raises(ProtocolError, match="envelope"):
        await h.request(k.get_me())


async def test_missing_envelope_is_accepted_when_documented_bare(make, transport_kit):
    k = transport_kit
    h = make(k.fixture_response("errors/_http/success_missing_envelope_keys.json"))
    spec = RequestSpec(
        "GET", "GET /live-rooms", "/live-rooms", safety="read", expect_envelope=False
    )
    response = await h.request(spec)
    assert response.data == {"roomList": []}
    assert response.statuscode is None


async def test_redirects_are_never_followed(make, transport_kit):
    k = transport_kit
    h = make(k.fixture_response("errors/_http/redirect_302.json"))
    with pytest.raises(ProtocolError, match="redirect") as info:
        await h.request(k.get_me())
    assert info.value.http_status == 302
    assert h.script.calls == 1  # the Location was never requested; not retried even for reads


async def test_oversize_response_is_rejected_by_content_length(make, transport_kit):
    k = transport_kit
    big = httpx.Response(
        200, content=b"{" + b" " * 5000 + b"}", headers={"content-type": "application/json"}
    )
    h = make(big, config=k.make_config(http={"max_response_bytes": 2048}))
    with pytest.raises(ProtocolError, match="exceeds"):
        await h.request(k.get_me())


async def test_oversize_streamed_response_is_cut_off(make, transport_kit):
    k = transport_kit

    class Stream(httpx.SyncByteStream, httpx.AsyncByteStream):
        def __init__(self) -> None:
            self.sent = 0

        def __iter__(self):
            for _ in range(100):
                self.sent += 1
                yield b" " * 512

        async def __aiter__(self):
            for _ in range(100):
                self.sent += 1
                yield b" " * 512

    stream = Stream()
    resp = httpx.Response(200, headers={"content-type": "application/json"}, stream=stream)
    h = make(resp, config=k.make_config(http={"max_response_bytes": 2048}))
    with pytest.raises(ProtocolError, match="exceeds"):
        await h.request(k.get_me())
    assert stream.sent < 100  # stopped reading early instead of buffering everything


async def test_gzip_bomb_is_bounded_by_decoded_size(make, transport_kit):
    import gzip

    k = transport_kit
    bomb = gzip.compress(b'{"a":"' + b"a" * 5_000_000 + b'"}')
    resp = httpx.Response(
        200, content=bomb, headers={"content-type": "application/json", "content-encoding": "gzip"}
    )
    h = make(resp, config=k.make_config(http={"max_response_bytes": 100_000}))
    with pytest.raises(ProtocolError, match="exceeds"):
        await h.request(k.get_me())


# ============================================================================ 429 / 503 / Retry-After
async def test_429_honours_retry_after_and_charges_every_attempt(make, transport_kit):
    k = transport_kit
    limiter = k.StubLimiter()
    h = make(k.fixture_response("errors/rate_limited.json"), k.ok(), limiter=limiter)
    spec = k.send_message()
    response = await h.request(spec)
    assert response.attempts == 2
    assert h.clock.sleeps == [2.0]  # Retry-After: 2 takes precedence over the 0.5 backoff
    assert limiter.charged == 2  # the retry is charged again
    assert [n["status"] for n in limiter.notes] == [429, 200]
    assert limiter.notes[0]["rule"] == "bot-send"
    assert limiter.notes[0]["retry_after"] == 2.0
    assert limiter.notes[0]["thread_id"] == "48213"
    assert limiter.notes[0]["endpoint"] == "POST /threads/:threadId/messages"


async def test_429_without_retry_after_uses_exponential_backoff(make, transport_kit):
    k = transport_kit
    h = make(
        k.fixture_response("errors/_http/rate_limited__no_retry_after.json"),
        k.fixture_response("errors/_http/rate_limited__no_retry_after.json"),
        k.ok(),
    )
    response = await h.request(k.get_me())
    assert response.attempts == 3
    assert h.clock.sleeps == [0.5, 1.0]


async def test_429_with_garbage_retry_after_falls_back_to_backoff(make, transport_kit):
    k = transport_kit
    h = make(k.fixture_response("errors/_http/rate_limited__garbage_retry_after.json"), k.ok())
    await h.request(k.get_me())
    assert h.clock.sleeps == [0.5]


async def test_huge_retry_after_is_refused_not_slept(make, transport_kit):
    k = transport_kit
    h = make(k.fixture_response("errors/_http/rate_limited__huge_retry_after.json"))
    with pytest.raises(RateLimitError) as info:
        await h.request(k.get_me())
    assert info.value.retry_after == 86400.0
    assert info.value.rule == "bot-icon"
    assert h.clock.sleeps == []
    assert h.script.calls == 1


async def test_429_is_retried_even_for_unsafe_requests(make, transport_kit):
    k = transport_kit
    h = make(k.fixture_response("errors/rate_limited.json"), k.ok({"media": {"url": "u"}}))
    response = await h.request(k.upload_media())
    assert response.attempts == 2  # 429 = certain-not-processed


async def test_429_exhaustion_raises_rate_limit_error(make, transport_kit):
    k = transport_kit
    h = make(k.fixture_response("errors/rate_limited.json"), repeat=True)
    with pytest.raises(RateLimitError):
        await h.request(k.get_me())
    assert h.script.calls == 3
    assert h.clock.sleeps == [2.0, 2.0]


async def test_503_is_retried_for_reads_with_retry_after(make, transport_kit):
    k = transport_kit
    h = make(k.fixture_response("errors/unavailable.json"), k.ok())
    response = await h.request(k.get_me())
    assert response.attempts == 2
    assert len(h.clock.sleeps) == 1
    assert h.clock.sleeps[0] >= 0.5 - 1e-9


async def test_503_without_retry_after_backs_off(make, transport_kit):
    k = transport_kit
    h = make(k.fixture_response("errors/_http/unavailable__no_retry_after.json"), k.ok())
    await h.request(k.get_me())
    assert h.clock.sleeps == [0.5]


async def test_max_attempts_one_disables_retries(make, transport_kit):
    k = transport_kit
    h = make(k.fixture_response("errors/unavailable.json"), config=k.make_config(max_attempts=1))
    with pytest.raises(ServiceUnavailableError):
        await h.request(k.get_me())
    assert h.script.calls == 1


async def test_max_elapsed_stops_retrying(make, transport_kit):
    k = transport_kit
    h = make(httpx.ConnectError("refused"), config=k.make_config(base_delay=2.0, max_elapsed=1.0))
    with pytest.raises(NetworkError):
        await h.request(k.get_me())
    assert h.script.calls == 1
    assert h.clock.sleeps == []


async def test_retry_reads_false_disables_network_retries_but_not_429(make, transport_kit):
    k = transport_kit
    h = make(httpx.ReadError("reset"), config=k.make_config(retry_reads=False))
    with pytest.raises(NetworkError):
        await h.request(k.get_me())
    assert h.script.calls == 1

    h2 = make(
        k.fixture_response("errors/rate_limited.json"),
        k.ok(),
        config=k.make_config(retry_reads=False),
    )
    assert (await h2.request(k.get_me())).attempts == 2


# ============================================================================ safety classes
async def test_keyed_retry_reuses_key_and_identical_body_and_detects_replay(make, transport_kit):
    k = transport_kit
    replay = k.ok({"message": {"messageId": "90211"}}, headers={"Idempotent-Replayed": "true"})
    h = make(httpx.ReadTimeout("slow"), k.fixture_response("errors/unavailable.json"), replay)
    response = await h.request(k.send_message("hello"))
    assert response.replayed is True
    assert response.attempts == 3
    keys = {r.headers["idempotency-key"] for r in h.script.requests}
    assert len(keys) == 1
    assert len(set(h.script.bodies)) == 1  # byte-identical payload on every attempt


async def test_keyed_key_is_generated_once_per_logical_send_and_differs_between_sends(
    make, transport_kit
):
    k = transport_kit
    h = make(k.ok(), k.ok())
    await h.request(k.send_message("a"))
    await h.request(k.send_message("a"))
    first, second = (r.headers["idempotency-key"] for r in h.script.requests)
    assert first != second


async def test_caller_supplied_key_is_used_verbatim(make, transport_kit):
    k = transport_kit
    h = make(k.ok())
    await h.request(k.send_message(key="pedido-42"))
    assert h.script.requests[0].headers["idempotency-key"] == "pedido-42"


async def test_keyed_timeouts_exhaust_into_delivery_uncertain_with_same_key(make, transport_kit):
    k = transport_kit
    h = make(httpx.ReadTimeout("t"), repeat=True)
    with pytest.raises(DeliveryUncertainError) as info:
        await h.request(k.send_message(key="k-1"))
    err = info.value
    assert h.script.calls == 3
    assert {r.headers["idempotency-key"] for r in h.script.requests} == {"k-1"}
    assert err.idempotency_key == "k-1"
    assert err.method == "POST"
    assert err.endpoint == "POST /threads/:threadId/messages"
    assert err.request_id
    assert isinstance(err.__cause__, RequestTimeoutError)
    assert "SAME idempotency key" in str(err)


async def test_app_level_retry_with_same_key_and_body_is_allowed_after_uncertain(
    make, transport_kit
):
    k = transport_kit
    h = make(httpx.ReadTimeout("t"), k.ok(), config=k.make_config(max_attempts=1))
    with pytest.raises(DeliveryUncertainError):
        await h.request(k.send_message("same", key="k-2"))
    response = await h.request(k.send_message("same", key="k-2"))
    assert response.http_status == 200


async def test_reusing_a_key_for_a_different_payload_is_a_validation_error(make, transport_kit):
    k = transport_kit
    h = make(k.ok(), k.ok())
    await h.request(k.send_message("one", key="dup"))
    with pytest.raises(ValidationError, match="different request"):
        await h.request(k.send_message("two", key="dup"))
    assert h.script.calls == 1  # the conflicting send never hit the network


async def test_keyed_500_is_uncertain_not_retried(make, transport_kit):
    k = transport_kit
    h = make(k.fixture_response("errors/internal.json"))
    with pytest.raises(DeliveryUncertainError) as info:
        await h.request(k.send_message())
    assert h.script.calls == 1
    assert isinstance(info.value.__cause__, ServerError)


async def test_keyed_beyond_dedup_window_is_refused(make, transport_kit):
    k = transport_kit
    clock_holder: dict[str, Any] = {}

    def slow_timeout(_request: httpx.Request) -> httpx.Response:
        clock_holder["clock"].advance(590.0)
        raise httpx.ReadTimeout("t")

    def slower_timeout(_request: httpx.Request) -> httpx.Response:
        clock_holder["clock"].advance(20.0)
        raise httpx.ReadTimeout("t")

    h = make(
        slow_timeout,
        slower_timeout,
        k.ok(),
        config=k.make_config(max_attempts=5, max_elapsed=100_000.0, http={"total_timeout": None}),
    )
    clock_holder["clock"] = h.clock
    with pytest.raises(DeliveryUncertainError):
        await h.request(k.send_message(key="old"))
    assert h.script.calls == 2  # the third attempt would exceed the server's 10-minute guarantee


async def test_unsafe_read_timeout_is_uncertain_and_not_retried(make, transport_kit):
    k = transport_kit
    h = make(httpx.ReadTimeout("slow"))
    with pytest.raises(DeliveryUncertainError) as info:
        await h.request(k.patch_me())
    assert info.value.idempotency_key is None
    assert isinstance(info.value.__cause__, RequestTimeoutError)
    assert h.script.calls == 1


@pytest.mark.parametrize(
    "exc", [httpx.ConnectError("refused"), httpx.ConnectTimeout("t"), httpx.PoolTimeout("p")]
)
async def test_unsafe_failures_before_sending_are_retried(exc, make, transport_kit):
    k = transport_kit
    h = make(exc, k.ok())
    response = await h.request(k.upload_media())
    assert response.attempts == 2


async def test_unsafe_503_is_uncertain_by_default(make, transport_kit):
    k = transport_kit
    h = make(k.fixture_response("errors/unavailable.json"))
    with pytest.raises(DeliveryUncertainError) as info:
        await h.request(k.patch_me())
    assert isinstance(info.value.__cause__, ServiceUnavailableError)
    assert h.script.calls == 1


async def test_unsafe_503_is_retried_when_explicitly_enabled(make, transport_kit):
    k = transport_kit
    h = make(
        k.fixture_response("errors/unavailable.json"),
        k.ok(),
        config=k.make_config(retry_unsafe_on_503=True),
    )
    assert (await h.request(k.patch_me())).attempts == 2


async def test_image_busy_is_retried_even_for_unsafe_uploads(make, transport_kit):
    k = transport_kit
    h = make(k.fixture_response("errors/image_busy.json"), k.ok({"media": {"url": "u"}}))
    assert (await h.request(k.upload_media())).attempts == 2


async def test_unsafe_4xx_is_a_plain_api_error_not_uncertain(make, transport_kit):
    k = transport_kit
    h = make(k.fixture_response("errors/invalid_image.json"))
    with pytest.raises(APIError) as info:
        await h.request(k.upload_media())
    assert not isinstance(info.value, DeliveryUncertainError)


async def test_idempotent_delete_is_retried_on_network_errors(make, transport_kit):
    k = transport_kit
    h = make(httpx.ReadError("reset"), k.ok({}))
    assert (await h.request(k.delete_message())).attempts == 2


# ============================================================================ network failures
@pytest.mark.parametrize(
    ("make_exc", "reason"),
    [
        (
            lambda tk: tk.chained(httpx.ConnectError("x"), socket.gaierror(11001, "no such host")),
            "dns",
        ),
        (
            lambda tk: tk.chained(httpx.ConnectError("x"), ConnectionRefusedError()),
            "connection_refused",
        ),
        (lambda tk: httpx.ConnectError("generic"), "connect"),
        (lambda tk: httpx.RemoteProtocolError("closed"), "connection_reset"),
        (lambda tk: httpx.ReadError("reset"), "read_error"),
        (lambda tk: httpx.WriteError("broken pipe"), "write_error"),
        (lambda tk: httpx.ProxyError("proxy down"), "proxy"),
    ],
)
async def test_network_failure_reasons(make_exc, reason, make, transport_kit):
    k = transport_kit
    h = make(make_exc(k), repeat=True)
    with pytest.raises(NetworkError) as info:
        await h.request(k.get_me())
    assert info.value.reason == reason
    assert h.script.calls == 3  # transient: retried until exhaustion
    assert h.clock.sleeps == [0.5, 1.0]


async def test_tls_failures_are_never_retried(make, transport_kit):
    k = transport_kit
    h = make(k.tls_error(), repeat=True)
    with pytest.raises(NetworkError) as info:
        await h.request(k.get_me())
    assert info.value.reason == "tls"
    assert h.script.calls == 1


@pytest.mark.parametrize(
    ("exc", "phase"),
    [
        (httpx.ConnectTimeout("t"), "connect"),
        (httpx.ReadTimeout("t"), "read"),
        (httpx.WriteTimeout("t"), "write"),
        (httpx.PoolTimeout("t"), "pool"),
    ],
)
async def test_timeout_phases(exc, phase, make, transport_kit):
    k = transport_kit
    h = make(exc, config=k.make_config(max_attempts=1))
    with pytest.raises(RequestTimeoutError) as info:
        await h.request(k.get_me())
    assert info.value.phase == phase


async def test_pool_exhaustion_is_a_pool_timeout_and_retried(make, transport_kit):
    k = transport_kit
    h = make(httpx.PoolTimeout("no free connection"), k.ok())
    assert (await h.request(k.get_me())).attempts == 2


async def test_local_protocol_errors_are_not_retried(make, transport_kit):
    k = transport_kit
    h = make(httpx.LocalProtocolError("bad header"), repeat=True)
    with pytest.raises(ProtocolError):
        await h.request(k.get_me())
    assert h.script.calls == 1


# ============================================================================ limiter
async def test_limiter_errors_propagate_without_sending(make, transport_kit):
    k = transport_kit
    limiter = k.StubLimiter(fail_on=1, error=RateLimitWaitTimeoutError("too long", needed=99.0))
    h = make(k.ok(), limiter=limiter)
    with pytest.raises(RateLimitWaitTimeoutError):
        await h.request(k.get_me())
    assert h.script.calls == 0


async def test_limiter_failure_after_ambiguous_attempt_is_reported_as_uncertain(
    make, transport_kit
):
    k = transport_kit
    limiter = k.StubLimiter(fail_on=2, error=RateLimitWaitTimeoutError("too long"))
    h = make(httpx.ReadTimeout("t"), k.ok(), limiter=limiter)
    with pytest.raises(DeliveryUncertainError) as info:
        await h.request(k.send_message(key="k-lim"))
    assert isinstance(info.value.__cause__, RateLimitWaitTimeoutError)
    assert h.script.calls == 1


async def test_limiter_note_failure_does_not_break_the_request(make, transport_kit):
    k = transport_kit

    class Broken(k.StubLimiter):
        def note_response(self, *args: Any, **kwargs: Any) -> None:
            raise RuntimeError("limiter bug")

    h = make(k.ok(), limiter=Broken())
    assert (await h.request(k.get_me())).http_status == 200


# ============================================================================ circuit breaker
async def test_breaker_opens_after_consecutive_outages_and_recovers(make, transport_kit):
    k = transport_kit
    cfg = k.make_config(
        max_attempts=1,
        circuit_breaker=CircuitBreakerConfig(failure_threshold=2, recovery_timeout=30.0),
    )
    h = make(httpx.ReadError("x"), httpx.ReadError("y"), k.ok(), config=cfg)
    for _ in range(2):
        with pytest.raises(NetworkError):
            await h.request(k.get_me())
    with pytest.raises(CircuitOpenError) as info:
        await h.request(k.get_me())
    assert isinstance(info.value.__cause__, NetworkError)  # persistent failure stays visible
    assert h.script.calls == 2  # nothing was sent while open

    h.clock.advance(31.0)
    assert (await h.request(k.get_me())).http_status == 200  # half-open probe succeeded
    assert h.transport.executor.breaker.state == "closed"


async def test_rate_limits_and_client_errors_do_not_trip_the_breaker(make, transport_kit):
    k = transport_kit
    cfg = k.make_config(
        max_attempts=1,
        circuit_breaker=CircuitBreakerConfig(failure_threshold=2, recovery_timeout=30.0),
    )
    h = make(
        k.fixture_response("errors/rate_limited.json"),
        k.fixture_response("errors/rate_limited.json"),
        k.fixture_response("errors/chat_not_found.json"),
        k.ok(),
        config=cfg,
    )
    for _ in range(3):
        with pytest.raises(APIError):
            await h.request(k.get_me())
    assert (await h.request(k.get_me())).http_status == 200


# ============================================================================ credentials
async def test_replace_credentials_takes_effect_on_next_attempt(make, transport_kit):
    from AnarchyBots.auth import StaticCredentialProvider

    k = transport_kit
    h = make(k.ok(), k.ok())
    await h.request(k.get_me())
    h.transport.replace_credentials(StaticCredentialProvider("anb_test_ROTATEDtokenROTATEDtoken"))
    await h.request(k.get_me())
    assert h.script.requests[0].headers["authorization"] == f"Bot {k.TOKEN}"
    assert h.script.requests[1].headers["authorization"] == "Bot anb_test_ROTATEDtokenROTATEDtoken"


async def test_invalid_token_is_never_retried(make, transport_kit):
    k = transport_kit
    h = make(k.fixture_response("errors/invalid_token.json"), repeat=True)
    with pytest.raises(APIError) as info:
        await h.request(k.get_me())
    assert info.value.cause == "invalid_token"
    assert h.script.calls == 1


async def test_failing_credential_provider_surfaces_configuration_error(flavor, transport_kit):
    from AnarchyBots.auth import CallableCredentialProvider

    k = transport_kit

    def boom() -> str:
        raise ConfigurationError("no token available")

    script = k.Script(k.ok())
    h = k.Harness(flavor, script)
    h.transport.replace_credentials(CallableCredentialProvider(boom))
    with pytest.raises(ConfigurationError):
        await h.request(k.get_me())
    assert script.calls == 0
    await h.close()


# ============================================================================ lifecycle
async def test_closed_transport_rejects_requests_and_close_is_idempotent(make, transport_kit):
    from AnarchyBots.exceptions import ClosedClientError

    k = transport_kit
    h = make(k.ok())
    await h.close()
    await h.close()
    with pytest.raises(ClosedClientError):
        await h.request(k.get_me())
    assert h.transport.closed is True


async def test_pool_stats_count_requests_attempts_retries_errors(make, transport_kit):
    k = transport_kit
    h = make(
        k.fixture_response("errors/unavailable.json"),
        k.ok(),
        k.fixture_response("errors/chat_not_found.json"),
    )
    await h.request(k.get_me())
    with pytest.raises(APIError):
        await h.request(k.get_me())
    stats = h.transport.pool_stats()
    assert stats.requests_total == 2
    assert stats.attempts_total == 3
    assert stats.retries_total == 1
    assert stats.errors_total == 1
    assert stats.in_flight == 0
    assert stats.max_connections == 100
    assert stats.closed is False


async def test_oversized_request_body_is_rejected_before_sending(make, transport_kit):
    k = transport_kit
    h = make(k.ok())
    spec = RequestSpec(
        "POST", "POST /media", "/media", content=b"x" * (1_048_576 + 1), content_type="image/png"
    )
    with pytest.raises(ValidationError, match="limit"):
        await h.request(spec)
    assert h.script.calls == 0
