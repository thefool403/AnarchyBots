"""RequestSpec validation (nothing invalid may ever reach the network)."""

from __future__ import annotations

import dataclasses

import pytest
from hypothesis import given
from hypothesis import strategies as st

from AnarchyBots.exceptions import ValidationError
from AnarchyBots.transport import RequestSpec


def spec(**overrides):
    base = {"method": "GET", "endpoint": "GET /me", "path": "/me", "safety": "read"}
    base.update(overrides)
    return RequestSpec(**base)


def test_minimal_spec_defaults():
    s = spec()
    assert s.query == {}
    assert s.headers == {}
    assert s.has_body is False
    assert s.expect_envelope is True
    assert s.allow_empty is False
    assert s.idempotency_key is None


def test_spec_is_frozen_and_mappings_are_read_only():
    q = {"after": "1"}
    s = spec(query=q)
    q["after"] = "2"  # mutating the caller's dict later must not change the spec
    assert s.query["after"] == "1"
    with pytest.raises(dataclasses.FrozenInstanceError):
        s.path = "/other"  # type: ignore[misc]
    with pytest.raises(TypeError):
        s.query["x"] = "y"  # type: ignore[index]


@pytest.mark.parametrize("method", ["get", "TRACE", "CONNECT", "", "GET "])
def test_unsupported_methods_rejected(method):
    with pytest.raises(ValidationError):
        spec(method=method, endpoint=f"{method} /me")


@pytest.mark.parametrize(
    "endpoint",
    ["GET me", "GET /me with spaces", "POST /me", "/me", "GET", "GET /me\r\nX: y"],
)
def test_bad_endpoint_templates_rejected(endpoint):
    with pytest.raises(ValidationError, match="endpoint"):
        spec(endpoint=endpoint)


@pytest.mark.parametrize(
    "path",
    [
        "me",
        "//evil.example/x",
        "/a/../b",
        "/a/./b",
        "/a/%2e%2e/b",
        "/a/%2E%2E/b",
        "/a%2Fb/../c",
        "/a/b?x=1",
        "/a/b#frag",
        "/a b",
        "/a\r\nHost: evil",
        "/a\\b",
        "/a/%2fb",
        "/a/%5cb",
        "",
    ],
)
def test_dangerous_paths_rejected(path):
    with pytest.raises(ValidationError):
        spec(path=path)


@pytest.mark.parametrize(
    "path", ["/me", "/threads/48213/messages", "/threads/48213/messages/90211", "/a%20b"]
)
def test_normal_paths_accepted(path):
    assert spec(path=path).path == path


@given(st.text(max_size=40))
def test_path_never_accepts_traversal_or_query_chars(text):
    candidate = "/" + text
    try:
        s = spec(path=candidate)
    except ValidationError:
        return
    assert "?" not in s.path
    assert "#" not in s.path
    assert "\\" not in s.path
    assert not any(seg in {".", ".."} for seg in s.path.split("/"))
    assert not any(ord(c) < 0x21 or ord(c) == 0x7F for c in s.path)


def test_json_and_content_are_mutually_exclusive():
    with pytest.raises(ValidationError, match="mutually exclusive"):
        spec(
            method="POST",
            endpoint="POST /me",
            json={},
            content=b"x",
            content_type="image/png",
            safety="unsafe",
        )


def test_content_requires_valid_content_type_and_vice_versa():
    with pytest.raises(ValidationError, match="content_type"):
        spec(method="POST", endpoint="POST /me", content=b"x", safety="unsafe")
    with pytest.raises(ValidationError, match="content_type"):
        spec(
            method="POST",
            endpoint="POST /me",
            content=b"x",
            content_type="not a type",
            safety="unsafe",
        )
    with pytest.raises(ValidationError, match="content_type"):
        spec(method="POST", endpoint="POST /me", content_type="image/png", safety="unsafe")
    s = spec(
        method="POST",
        endpoint="POST /media",
        path="/media",
        content=bytearray(b"abc"),
        content_type="image/png",
        safety="unsafe",
    )
    assert s.content == b"abc"
    assert isinstance(s.content, bytes)


@pytest.mark.parametrize("method", ["GET", "DELETE"])
def test_get_and_delete_cannot_carry_bodies(method):
    with pytest.raises(ValidationError, match="cannot carry a body"):
        spec(method=method, endpoint=f"{method} /me", json={"a": 1})


def test_json_null_body_is_a_body():
    s = spec(method="PATCH", endpoint="PATCH /me", json=None, safety="unsafe")
    assert s.has_body is True


@pytest.mark.parametrize(
    "name",
    [
        "Authorization",
        "authorization",
        "Content-Type",
        "Host",
        "Content-Length",
        "Cookie",
        "Transfer-Encoding",
        "Connection",
    ],
)
def test_forbidden_headers_rejected(name):
    with pytest.raises(ValidationError, match="headers"):
        spec(headers={name: "x"})


@pytest.mark.parametrize("value", ["a\r\nX: y", "a\nb", "é", "\x00"])
def test_header_values_are_checked_for_injection(value):
    with pytest.raises(ValidationError, match="headers"):
        spec(headers={"X-Test": value})


def test_header_names_are_checked():
    with pytest.raises(ValidationError, match="headers"):
        spec(headers={"bad name": "x"})
    with pytest.raises(ValidationError, match="duplicate"):
        spec(headers={"X-A": "1", "x-a": "2"})
    assert spec(headers={"X-Trace": "abc"}).headers["X-Trace"] == "abc"


def test_idempotency_key_rules():
    keyed = {
        "method": "POST",
        "endpoint": "POST /threads/:threadId/messages",
        "path": "/threads/1/messages",
        "json": {},
        "safety": "keyed",
    }
    assert RequestSpec(**keyed, idempotency_key="pedido-42").idempotency_key == "pedido-42"
    with pytest.raises(ValidationError, match="idempotency"):
        RequestSpec(**keyed, idempotency_key="has space")
    with pytest.raises(ValidationError, match="idempotency"):
        RequestSpec(**keyed, idempotency_key="x" * 65)
    with pytest.raises(ValidationError, match="safety"):
        spec(idempotency_key="abc")  # read request cannot be keyed


def test_idempotency_key_header_is_normalised_into_the_field():
    keyed = {
        "method": "POST",
        "endpoint": "POST /threads/:threadId/messages",
        "path": "/threads/1/messages",
        "json": {},
        "safety": "keyed",
    }
    s = RequestSpec(**keyed, headers={"Idempotency-Key": "abc-1"})
    assert s.idempotency_key == "abc-1"
    assert "Idempotency-Key" not in s.headers  # the transport re-adds it from the canonical field
    with pytest.raises(ValidationError, match="conflicts"):
        RequestSpec(**keyed, idempotency_key="abc", headers={"idempotency-key": "other"})
    with pytest.raises(ValidationError, match="safety"):
        spec(headers={"Idempotency-Key": "abc"})


@pytest.mark.parametrize("wait", [-1, 26, True, 1.5, "5"])
def test_long_poll_wait_bounds(wait):
    with pytest.raises(ValidationError, match="long_poll_wait"):
        spec(long_poll_wait=wait)


@pytest.mark.parametrize("wait", [0, 1, 25])
def test_long_poll_wait_valid(wait):
    assert spec(long_poll_wait=wait).long_poll_wait == wait


def test_query_and_thread_id_types():
    with pytest.raises(ValidationError, match="query"):
        spec(query={"a": 1})
    with pytest.raises(ValidationError, match="query"):
        spec(query={"": "x"})
    with pytest.raises(ValidationError, match="thread_id"):
        spec(thread_id=48213)
    with pytest.raises(ValidationError, match="safety"):
        spec(safety="whatever")
