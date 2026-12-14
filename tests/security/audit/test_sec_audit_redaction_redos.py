"""SA-01: redaction must run in (near) linear time on hostile text.

``redact_text`` is applied to every exception message, to server-supplied ``anarchy:message`` /
``anarchy:error`` strings and to log records. A pattern whose scan restarts at every ``\\b`` inside a
long run of scheme-legal characters (``a.a.a.a.``) made it quadratic: 40 k characters took ~9 s, so one
hostile response could stall a bot's event loop. These tests pin the fixed behaviour with a generous
wall-clock budget (the fixed code needs milliseconds)."""

from __future__ import annotations

import time

import pytest

from AnarchyBots.exceptions import APIError, ProtocolError, ValidationError, error_from_response
from AnarchyBots.utils.redact import preview, redact_headers, redact_mapping, redact_text

BUDGET_SECONDS = 1.0

# Each unit repeats thousands of times: every position is a word boundary inside a scheme-legal run.
HOSTILE_UNITS = ["a.", "a-", "a+", "a0.", "x.y-", "1.", "a+b.c-"]


def _elapsed(fn) -> float:  # type: ignore[no-untyped-def]
    start = time.perf_counter()
    fn()
    return time.perf_counter() - start


@pytest.mark.security
@pytest.mark.parametrize("unit", HOSTILE_UNITS)
def test_redact_text_is_linear_on_scheme_like_runs(unit: str) -> None:
    text = unit * (40_000 // len(unit))
    assert _elapsed(lambda: redact_text(text)) < BUDGET_SECONDS


@pytest.mark.security
def test_preview_truncates_before_redacting() -> None:
    hostile = "a." * 200_000  # 400 kB
    assert _elapsed(lambda: preview(hostile, 64)) < BUDGET_SECONDS
    assert len(preview(hostile, 64)) <= 64


@pytest.mark.security
def test_server_message_cannot_stall_error_construction() -> None:
    body = {"anarchy:error": "invalid_request", "anarchy:message": "a." * 20_000}
    assert _elapsed(lambda: error_from_response(http_status=400, body=body)) < BUDGET_SECONDS


@pytest.mark.security
def test_server_cause_cannot_stall_error_construction() -> None:
    body = {"anarchy:error": "a." * 20_000, "anarchy:message": "x"}
    err: APIError | None = None

    def build() -> None:
        nonlocal err
        err = error_from_response(http_status=400, body=body)

    assert _elapsed(build) < BUDGET_SECONDS
    assert err is not None
    assert err.cause is not None
    assert len(err.cause) <= 64  # clipped


@pytest.mark.security
def test_huge_nested_body_is_redacted_in_linear_time() -> None:
    body = {"anarchy:error": "invalid_request", "extra": ["a." * 20_000 for _ in range(20)]}
    assert _elapsed(lambda: error_from_response(http_status=400, body=body)) < 2.0


@pytest.mark.security
def test_exception_message_with_hostile_text_is_fast() -> None:
    hostile = "a." * 20_000
    for build in (
        lambda: ProtocolError(hostile),
        lambda: ValidationError(hostile),
        lambda: redact_headers({"X-Hostile": hostile}),
        lambda: redact_mapping({"k": hostile}),
    ):
        assert _elapsed(build) < BUDGET_SECONDS


@pytest.mark.security
@pytest.mark.parametrize(
    ("raw", "must_not_contain"),
    [
        ("proxy http://user:hunter2@proxy.example:3128 failed", "hunter2"),
        ("https://tok@host.example/x", "tok@"),
        ("Authorization: Bot anb_test_0123456789abcdef", "0123456789abcdef"),
        ("sig v1=" + "ab" * 32, "ab" * 32),
        ("jwt eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0.sig_part-1", "eyJzdWIi"),
        ("a." * 30 + "http://u:p4ss@h.example/", "p4ss"),
    ],
)
def test_redaction_still_removes_secrets_after_the_fix(raw: str, must_not_contain: str) -> None:
    assert must_not_contain not in redact_text(raw)
