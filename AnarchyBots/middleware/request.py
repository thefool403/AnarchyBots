"""Request / response middleware around a transport.

The transport already exposes *observe-or-veto* hooks (``AnarchyBots.transport.hooks``: redacted, frozen
views; an exception aborts the call). Request **middleware** is the next step up: it wraps
``transport.request(spec)`` and may *derive a modified copy* of the :class:`RequestSpec`
(e.g. add an ``X-Tenant-Id`` header), short-circuit with a veto, retry, or post-process the
:class:`ApiResponse`. Because a middleware sits between application code and the network, the SDK
enforces what it may *not* do:

* It never sees credentials: a :class:`RequestSpec` carries no ``Authorization`` header (the transport
  adds it after the middleware chain) and the spec itself refuses ``Authorization``, ``Cookie``, ``Host`` ...
* It cannot **retarget** the call: ``method``, ``endpoint``, ``path``, ``query``, ``thread_id``,
  ``safety``, ``idempotency_key`` and the response-handling flags must be identical in the spec it hands
  to ``call_next``. There is no way to change the origin at all (the transport owns the base URL).
* Headers it adds must pass an allowlist (custom ``X-*`` headers by default, minus routing/forwarding
  ones such as ``X-Forwarded-*``, ``X-HTTP-Method-Override``, ``X-Original-URL``, ``X-Anarchy-*`` and
  ``X-RateLimit-*``), so a layer cannot smuggle credentials or reroute traffic through proxies.
* The body may change but not switch kind (JSON stays JSON; raw bytes stay raw bytes with the same
  ``content_type``).

Violations raise :class:`~AnarchyBots.middleware.errors.MiddlewareViolationError`; nothing is sent.
"""

from __future__ import annotations

import inspect
import re
from collections.abc import Awaitable, Callable, Iterable
from typing import TYPE_CHECKING, Any, Final, Protocol

from AnarchyBots.middleware.core import MiddlewareStack, SyncMiddlewareStack
from AnarchyBots.middleware.errors import MiddlewareViolationError
from AnarchyBots.transport.spec import ApiResponse, RequestSpec
from AnarchyBots.utils.sentinel import UNSET

if TYPE_CHECKING:
    from AnarchyBots.middleware.core import (
        AsyncHandler,
        AsyncMiddleware,
        SyncHandler,
        SyncMiddleware,
    )

__all__ = [
    "AsyncMiddlewareTransport",
    "MiddlewareTransport",
    "RequestMiddleware",
    "ResponseHook",
    "SyncRequestMiddleware",
    "is_header_allowed",
    "response_middleware",
    "validate_derived_response",
    "validate_derived_spec",
]

RequestMiddleware = Callable[
    [RequestSpec, Callable[[RequestSpec], Awaitable[ApiResponse]]], Awaitable[ApiResponse]
]
"""``async def mw(spec, call_next) -> ApiResponse``."""
SyncRequestMiddleware = Callable[[RequestSpec, Callable[[RequestSpec], ApiResponse]], ApiResponse]
ResponseHook = Callable[[RequestSpec, ApiResponse], Any]
"""``fn(spec, response) -> replacement | None`` (sync or async; ``None`` keeps the response)."""

_CUSTOM_HEADER_RE: Final = re.compile(r"^x-[a-z0-9][a-z0-9-]*$")
_DENIED_PREFIXES: Final = ("x-forwarded-", "x-anarchy-", "x-ratelimit-", "x-real-", "x-envoy-")
_DENIED_HEADERS: Final = frozenset(
    {
        "x-http-method-override",
        "x-method-override",
        "x-http-method",
        "x-original-url",
        "x-rewrite-url",
        "x-original-host",
        "x-host",
        "x-forwarded",
        "x-client-ip",
        "x-api-key",
        "x-auth-token",
        "x-access-token",
        "x-csrf-token",
    }
)
_NEVER_ALLOWED: Final = frozenset(
    {
        "authorization",
        "proxy-authorization",
        "cookie",
        "set-cookie",
        "host",
        "content-length",
        "content-type",
        "transfer-encoding",
        "connection",
        "upgrade",
        "te",
        "trailer",
        "expect",
        "keep-alive",
        "forwarded",
        "idempotency-key",
        "via",
        "origin",
        "referer",
    }
)
_FIXED_FIELDS: Final = (
    "method",
    "endpoint",
    "path",
    "query",
    "thread_id",
    "safety",
    "idempotency_key",
    "long_poll_wait",
    "expect_envelope",
    "allow_empty",
)


def is_header_allowed(name: str, *, extra_allowed: frozenset[str] = frozenset()) -> bool:
    """Whether a middleware may *add* header ``name`` (case-insensitive).

    Credential/routing headers are never allowed, not even through ``extra_allowed``.
    """
    lowered = name.lower()
    if lowered in _NEVER_ALLOWED:
        return False
    if lowered in extra_allowed:
        return True
    if lowered in _DENIED_HEADERS or lowered.startswith(_DENIED_PREFIXES):
        return False
    return _CUSTOM_HEADER_RE.fullmatch(lowered) is not None


def validate_derived_spec(
    original: RequestSpec,
    derived: object,
    *,
    extra_allowed_headers: Iterable[str] = (),
) -> RequestSpec:
    """Check that ``derived`` is an acceptable copy of ``original`` and return it.

    Raises:
        MiddlewareViolationError: it is not a spec, retargets the call, or adds a forbidden header.
    """
    if derived is original:
        return original
    if not isinstance(derived, RequestSpec):
        raise MiddlewareViolationError(
            f"request middleware must pass a RequestSpec to call_next, not {type(derived).__name__}"
        )
    for name in _FIXED_FIELDS:
        if getattr(derived, name) != getattr(original, name):
            raise MiddlewareViolationError(
                f"request middleware may not change RequestSpec.{name} (it would retarget the call)"
            )
    if (original.json is not UNSET) != (derived.json is not UNSET) or (
        (original.content is not None) != (derived.content is not None)
    ):
        raise MiddlewareViolationError("request middleware may not change the kind of body")
    if derived.content_type != original.content_type:
        raise MiddlewareViolationError("request middleware may not change the body content type")
    extra = frozenset(h.lower() for h in extra_allowed_headers)
    old = {k.lower(): v for k, v in original.headers.items()}
    for name, value in derived.headers.items():
        if old.get(name.lower()) == value:
            continue
        if not is_header_allowed(name, extra_allowed=extra):
            raise MiddlewareViolationError(
                f"request middleware may not set header {name!r} (not in the allowlist)"
            )
    return derived


def validate_derived_response(original: ApiResponse, derived: object) -> ApiResponse:
    """Check a response replacement: an :class:`ApiResponse` with the same HTTP status."""
    if derived is original:
        return original
    if not isinstance(derived, ApiResponse):
        raise MiddlewareViolationError(
            f"response middleware must return an ApiResponse, not {type(derived).__name__}"
        )
    if derived.http_status != original.http_status:
        raise MiddlewareViolationError("response middleware may not change the HTTP status")
    return derived


def response_middleware(hook: ResponseHook) -> RequestMiddleware:
    """Adapt ``hook(spec, response)`` into a request middleware that post-processes the response.

    ``hook`` may be sync or async and returns a replacement :class:`ApiResponse` (same HTTP status) or
    ``None`` to keep the original.
    """

    async def middleware(
        spec: RequestSpec, call_next: Callable[[RequestSpec], Awaitable[ApiResponse]]
    ) -> ApiResponse:
        response = await call_next(spec)
        result: Any = hook(spec, response)
        if inspect.isawaitable(result):
            result = await result
        if result is None:
            return response
        return validate_derived_response(response, result)

    return middleware


# ---------------------------------------------------------------------------------------------
# transport wrappers
class _AsyncInner(Protocol):
    async def request(self, spec: RequestSpec) -> ApiResponse: ...


class _SyncInner(Protocol):
    def request(self, spec: RequestSpec) -> ApiResponse: ...


def _guard_async(middleware: RequestMiddleware, extra: tuple[str, ...]) -> RequestMiddleware:
    """Validate the spec each layer hands to ``call_next`` against the spec it received."""

    async def guarded(
        spec: RequestSpec, call_next: Callable[[RequestSpec], Awaitable[ApiResponse]]
    ) -> ApiResponse:
        async def checked_next(derived: RequestSpec) -> ApiResponse:
            return await call_next(
                validate_derived_spec(spec, derived, extra_allowed_headers=extra)
            )

        return await middleware(spec, checked_next)

    return guarded


def _guard_sync(middleware: SyncRequestMiddleware, extra: tuple[str, ...]) -> SyncRequestMiddleware:
    def guarded(spec: RequestSpec, call_next: Callable[[RequestSpec], ApiResponse]) -> ApiResponse:
        def checked_next(derived: RequestSpec) -> ApiResponse:
            return call_next(validate_derived_spec(spec, derived, extra_allowed_headers=extra))

        return middleware(spec, checked_next)

    return guarded


class AsyncMiddlewareTransport:
    """Wrap an async transport so ``request`` runs through a request-middleware stack.

    Everything else (``aclose``, ``pool_stats``, ``replace_credentials`` ...) is delegated to the wrapped
    transport, so it can be used wherever the transport is. Every layer's ``call_next`` is guarded (see
    the module docstring), including layers added later with :meth:`use`.

    Args:
        inner: The real transport (``AsyncTransport`` or anything with ``async request(spec)``).
        middleware: A :class:`MiddlewareStack` (shared, mutable) or an iterable of middleware.
        extra_allowed_headers: Additional header names the middleware may add (never credential or
            routing headers such as ``Authorization`` / ``Host`` / ``X-Forwarded-*``).
    """

    def __init__(
        self,
        inner: _AsyncInner,
        middleware: MiddlewareStack[RequestSpec, ApiResponse] | Iterable[RequestMiddleware] = (),
        *,
        extra_allowed_headers: Iterable[str] = (),
    ) -> None:
        self._inner = inner
        self.stack: MiddlewareStack[RequestSpec, ApiResponse] = (
            middleware if isinstance(middleware, MiddlewareStack) else MiddlewareStack(middleware)
        )
        extra = tuple(extra_allowed_headers)
        self._run: AsyncHandler[RequestSpec, ApiResponse] = self.stack.bind(
            self._terminal, wrap=lambda mw: _guard_async(mw, extra)
        )

    def use(self, middleware: AsyncMiddleware[RequestSpec, ApiResponse]) -> None:
        """Append a request middleware (innermost so far)."""
        self.stack.add(middleware)

    async def _terminal(self, spec: RequestSpec) -> ApiResponse:
        return await self._inner.request(spec)

    async def request(self, spec: RequestSpec) -> ApiResponse:
        """Send ``spec`` through the middleware stack and the wrapped transport."""
        if not self.stack:
            return await self._inner.request(spec)
        return await self._run(spec)

    def __getattr__(self, name: str) -> Any:
        return getattr(self._inner, name)


class MiddlewareTransport:
    """Synchronous twin of :class:`AsyncMiddlewareTransport` (middleware are plain functions)."""

    def __init__(
        self,
        inner: _SyncInner,
        middleware: SyncMiddlewareStack[RequestSpec, ApiResponse]
        | Iterable[SyncRequestMiddleware] = (),
        *,
        extra_allowed_headers: Iterable[str] = (),
    ) -> None:
        self._inner = inner
        self.stack: SyncMiddlewareStack[RequestSpec, ApiResponse] = (
            middleware
            if isinstance(middleware, SyncMiddlewareStack)
            else SyncMiddlewareStack(middleware)
        )
        extra = tuple(extra_allowed_headers)
        self._run: SyncHandler[RequestSpec, ApiResponse] = self.stack.bind(
            self._terminal, wrap=lambda mw: _guard_sync(mw, extra)
        )

    def use(self, middleware: SyncMiddleware[RequestSpec, ApiResponse]) -> None:
        """Append a synchronous request middleware."""
        self.stack.add(middleware)

    def _terminal(self, spec: RequestSpec) -> ApiResponse:
        return self._inner.request(spec)

    def request(self, spec: RequestSpec) -> ApiResponse:
        """Send ``spec`` through the middleware stack and the wrapped transport."""
        if not self.stack:
            return self._inner.request(spec)
        return self._run(spec)

    def __getattr__(self, name: str) -> Any:
        return getattr(self._inner, name)
