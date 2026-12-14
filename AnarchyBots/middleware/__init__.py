"""Middleware: a small composable onion for requests, responses, events and commands.

* :class:`MiddlewareStack` / :class:`SyncMiddlewareStack` - the onion (registration order in, reverse out).
* :mod:`~AnarchyBots.middleware.request` - request/response middleware around a transport, with guard
  rails (no credential access, no retargeting, header allowlist).
* :mod:`~AnarchyBots.middleware.builtin` - logging, timing, metrics, fail-closed policy and error
  translation. Rate limiting, authentication and retries are engine components, not middleware.

See ``docs/middleware.md`` for the execution order and a SaaS policy-check example.
"""

from __future__ import annotations

from AnarchyBots.middleware.builtin import (
    ErrorMiddleware,
    LoggingMiddleware,
    MetricsMiddleware,
    PolicyDecision,
    PolicyMiddleware,
    SubjectInfo,
    Suppress,
    TimingMiddleware,
    describe_subject,
)
from AnarchyBots.middleware.core import (
    AsyncHandler,
    AsyncMiddleware,
    MiddlewareStack,
    SyncHandler,
    SyncMiddleware,
    SyncMiddlewareStack,
)
from AnarchyBots.middleware.errors import MiddlewareViolationError, PolicyDeniedError
from AnarchyBots.middleware.request import (
    AsyncMiddlewareTransport,
    MiddlewareTransport,
    RequestMiddleware,
    ResponseHook,
    SyncRequestMiddleware,
    is_header_allowed,
    response_middleware,
    validate_derived_response,
    validate_derived_spec,
)

__all__ = [
    "AsyncHandler",
    "AsyncMiddleware",
    "AsyncMiddlewareTransport",
    "ErrorMiddleware",
    "LoggingMiddleware",
    "MetricsMiddleware",
    "MiddlewareStack",
    "MiddlewareTransport",
    "MiddlewareViolationError",
    "PolicyDecision",
    "PolicyDeniedError",
    "PolicyMiddleware",
    "RequestMiddleware",
    "ResponseHook",
    "SubjectInfo",
    "Suppress",
    "SyncHandler",
    "SyncMiddleware",
    "SyncMiddlewareStack",
    "SyncRequestMiddleware",
    "TimingMiddleware",
    "describe_subject",
    "is_header_allowed",
    "response_middleware",
    "validate_derived_response",
    "validate_derived_spec",
]
