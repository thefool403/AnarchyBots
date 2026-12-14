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

from AnarchyBot.transport.async_ import AsyncTransport
from AnarchyBot.transport.executor import Action, AttemptPlan, RequestExecutor, RequestState
from AnarchyBot.transport.hooks import (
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
from AnarchyBot.transport.protocols import AsyncRateLimitGate, RateLimitGate
from AnarchyBot.transport.spec import ApiResponse, RawResponse, RequestSpec, SafetyClass
from AnarchyBot.transport.stats import PoolStats
from AnarchyBot.transport.sync import Transport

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
