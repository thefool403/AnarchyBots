"""HTTPConfig: defaults, origin normalization, ranges, header policy."""

from __future__ import annotations

import pytest
from hypothesis import given
from hypothesis import strategies as st

from AnarchyBots.config import ClientConfig, HTTPConfig
from AnarchyBots.exceptions import ConfigurationError


def test_defaults_match_the_architecture_contract() -> None:
    http = HTTPConfig()
    assert http.base_url == "https://api.anarchyapps.org"
    assert http.api_base_url == "https://api.anarchyapps.org/bot-api/v1"
    assert (http.connect_timeout, http.read_timeout, http.write_timeout, http.pool_timeout) == (
        5.0,
        30.0,
        30.0,
        5.0,
    )
    assert http.long_poll_margin == 10.0
    assert http.total_timeout == 120.0
    assert (http.max_connections, http.max_keepalive_connections) == (100, 20)
    assert http.keepalive_expiry == 30.0
    assert http.http2 is False
    assert http.verify_tls is True
    assert http.max_response_bytes == 4 * 1024 * 1024
    assert http.max_concurrency == 64
    assert http.user_agent is None
    assert dict(http.extra_headers) == {}


def test_long_poll_read_timeout_adds_margin() -> None:
    assert HTTPConfig().long_poll_read_timeout(25) == 35.0
    assert HTTPConfig(long_poll_margin=2.5).long_poll_read_timeout(0) == 2.5


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("https://api.anarchyapps.org", "https://api.anarchyapps.org"),
        ("https://API.AnarchyApps.org/", "https://api.anarchyapps.org"),
        ("https://api.anarchyapps.org:443", "https://api.anarchyapps.org"),
        ("HTTP://Localhost:80", "http://localhost"),
        ("http://127.0.0.1:8080", "http://127.0.0.1:8080"),
        ("https://example.test:8443/", "https://example.test:8443"),
        ("http://[::1]:9000", "http://[::1]:9000"),
    ],
)
def test_base_url_is_normalized_to_an_origin(raw: str, expected: str) -> None:
    assert HTTPConfig(base_url=raw).base_url == expected


@pytest.mark.parametrize(
    "raw",
    [
        "",
        "api.anarchyapps.org",
        "ftp://api.anarchyapps.org",
        "https://",
        "https://user:pw@api.anarchyapps.org",
        "https://user@api.anarchyapps.org",
        "https://api.anarchyapps.org/bot-api/v1",
        "https://api.anarchyapps.org/x",
        "https://api.anarchyapps.org?x=1",
        "https://api.anarchyapps.org#frag",
        "https://api.anarchyapps.org:notaport",
        " https://api.anarchyapps.org",
        "https://api.anarchy apps.org",
        "https://api.anarchyapps.org\r\nHost: evil",
    ],
)
def test_bad_base_urls_are_rejected(raw: str) -> None:
    with pytest.raises(ConfigurationError, match="base_url"):
        HTTPConfig(base_url=raw)


@pytest.mark.parametrize(
    "field",
    [
        "connect_timeout",
        "read_timeout",
        "write_timeout",
        "pool_timeout",
        "long_poll_margin",
        "keepalive_expiry",
    ],
)
@pytest.mark.parametrize("bad", [0, -1.0, float("nan"), float("inf"), 3601])
def test_timeouts_must_be_finite_and_positive(field: str, bad: float) -> None:
    with pytest.raises(ConfigurationError, match=field):
        HTTPConfig(**{field: bad})


@pytest.mark.parametrize("value", [0, -5, float("nan"), 86_401])
def test_total_timeout_range(value: float) -> None:
    with pytest.raises(ConfigurationError, match="total_timeout"):
        HTTPConfig(total_timeout=value)


def test_total_timeout_none_means_unlimited() -> None:
    assert HTTPConfig(total_timeout=None).total_timeout is None


@pytest.mark.parametrize(
    "kwargs",
    [
        {"max_connections": 0},
        {"max_connections": 10_001},
        {"max_keepalive_connections": -1},
        {"max_concurrency": 0},
        {"max_response_bytes": 10},
        {"max_response_bytes": 65 * 1024 * 1024},
    ],
)
def test_pool_and_size_ranges(kwargs: dict[str, int]) -> None:
    with pytest.raises(ConfigurationError):
        HTTPConfig(**kwargs)


def test_keepalive_cannot_exceed_max_connections() -> None:
    with pytest.raises(
        ConfigurationError, match="max_keepalive_connections must be <= max_connections"
    ):
        HTTPConfig(max_connections=10, max_keepalive_connections=11)
    assert HTTPConfig(max_connections=10, max_keepalive_connections=10).max_connections == 10


def test_unknown_fields_are_rejected() -> None:
    with pytest.raises(ConfigurationError, match="Extra inputs are not permitted"):
        HTTPConfig(retries=3)  # type: ignore[call-arg]


@pytest.mark.parametrize("agent", ["", "x" * 257, "bad\r\nagent", "naïve", "tab\tinside"])
def test_user_agent_must_be_printable_ascii(agent: str) -> None:
    with pytest.raises(ConfigurationError, match="user_agent"):
        HTTPConfig(user_agent=agent)


def test_user_agent_accepts_a_normal_value() -> None:
    agent = "my-app/1.0 (+https://example.test)"
    assert HTTPConfig(user_agent=agent).user_agent == agent


@pytest.mark.parametrize(
    "name",
    [
        "Authorization",
        "AUTHORIZATION",
        "authorization",
        "Content-Type",
        "content-length",
        "Idempotency-Key",
        "idempotency-key",
        "Host",
        "Proxy-Authorization",
        "Cookie",
        "Transfer-Encoding",
        "Connection",
    ],
)
def test_extra_headers_cannot_override_reserved_headers(name: str) -> None:
    with pytest.raises(ConfigurationError, match="reserved header"):
        HTTPConfig(extra_headers={name: "x"})


def test_extra_headers_reject_case_insensitive_duplicates() -> None:
    with pytest.raises(ConfigurationError, match="more than once"):
        HTTPConfig(extra_headers={"X-Trace": "a", "x-trace": "b"})


@pytest.mark.parametrize("name", ["", "bad name", "bad:name", "x\r\ny", "naïve", "a" * 129])
def test_extra_headers_reject_invalid_names(name: str) -> None:
    with pytest.raises(ConfigurationError, match="invalid header name"):
        HTTPConfig(extra_headers={name: "x"})


@pytest.mark.parametrize(
    "value", ["a\r\nInjected: 1", "a\nb", "a\rb", "nul\x00", "naïve", "del\x7f"]
)
def test_extra_headers_reject_injection_in_values(value: str) -> None:
    with pytest.raises(ConfigurationError, match="invalid value"):
        HTTPConfig(extra_headers={"X-Trace": value})


def test_extra_headers_are_stored_immutably() -> None:
    http = HTTPConfig(extra_headers={"X-Trace": "1"})
    headers = http.extra_headers
    assert dict(headers) == {"X-Trace": "1"}
    with pytest.raises(TypeError, match="immutable"):
        headers["X-Other"] = "2"  # type: ignore[index]
    with pytest.raises(TypeError, match="immutable"):
        headers.update({"a": "b"})  # type: ignore[attr-defined]
    with pytest.raises(TypeError, match="immutable"):
        del headers["X-Trace"]  # type: ignore[attr-defined]
    with pytest.raises(TypeError, match="immutable"):
        headers.clear()  # type: ignore[attr-defined]
    with pytest.raises(TypeError, match="immutable"):
        headers.pop("X-Trace")  # type: ignore[attr-defined]
    with pytest.raises(TypeError, match="immutable"):
        headers.popitem()  # type: ignore[attr-defined]
    with pytest.raises(TypeError, match="immutable"):
        headers.setdefault("a", "b")  # type: ignore[attr-defined]
    with pytest.raises(TypeError, match="immutable"):
        headers |= {"a": "b"}  # type: ignore[assignment,operator]
    assert dict(http.extra_headers) == {"X-Trace": "1"}


def test_frozen_mapping_survives_copy_and_pickle() -> None:
    import copy
    import pickle

    http = HTTPConfig(extra_headers={"X-Trace": "1"})
    assert copy.copy(http.extra_headers) is http.extra_headers
    assert copy.deepcopy(http.extra_headers) is http.extra_headers
    restored = pickle.loads(pickle.dumps(http))  # noqa: S301 - our own object in a test
    assert restored == http
    with pytest.raises(TypeError, match="immutable"):
        restored.extra_headers["x"] = "y"


def test_verify_tls_syntax() -> None:
    with pytest.raises(ConfigurationError, match="verify_tls"):
        HTTPConfig(verify_tls="   ")
    with pytest.raises(ConfigurationError, match="verify_tls"):
        HTTPConfig(verify_tls="a\x00b")
    # the admin-approval policy is enforced by ClientConfig (see test_config_network_policy.py)
    assert HTTPConfig(verify_tls="/etc/ssl/ca.pem").verify_tls == "/etc/ssl/ca.pem"


def test_http_config_is_hashable_and_equal_by_value() -> None:
    a = HTTPConfig(extra_headers={"X-A": "1"})
    b = HTTPConfig(extra_headers={"X-A": "1"})
    assert a == b
    assert hash(a) == hash(b)
    assert len({a, b}) == 1


def test_default_client_config_is_valid() -> None:
    assert ClientConfig() == ClientConfig()


@given(
    host=st.from_regex(r"[a-z][a-z0-9\-]{0,20}(\.[a-z]{2,6}){1,2}", fullmatch=True),
    port=st.one_of(st.none(), st.integers(min_value=1, max_value=65535)),
    trailing_slash=st.booleans(),
)
def test_property_valid_origins_normalize_idempotently(
    host: str, port: int | None, trailing_slash: bool
) -> None:
    raw = f"https://{host}" + (f":{port}" if port else "") + ("/" if trailing_slash else "")
    normalized = HTTPConfig(base_url=raw).base_url
    assert normalized.startswith("https://")
    assert not normalized.endswith("/")
    assert HTTPConfig(base_url=normalized).base_url == normalized


@given(st.text(max_size=40))
def test_property_header_values_accept_only_printable_ascii_and_tab(value: str) -> None:
    printable = all(0x20 <= ord(c) < 0x7F or c == "\t" for c in value)
    try:
        HTTPConfig(extra_headers={"X-Test": value})
    except ConfigurationError:
        assert not printable
    else:
        assert printable
