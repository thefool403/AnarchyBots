"""The sans-IO RequestExecutor driven directly (no httpx client, no event loop)."""

from __future__ import annotations

import httpx
import pytest

from AnarchyBots.config import CircuitBreakerConfig, ClientConfig, HTTPConfig, RetryConfig
from AnarchyBots.exceptions import (
    APIError,
    CircuitOpenError,
    DeliveryUncertainError,
    NotInChatError,
    ProtocolError,
    RateLimitedError,
    RequestTimeoutError,
    ValidationError,
)
from AnarchyBots.testing.clock import FakeClock
from AnarchyBots.transport import RawResponse, RequestExecutor, RequestSpec


def make_executor(**retry: object) -> tuple[RequestExecutor, FakeClock]:
    clock = FakeClock()
    cfg = ClientConfig(retry=RetryConfig(jitter="none", **retry))  # type: ignore[arg-type]
    return RequestExecutor(cfg, clock=clock, bot_id_getter=lambda: "bot-1"), clock


def raw(status: int, body: bytes | str, headers: dict[str, str] | None = None) -> RawResponse:
    content = body.encode() if isinstance(body, str) else body
    base = {"content-type": "application/json"}
    base.update(headers or {})
    return RawResponse(status, httpx.Headers(base), content)


GET_ME = RequestSpec("GET", "GET /me", "/me", safety="read")
SEND = RequestSpec(
    "POST",
    "POST /threads/:threadId/messages",
    "/threads/1/messages",
    json={"content": "hi"},
    thread_id="1",
    safety="keyed",
)
PATCH = RequestSpec("PATCH", "PATCH /me", "/me", json={"status": "x"}, safety="unsafe")
OK_BODY = '{"anarchy:statuscode":0,"anarchy:timestamp":"t","anarchy:duration":"1","bot":{}}'


def test_start_serialises_once_and_registers_the_key():
    ex, _ = make_executor()
    state = ex.start(SEND)
    assert state.content == b'{"content":"hi"}'
    assert state.idempotency_key
    assert len(state.idempotency_key) == 32
    assert state.headers["Idempotency-Key"] == state.idempotency_key
    assert state.headers["Content-Type"] == "application/json"
    assert state.attempts == 0
    assert len(ex.tracker) == 1
    plain = ex.start(GET_ME)
    assert plain.content is None
    assert plain.idempotency_key is None
    assert "Content-Type" not in plain.headers


def test_start_rejects_unserialisable_and_oversized_bodies():
    ex, _ = make_executor()
    bad = RequestSpec("POST", "POST /me", "/me", json={"x": object()}, safety="unsafe")
    with pytest.raises(ValidationError):
        ex.start(bad)
    nan = RequestSpec("POST", "POST /me", "/me", json={"x": float("nan")}, safety="unsafe")
    with pytest.raises(ValidationError):
        ex.start(nan)
    big = RequestSpec("POST", "POST /me", "/me", json={"x": "a" * 1_100_000}, safety="unsafe")
    with pytest.raises(ValidationError, match="limit"):
        ex.start(big)


def test_begin_attempt_describes_the_attempt_without_credentials():
    ex, _ = make_executor()
    state = ex.start(SEND)
    plan = ex.begin_attempt(state)
    assert plan.attempt == 1
    assert plan.url == "https://api.anarchyapps.org/bot-api/v1/threads/1/messages"
    assert "Authorization" not in plan.headers
    assert plan.info.headers["Authorization"] == "***"
    assert plan.info.endpoint == "POST /threads/:threadId/messages"
    assert plan.timeout.read == 30.0
    assert plan.remaining == pytest.approx(120.0)


def test_total_timeout_before_an_attempt():
    cfg = ClientConfig(http=HTTPConfig(total_timeout=5.0))
    clock = FakeClock()
    ex = RequestExecutor(cfg, clock=clock)
    state = ex.start(GET_ME)
    clock.advance(6.0)
    with pytest.raises(RequestTimeoutError) as info:
        ex.begin_attempt(state)
    assert info.value.phase == "total"


def test_total_timeout_after_an_ambiguous_attempt_is_uncertain():
    cfg = ClientConfig(http=HTTPConfig(total_timeout=5.0))
    clock = FakeClock()
    ex = RequestExecutor(cfg, clock=clock)
    state = ex.start(PATCH)
    ex.begin_attempt(state)
    action = ex.on_exception(state, httpx.ReadTimeout("t"), 1.0)
    assert action.kind == "raise"  # unsafe + ambiguous: never retried
    state2 = ex.start(SEND)
    ex.begin_attempt(state2)
    action2 = ex.on_exception(state2, httpx.ReadTimeout("t"), 1.0)
    assert action2.kind == "retry"
    clock.advance(6.0)
    with pytest.raises(DeliveryUncertainError) as info:
        ex.begin_attempt(state2)
    assert isinstance(info.value.__cause__, RequestTimeoutError)


def test_success_action_carries_parsed_response_and_view():
    ex, _ = make_executor()
    state = ex.start(GET_ME)
    ex.begin_attempt(state)
    action = ex.on_response(state, raw(200, OK_BODY, {"Idempotent-Replayed": "TRUE"}), 0.25)
    assert action.kind == "done"
    assert action.response.data == {"bot": {}}
    assert action.response.replayed is True
    assert action.response_info.http_status == 200
    assert action.response_info.duration == 0.25
    assert action.error_info is None


def test_429_action_is_a_retry_with_views():
    ex, _ = make_executor()
    state = ex.start(GET_ME)
    ex.begin_attempt(state)
    body = '{"anarchy:statuscode":2105,"anarchy:error":"rate_limited","anarchy:message":"Too many requests"}'
    action = ex.on_response(
        state, raw(429, body, {"Retry-After": "3", "X-RateLimit-Rule": "bot-read"}), 0.1
    )
    assert action.kind == "retry"
    assert action.delay == 3.0
    assert action.reason == "rate_limited"
    assert action.rule == "bot-read"
    assert action.retry_after == 3.0
    assert isinstance(action.error, RateLimitedError)
    assert action.error.rule == "bot-read"
    assert action.retry_info.next_attempt == 2
    assert action.error_info.will_retry is True


def test_final_error_action_for_non_retryable_status():
    ex, _ = make_executor()
    state = ex.start(GET_ME)
    ex.begin_attempt(state)
    body = '{"anarchy:statuscode":3210,"anarchy:error":"not_in_chat","anarchy:message":"no"}'
    action = ex.on_response(state, raw(403, body), 0.1)
    assert action.kind == "raise"
    assert isinstance(action.error, NotInChatError)
    assert action.reason == "non_retryable"
    assert action.retry_info is None


def test_limiter_facts():
    r = raw(429, "{}", {"Retry-After": "7", "X-RateLimit-Rule": "bot-thread"})
    assert RequestExecutor.limiter_facts(r, 0.0) == (429, "bot-thread", 7.0)
    assert RequestExecutor.limiter_facts(raw(200, "{}"), 0.0) == (200, None, None)


def test_api_error_in_2xx_uses_the_cause_table_for_retry_semantics():
    ex, _ = make_executor()
    state = ex.start(GET_ME)
    ex.begin_attempt(state)
    body = '{"anarchy:statuscode":503,"anarchy:error":"unavailable","anarchy:message":"restarting"}'
    action = ex.on_response(state, raw(200, body), 0.1)
    assert action.kind == "retry"
    assert isinstance(action.error, APIError)
    assert action.error.http_status == 200


def test_unknown_future_cause_inside_2xx_is_not_retried():
    ex, _ = make_executor()
    state = ex.start(GET_ME)
    ex.begin_attempt(state)
    body = '{"anarchy:statuscode":9999,"anarchy:error":"brand_new_cause"}'
    action = ex.on_response(state, raw(200, body), 0.1)
    assert action.kind == "raise"
    assert action.error.cause == "brand_new_cause"


@pytest.mark.parametrize("status", [100, 101, 301, 302, 303, 307, 308, 304])
def test_non_final_statuses_are_protocol_errors(status):
    ex, _ = make_executor()
    state = ex.start(SEND)
    ex.begin_attempt(state)
    action = ex.on_response(state, raw(status, b""), 0.1)
    assert action.kind == "raise"
    assert isinstance(action.error, ProtocolError)  # a redirect is a refusal: never "uncertain"
    assert action.error.http_status == status


def test_unreadable_2xx_on_a_state_change_is_uncertain():
    ex, _ = make_executor()
    state = ex.start(PATCH)
    ex.begin_attempt(state)
    action = ex.on_response(
        state, raw(200, b"<html>oops</html>", {"content-type": "text/html"}), 0.1
    )
    assert action.kind == "raise"
    assert isinstance(action.error, DeliveryUncertainError)
    assert isinstance(action.error.__cause__, ProtocolError)


def test_overflow_flag_is_a_protocol_error():
    ex, _ = make_executor()
    state = ex.start(GET_ME)
    ex.begin_attempt(state)
    action = ex.on_response(state, RawResponse(200, httpx.Headers(), b"", overflow=True), 0.1)
    assert action.kind == "raise"
    assert isinstance(action.error, ProtocolError)
    assert "exceeds" in str(action.error)


def test_on_total_timeout_marks_state_changes_uncertain():
    ex, _ = make_executor()
    state = ex.start(SEND)
    ex.begin_attempt(state)
    action = ex.on_total_timeout(state, 1.0)
    assert action.kind == "raise"
    assert isinstance(action.error, DeliveryUncertainError)
    read_state = ex.start(GET_ME)
    ex.begin_attempt(read_state)
    assert isinstance(ex.on_total_timeout(read_state, 1.0).error, RequestTimeoutError)


def test_release_frees_a_half_open_probe_slot():
    clock = FakeClock()
    cfg = ClientConfig(
        retry=RetryConfig(
            jitter="none",
            max_attempts=1,
            circuit_breaker=CircuitBreakerConfig(failure_threshold=1, recovery_timeout=10.0),
        )
    )
    ex = RequestExecutor(cfg, clock=clock)
    first = ex.start(GET_ME)
    ex.begin_attempt(first)
    ex.on_exception(first, httpx.ReadError("x"), 0.1)  # opens the breaker
    with pytest.raises(CircuitOpenError):
        ex.begin_attempt(ex.start(GET_ME))
    clock.advance(11.0)
    probe = ex.start(GET_ME)
    ex.begin_attempt(probe)  # takes the only half-open slot
    with pytest.raises(CircuitOpenError):
        ex.begin_attempt(ex.start(GET_ME))
    ex.release(probe)  # e.g. the caller was cancelled
    ex.begin_attempt(ex.start(GET_ME))  # slot is available again


def test_expired_key_blocks_a_late_attempt():
    cfg = ClientConfig(
        retry=RetryConfig(jitter="none", max_attempts=5, max_elapsed=100_000.0),
        http=HTTPConfig(total_timeout=None),
    )
    clock = FakeClock()
    ex = RequestExecutor(cfg, clock=clock)
    state = ex.start(SEND)
    ex.begin_attempt(state)
    action = ex.on_exception(state, httpx.ReadTimeout("t"), 1.0)
    assert action.kind == "retry"
    clock.advance(601.0)  # the key outlived the server's dedup window while we waited
    with pytest.raises(DeliveryUncertainError, match="expired") as info:
        ex.begin_attempt(state)
    assert "deduplication" in str(info.value.__cause__)
    assert "SAME idempotency key" not in str(info.value)  # that advice would be wrong now


def test_abort_error_wraps_only_after_an_ambiguous_state_change():
    ex, _ = make_executor()
    original = RuntimeError("limiter exploded")
    read_state = ex.start(GET_ME)
    assert ex.abort_error(read_state, original) is original
    state = ex.start(SEND)
    assert ex.abort_error(state, original) is original  # nothing sent yet
    ex.begin_attempt(state)
    ex.on_exception(state, httpx.ReadTimeout("t"), 1.0)
    wrapped = ex.abort_error(state, original)
    assert isinstance(wrapped, DeliveryUncertainError)
    assert wrapped.__cause__ is original
