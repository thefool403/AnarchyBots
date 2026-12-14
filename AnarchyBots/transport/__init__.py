"""HTTP transport: persistent httpx clients, bounded concurrency, retries, rate-limit integration, hooks.

Public surface (``docs/architecture.md`` §4.6):

* :class:`RequestSpec` / :class:`ApiResponse` - the sans-IO value objects.
* :class:`AsyncTransport` / :class:`Transport` - the async and sync drivers of the shared
  :class:`RequestExecutor`.
* :class:`TransportHooks` and the redacted hook views.
* :class:`RateLimitGate` - what the transport needs from a rate limiter
  (:class:`AsyncRateLimitGate` adds the awaitable ``anote_response`` for async-only shared backends).
"""

from __future__ import annotations

from AnarchyBots.transport.async_ import AsyncTransport
from AnarchyBots.transport.executor import Action, AttemptPlan, RequestExecutor, RequestState
from AnarchyBots.transport.hooks import (
    ErrorHook,
    ErrorInfo,
    RequestHook,
    RequestInfo,
    ResponseHook,
    ResponseInfo,
    RetryHook,
    RetryInfo,
    TransportHooks,
)
from AnarchyBots.transport.protocols import AsyncRateLimitGate, RateLimitGate
from AnarchyBots.transport.spec import ApiResponse, RawResponse, RequestSpec, SafetyClass
from AnarchyBots.transport.stats import PoolStats
from AnarchyBots.transport.sync import Transport

__all__ = [
    "Action",
    "ApiResponse",
    "AsyncRateLimitGate",
    "AsyncTransport",
    "AttemptPlan",
    "ErrorHook",
    "ErrorInfo",
    "PoolStats",
    "RateLimitGate",
    "RawResponse",
    "RequestExecutor",
    "RequestHook",
    "RequestInfo",
    "RequestSpec",
    "RequestState",
    "ResponseHook",
    "ResponseInfo",
    "RetryHook",
    "RetryInfo",
    "SafetyClass",
    "Transport",
    "TransportHooks",
]
