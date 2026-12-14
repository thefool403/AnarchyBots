"""``error_from_response``, attribute population, redaction and Hypothesis payload fuzzing."""

from __future__ import annotations

import httpx
import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from AnarchyBots import exceptions as exc
from AnarchyBots.exceptions import error_from_response, parse_retry_after

TOKEN = "anb_test_0123456789abcdef0123456789abcdef"


def _body(
    cause: str | None, code: int = 400, message: str = "boom", **extra: object
) -> dict[str, object]:
    body: dict[str, object] = {"anarchy:statuscode": code, "anarchy:message": message, **extra}
    if cause is not None:
        body["anarchy:error"] = cause
    return body


def test_basic_mapping_and_attributes() -> None:
    err = error_from_response(
        http_status=400,
        body=_body(
            "invalid_request", 400, "Invalid request", **{"anarchy:field": "body.buttons.0.label"}
        ),
        headers={},
        method="POST",
        endpoint="POST /threads/:threadId/messages",
        bot_id="6f1c2b9e-3d4a-4e5f-8a7b-1c2d3e4f5a6b",
        attempt=2,
        request_id="req-1",
    )
    assert type(err) is exc.InvalidRequestError
    assert err.http_status == 400
    assert err.anarchy_status == 400
    assert err.cause == "invalid_request"
    assert err.safe_message == "Invalid request"
    assert err.field == "body.buttons.0.label"
    assert err.method == "POST"
    assert err.endpoint == "POST /threads/:threadId/messages"
    assert err.bot_id.startswith("6f1c")
    assert err.attempt == 2
    assert err.request_id == "req-1"
    assert err.replayed is False
    assert err.retry_after is None
    assert err.rule is None
    assert "body.buttons.0.label" in str(err)
    assert "POST /threads/:threadId/messages" in str(err)


def test_rate_limited_reads_headers_case_insensitively() -> None:
    headers = {"RETRY-AFTER": "7.5", "x-ratelimit-rule": "bot-thread"}
    err = error_from_response(
        http_status=429, body=_body("rate_limited", 2105, "Too many requests"), headers=headers
    )
    assert isinstance(err, exc.RateLimitError)
    assert type(err) is exc.RateLimitedError
    assert err.retry_after == 7.5
    assert err.rule == "bot-thread"
    assert err.anarchy_status == 2105


def test_accepts_httpx_headers() -> None:
    headers = httpx.Headers(
        {"Retry-After": "2", "X-RateLimit-Rule": "bot-send", "Idempotent-Replayed": "true"}
    )
    err = error_from_response(http_status=503, body=_body("unavailable", 503), headers=headers)
    assert isinstance(err, exc.ServiceUnavailableError)
    assert err.retry_after == 2.0
    assert err.rule == "bot-send"
    assert err.replayed is True


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("3", 3.0),
        (" 12.5 ", 12.5),
        (0, 0.0),
        (4, 4.0),
        ("0", 0.0),
        ("-1", None),
        ("nan", None),
        ("inf", None),
        ("Wed, 21 Oct 2026 07:28:00 GMT", None),
        ("", None),
        ("soon", None),
        (None, None),
        (True, None),
        (-2, None),
        (float("nan"), None),
    ],
)
def test_parse_retry_after(raw: object, expected: float | None) -> None:
    assert parse_retry_after(raw) == expected


def test_garbage_retry_after_is_ignored() -> None:
    err = error_from_response(
        http_status=429, body=_body("rate_limited"), headers={"Retry-After": "tomorrow"}
    )
    assert err.retry_after is None


@pytest.mark.parametrize(
    ("status", "family"),
    [
        (400, exc.BadRequestError),
        (401, exc.AuthenticationError),
        (403, exc.PermissionDeniedError),
        (404, exc.ResourceNotFoundError),
        (409, exc.ConflictError),
        (413, exc.PayloadTooLargeError),
        (429, exc.RateLimitError),
        (500, exc.ServerError),
        (502, exc.ServerError),
        (503, exc.ServiceUnavailableError),
    ],
)
def test_unknown_cause_keeps_the_status_family(status: int, family: type[exc.APIError]) -> None:
    err = error_from_response(
        http_status=status, body=_body("brand_new_cause", 9999, "New"), headers={}
    )
    assert isinstance(err, exc.UnknownAPIError)
    assert isinstance(err, family)
    assert err.cause == "brand_new_cause"
    assert err.anarchy_status == 9999
    assert err.http_status == status


@pytest.mark.parametrize("status", [200, 201, 302, 418, 100])
def test_unknown_status_falls_back_to_plain_unknown(status: int) -> None:
    err = error_from_response(http_status=status, body=_body("brand_new_cause"), headers={})
    assert type(err) is exc.UnknownAPIError
    assert err.http_status == status


def test_successful_http_status_with_api_level_error() -> None:
    err = error_from_response(
        http_status=200, body=_body("not_in_chat", 3210, "The bot is not in this chat"), headers={}
    )
    assert type(err) is exc.NotInChatError
    assert err.http_status == 200, "the status as received is kept"
    assert err.anarchy_status == 3210


@pytest.mark.parametrize(
    "body",
    [
        None,
        {},
        {"anarchy:error": 5},
        {"anarchy:error": ""},
        {"anarchy:error": "   "},
        {"anarchy:error": None},
    ],
)
def test_missing_or_malformed_cause(body: object) -> None:
    err = error_from_response(http_status=500, body=body, headers=None)  # type: ignore[arg-type]
    assert isinstance(err, exc.ServerError)
    assert isinstance(err, exc.UnknownAPIError)
    assert err.cause is None
    assert err.body == (dict(body) if isinstance(body, dict) else None)  # type: ignore[call-overload]


def test_cause_is_normalised_to_lower_case() -> None:
    err = error_from_response(
        http_status=401, body={"anarchy:error": "  INVALID_TOKEN "}, headers={}
    )
    assert type(err) is exc.InvalidTokenError
    assert err.cause == "invalid_token"


def test_non_string_fields_are_ignored() -> None:
    err = error_from_response(
        http_status=400,
        body={
            "anarchy:error": "invalid_request",
            "anarchy:statuscode": "400",
            "anarchy:message": 12,
            "anarchy:field": ["x"],
        },
        headers={},
    )
    assert err.safe_message is None
    assert err.field is None
    assert err.anarchy_status == 400, "falls back to the documented status for the cause"


def test_bool_statuscode_is_not_accepted() -> None:
    err = error_from_response(
        http_status=400,
        body={"anarchy:error": "invalid_request", "anarchy:statuscode": True},
        headers={},
    )
    assert err.anarchy_status == 400


def test_replayed_header_variants() -> None:
    def build(value: str) -> exc.APIError:
        return error_from_response(
            http_status=400, body=_body("invalid_request"), headers={"Idempotent-Replayed": value}
        )

    assert build("true").replayed is True
    assert build(" TRUE ").replayed is True
    assert build("false").replayed is False
    assert build("").replayed is False


def test_long_values_are_clipped() -> None:
    err = error_from_response(
        http_status=400,
        body=_body("x" * 500, 1, "m" * 5000, **{"anarchy:field": "f" * 5000}),
        headers={"X-RateLimit-Rule": "r" * 5000},
    )
    assert len(err.cause or "") <= 64
    assert len(err.safe_message or "") <= 500
    assert len(err.field or "") <= 200
    assert len(err.rule or "") <= 64


# --------------------------------------------------------------------------- redaction
def test_server_message_with_a_token_is_redacted_everywhere() -> None:
    err = error_from_response(
        http_status=401,
        body=_body(
            "invalid_token",
            401,
            f"Invalid bot token {TOKEN}",
            **{
                "anarchy:field": f"header.{TOKEN}",
                "debug": {"token": TOKEN, "note": f"see {TOKEN}"},
            },
        ),
        headers={},
    )
    blob = " ".join(
        [
            str(err),
            repr(err),
            err.safe_message or "",
            err.field or "",
            str(err.body),
            str(err.as_dict()),
            str(err.args),
        ]
    )
    assert TOKEN not in blob
    assert "anb_test" not in blob
    assert err.body is not None
    assert err.body["debug"]["token"] == "***"


def test_caller_interpolated_secrets_are_redacted_in_any_error() -> None:
    sig = "v1=" + "ab" * 32
    jwt = "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0In0.c2lnbmF0dXJl"
    for cls in (
        exc.AnarchyError,
        exc.ConfigurationError,
        exc.ValidationError,
        exc.NetworkError,
        exc.ProtocolError,
        exc.WebhookVerificationError,
        exc.APIError,
    ):
        err = cls(
            f"Authorization: Bot {TOKEN}; sig {sig}; grant {jwt}; proxy http://user:hunter2@proxy.local:8080"
        )
        text = str(err) + repr(err)
        for secret in (TOKEN, sig, jwt, "hunter2"):
            assert secret not in text, (cls, secret)


def test_protocol_error_body_preview_is_redacted_and_clipped() -> None:
    err = exc.ProtocolError(
        "bad json", http_status=200, body_preview=f'{{"token": "{TOKEN}"}} ' + "x" * 1000
    )
    assert TOKEN not in (err.body_preview or "")
    assert len(err.body_preview or "") <= 200


def test_as_dict_is_flat_and_secret_free() -> None:
    err = exc.InvalidTokenError(
        safe_message=f"bad {TOKEN}", method="GET", endpoint="GET /me", bot_id="b"
    )
    data = err.as_dict()
    assert data["error_type"] == "InvalidTokenError"
    assert data["cause"] == "invalid_token"
    assert TOKEN not in str(data)


def test_default_messages_are_helpful() -> None:
    assert "invalid_token" in str(exc.InvalidTokenError())
    assert "401" in str(exc.InvalidTokenError())
    assert str(exc.APIError()).startswith("api_error")


# --------------------------------------------------------------------------- Hypothesis
JSON_LEAVES = (
    st.none() | st.booleans() | st.integers() | st.floats(allow_nan=False) | st.text(max_size=40)
)
JSON_VALUES = st.recursive(
    JSON_LEAVES,
    lambda c: st.lists(c, max_size=3) | st.dictionaries(st.text(max_size=12), c, max_size=3),
    max_leaves=12,
)


@settings(max_examples=150, deadline=None)
@given(
    status=st.integers(min_value=100, max_value=599),
    body=st.none()
    | st.dictionaries(
        st.text(max_size=20)
        | st.sampled_from(
            ["anarchy:error", "anarchy:statuscode", "anarchy:message", "anarchy:field"]
        ),
        JSON_VALUES,
        max_size=6,
    ),
    retry=st.none() | st.text(max_size=12),
)
def test_error_from_response_never_raises_and_never_loses_the_status(
    status: int, body: dict[str, object] | None, retry: str | None
) -> None:
    headers = {} if retry is None else {"Retry-After": retry}
    err = error_from_response(http_status=status, body=body, headers=headers)
    assert isinstance(err, exc.APIError)
    assert err.http_status == status
    assert err.retry_after is None or err.retry_after >= 0
    str(err)
    repr(err)


@settings(max_examples=100, deadline=None)
@given(
    prefix=st.text(max_size=30),
    suffix=st.text(max_size=30),
    tail=st.text(alphabet="abcdefghijklmnopqrstuvwxyz0123456789_", min_size=6, max_size=40),
)
def test_tokens_never_survive_str_of_any_error(prefix: str, suffix: str, tail: str) -> None:
    token = f"anb_{tail}"
    err = exc.AnarchyError(f"{prefix} {token} {suffix}")
    assert token not in str(err)
    assert token not in repr(err)


class _ExoticHeaders:
    """A header container whose lookups misbehave; error construction must never break."""

    def __init__(
        self, *, get_raises: bool, items_raises: bool, items: list[tuple[str, str]]
    ) -> None:
        self._get_raises, self._items_raises, self._items = get_raises, items_raises, items

    def __bool__(self) -> bool:
        return True

    def get(self, name: str) -> str | None:
        if self._get_raises:
            raise RuntimeError("boom")
        return None

    def items(self) -> list[tuple[str, str]]:
        if self._items_raises:
            raise RuntimeError("boom")
        return self._items


def test_exotic_header_containers_never_break_error_construction() -> None:
    # .get() raises -> falls back to scanning .items() case-insensitively
    scanned = _ExoticHeaders(get_raises=True, items_raises=False, items=[("RETRY-after", "4")])
    err = error_from_response(http_status=429, body=_body("rate_limited"), headers=scanned)  # type: ignore[arg-type]
    assert err.retry_after == 4.0
    # both raise -> header simply absent
    broken = _ExoticHeaders(get_raises=True, items_raises=True, items=[])
    err = error_from_response(http_status=429, body=_body("rate_limited"), headers=broken)  # type: ignore[arg-type]
    assert err.retry_after is None
    assert err.rule is None
    # nothing matches
    empty = _ExoticHeaders(get_raises=False, items_raises=False, items=[("X-Other", "1")])
    assert error_from_response(http_status=400, body=None, headers=empty).retry_after is None  # type: ignore[arg-type]


def test_unknown_status_none_and_circuit_message() -> None:
    assert type(exc._unknown_class_for(None)) is type(exc.UnknownAPIError)
    assert exc._unknown_class_for(None) is exc.UnknownAPIError
    assert "circuit" in str(exc.CircuitOpenError()).lower()
    assert str(exc.CircuitOpenError("custom")) == "custom"
