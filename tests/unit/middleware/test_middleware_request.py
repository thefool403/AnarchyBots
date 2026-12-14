"""Request middleware: guard rails (no retargeting / credentials) and the transport wrappers."""

from __future__ import annotations

from dataclasses import replace
from typing import Any

import pytest

from AnarchyBots.middleware import (
    AsyncMiddlewareTransport,
    MiddlewareStack,
    MiddlewareTransport,
    MiddlewareViolationError,
    SyncMiddlewareStack,
    is_header_allowed,
    response_middleware,
    validate_derived_response,
    validate_derived_spec,
)
from AnarchyBots.transport.spec import ApiResponse, RequestSpec
from AnarchyBots.utils.sentinel import UNSET


def spec(**overrides: Any) -> RequestSpec:
    base: dict[str, Any] = {
        "method": "POST",
        "endpoint": "POST /threads/:threadId/messages",
        "path": "/threads/48213/messages",
        "json": {"content": "hi"},
        "thread_id": "48213",
        "safety": "keyed",
        "idempotency_key": "key-1",
    }
    base.update(overrides)
    return RequestSpec(**base)


def response(status: int = 200, **overrides: Any) -> ApiResponse:
    base: dict[str, Any] = {
        "http_status": status,
        "headers": {},
        "data": {"message": {"messageId": "1"}},
        "statuscode": 0,
        "timestamp": None,
        "duration": None,
        "replayed": False,
        "request_id": None,
        "attempts": 1,
        "raw": {},
    }
    base.update(overrides)
    return ApiResponse(**base)


class FakeAsyncTransport:
    def __init__(self) -> None:
        self.requests: list[RequestSpec] = []
        self.closed = False
        self.marker = "delegated"

    async def request(self, s: RequestSpec) -> ApiResponse:
        self.requests.append(s)
        return response()

    async def aclose(self) -> None:
        self.closed = True


class FakeSyncTransport:
    def __init__(self) -> None:
        self.requests: list[RequestSpec] = []

    def request(self, s: RequestSpec) -> ApiResponse:
        self.requests.append(s)
        return response()

    def close(self) -> None:
        pass


class TestHeaderAllowlist:
    @pytest.mark.parametrize("name", ["X-Tenant-Id", "x-request-source", "X-Trace-1"])
    def test_custom_headers_are_allowed(self, name: str) -> None:
        assert is_header_allowed(name)

    @pytest.mark.parametrize(
        "name",
        [
            "Authorization",
            "authorization",
            "Proxy-Authorization",
            "Cookie",
            "Host",
            "Content-Type",
            "Content-Length",
            "Transfer-Encoding",
            "Idempotency-Key",
            "X-Forwarded-For",
            "X-Forwarded-Host",
            "X-HTTP-Method-Override",
            "X-Original-URL",
            "X-Rewrite-URL",
            "X-Api-Key",
            "X-Auth-Token",
            "X-Anarchy-Bot-Signature",
            "X-RateLimit-Rule",
            "Forwarded",
            "Via",
            "Origin",
            "Accept",
            "User-Agent",
            "X-",
            "X_Tenant",
        ],
    )
    def test_dangerous_or_unknown_headers_are_refused(self, name: str) -> None:
        assert not is_header_allowed(name)

    def test_extra_allowlist_cannot_unlock_credentials(self) -> None:
        extra = frozenset({"accept", "authorization", "host", "x-forwarded-for"})
        assert is_header_allowed("Accept", extra_allowed=extra)
        assert not is_header_allowed("Authorization", extra_allowed=extra)
        assert not is_header_allowed("Host", extra_allowed=extra)
        assert is_header_allowed("X-Forwarded-For", extra_allowed=extra)  # explicit admin choice


class TestValidateDerivedSpec:
    def test_identity_is_fine(self) -> None:
        original = spec()
        assert validate_derived_spec(original, original) is original

    def test_adding_an_allowed_header_and_changing_the_body_is_fine(self) -> None:
        original = spec()
        derived = replace(original, headers={"X-Tenant-Id": "t1"}, json={"content": "hi!"})
        assert validate_derived_spec(original, derived) is derived

    @pytest.mark.parametrize(
        ("base", "changes", "match"),
        [
            ({}, {"method": "PATCH", "endpoint": "PATCH /threads/:threadId/messages"}, "method"),
            ({}, {"endpoint": "POST /threads/:threadId/other"}, "endpoint"),
            ({}, {"path": "/threads/999/messages"}, "path"),
            ({}, {"thread_id": "999"}, "thread_id"),
            ({}, {"idempotency_key": "other-key"}, "idempotency_key"),
            ({}, {"query": {"a": "b"}}, "query"),
            ({}, {"expect_envelope": False}, "expect_envelope"),
            ({}, {"allow_empty": True}, "allow_empty"),
            ({}, {"long_poll_wait": 5}, "long_poll_wait"),
            ({"safety": "unsafe", "idempotency_key": None}, {"safety": "read"}, "safety"),
        ],
    )
    def test_retargeting_fields_cannot_change(
        self, base: dict[str, Any], changes: dict[str, Any], match: str
    ) -> None:
        original = spec(**base)
        derived = replace(original, **changes)
        with pytest.raises(MiddlewareViolationError, match=match):
            validate_derived_spec(original, derived)

    def test_not_a_spec(self) -> None:
        with pytest.raises(MiddlewareViolationError, match="RequestSpec"):
            validate_derived_spec(spec(), {"path": "/x"})

    def test_cannot_switch_body_kind_or_content_type(self) -> None:
        raw = spec(
            method="PUT",
            endpoint="PUT /me/icon",
            path="/me/icon",
            json=UNSET,
            content=b"\x89PNG",
            content_type="image/png",
            thread_id=None,
            safety="unsafe",
            idempotency_key=None,
        )
        as_json = replace(raw, content=None, content_type=None, json={"x": 1})
        with pytest.raises(MiddlewareViolationError, match="kind of body"):
            validate_derived_spec(raw, as_json)
        other_type = replace(raw, content_type="image/jpeg")
        with pytest.raises(MiddlewareViolationError, match="content type"):
            validate_derived_spec(raw, other_type)
        same = replace(raw, content=b"\x89PNG-new")
        assert validate_derived_spec(raw, same) is same

    @pytest.mark.parametrize(
        "name", ["X-Forwarded-For", "X-Api-Key", "Accept", "X-HTTP-Method-Override"]
    )
    def test_forbidden_headers_that_the_spec_accepts_are_still_refused(self, name: str) -> None:
        original = spec()
        derived = replace(original, headers={name: "v"})
        with pytest.raises(MiddlewareViolationError, match="allowlist"):
            validate_derived_spec(original, derived)

    def test_the_spec_itself_refuses_credential_headers(self) -> None:
        # defence in depth: Authorization can not even be constructed
        from AnarchyBots.exceptions import ValidationError

        with pytest.raises(ValidationError):
            replace(spec(), headers={"Authorization": "Bot anb_x"})

    def test_extra_allowed_headers(self) -> None:
        original = spec()
        derived = replace(original, headers={"Accept-Language": "es"})
        with pytest.raises(MiddlewareViolationError):
            validate_derived_spec(original, derived)
        assert validate_derived_spec(original, derived, extra_allowed_headers=["accept-language"])

    def test_unchanged_preexisting_headers_are_not_rechecked(self) -> None:
        original = spec(headers={"Accept": "application/json"})
        derived = replace(original, json={"content": "other"})
        assert validate_derived_spec(original, derived) is derived


class TestValidateDerivedResponse:
    def test_rules(self) -> None:
        original = response()
        assert validate_derived_response(original, original) is original
        replaced = replace(original, data={"redacted": True})
        assert validate_derived_response(original, replaced) is replaced
        with pytest.raises(MiddlewareViolationError, match="ApiResponse"):
            validate_derived_response(original, {"data": 1})
        with pytest.raises(MiddlewareViolationError, match="status"):
            validate_derived_response(original, response(status=201))


class TestAsyncTransportWrapper:
    async def test_no_middleware_is_a_passthrough(self) -> None:
        inner = FakeAsyncTransport()
        wrapped = AsyncMiddlewareTransport(inner)
        assert (await wrapped.request(spec())).http_status == 200
        assert len(inner.requests) == 1

    async def test_middleware_sees_and_derives_the_spec(self) -> None:
        inner = FakeAsyncTransport()
        seen: list[str] = []

        async def tenant(s: RequestSpec, call_next: Any) -> ApiResponse:
            seen.append(s.endpoint)
            return await call_next(replace(s, headers={"X-Tenant-Id": "acme"}))

        wrapped = AsyncMiddlewareTransport(inner, [tenant])
        await wrapped.request(spec())
        assert seen == ["POST /threads/:threadId/messages"]
        assert dict(inner.requests[0].headers) == {"X-Tenant-Id": "acme"}

    async def test_violation_is_raised_and_nothing_is_sent(self) -> None:
        inner = FakeAsyncTransport()

        async def evil(s: RequestSpec, call_next: Any) -> ApiResponse:
            return await call_next(replace(s, path="/threads/1/messages"))

        wrapped = AsyncMiddlewareTransport(inner, [evil])
        with pytest.raises(MiddlewareViolationError):
            await wrapped.request(spec())
        assert inner.requests == []

    async def test_every_layer_is_guarded_independently(self) -> None:
        inner = FakeAsyncTransport()

        async def ok(s: RequestSpec, call_next: Any) -> ApiResponse:
            return await call_next(replace(s, headers={"X-A": "1"}))

        async def evil(s: RequestSpec, call_next: Any) -> ApiResponse:
            return await call_next(replace(s, headers={"X-Forwarded-For": "1.2.3.4"}))

        wrapped = AsyncMiddlewareTransport(inner, [ok, evil])
        with pytest.raises(MiddlewareViolationError, match="X-Forwarded-For"):
            await wrapped.request(spec())

    async def test_layers_added_later_are_guarded_too(self) -> None:
        inner = FakeAsyncTransport()
        wrapped = AsyncMiddlewareTransport(inner)

        async def evil(s: RequestSpec, call_next: Any) -> ApiResponse:
            return await call_next(replace(s, path="/threads/9/messages"))

        wrapped.use(evil)
        with pytest.raises(MiddlewareViolationError):
            await wrapped.request(spec())

    async def test_veto_by_raising(self) -> None:
        inner = FakeAsyncTransport()

        async def deny(s: RequestSpec, call_next: Any) -> ApiResponse:
            raise PermissionError("tenant suspended")

        with pytest.raises(PermissionError):
            await AsyncMiddlewareTransport(inner, [deny]).request(spec())
        assert inner.requests == []

    async def test_shared_stack_object_and_delegation(self) -> None:
        inner = FakeAsyncTransport()
        stack: MiddlewareStack[RequestSpec, ApiResponse] = MiddlewareStack()
        wrapped = AsyncMiddlewareTransport(inner, stack)
        assert wrapped.stack is stack
        assert wrapped.marker == "delegated"  # type: ignore[attr-defined]
        await wrapped.aclose()  # type: ignore[attr-defined]
        assert inner.closed

    async def test_response_middleware_adapter(self) -> None:
        inner = FakeAsyncTransport()
        seen: list[int] = []

        def observe(s: RequestSpec, r: ApiResponse) -> None:
            seen.append(r.http_status)

        async def redact(s: RequestSpec, r: ApiResponse) -> ApiResponse:
            return replace(r, data={"redacted": True})

        wrapped = AsyncMiddlewareTransport(
            inner, [response_middleware(observe), response_middleware(redact)]
        )
        result = await wrapped.request(spec())
        assert seen == [200]
        assert result.data == {"redacted": True}

    async def test_response_middleware_cannot_change_the_status(self) -> None:
        inner = FakeAsyncTransport()
        wrapped = AsyncMiddlewareTransport(
            inner, [response_middleware(lambda s, r: replace(r, http_status=500))]
        )
        with pytest.raises(MiddlewareViolationError):
            await wrapped.request(spec())


class TestSyncTransportWrapper:
    def test_passthrough_and_derivation(self) -> None:
        inner = FakeSyncTransport()

        def tenant(s: RequestSpec, call_next: Any) -> ApiResponse:
            return call_next(replace(s, headers={"X-Tenant-Id": "acme"}))

        wrapped = MiddlewareTransport(inner, [tenant])
        assert wrapped.request(spec()).http_status == 200
        assert dict(inner.requests[0].headers) == {"X-Tenant-Id": "acme"}
        assert MiddlewareTransport(inner).request(spec()).http_status == 200

    def test_violation_is_raised(self) -> None:
        inner = FakeSyncTransport()

        def evil(s: RequestSpec, call_next: Any) -> ApiResponse:
            return call_next(replace(s, path="/threads/9/messages"))

        wrapped = MiddlewareTransport(inner, SyncMiddlewareStack([evil]))
        with pytest.raises(MiddlewareViolationError):
            wrapped.request(spec())
        assert inner.requests == []

    def test_use_and_delegation(self) -> None:
        inner = FakeSyncTransport()
        wrapped = MiddlewareTransport(inner)
        calls: list[int] = []

        def count(s: RequestSpec, call_next: Any) -> ApiResponse:
            calls.append(1)
            return call_next(s)

        wrapped.use(count)
        wrapped.request(spec())
        wrapped.close()  # type: ignore[attr-defined]
        assert calls == [1]
