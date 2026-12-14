"""Retry engine: policy (sans-IO decisions), idempotency-key tracking and an optional circuit breaker."""

from __future__ import annotations

from AnarchyBot.retry.breaker import BreakerSnapshot, BreakerState, CircuitBreaker
from AnarchyBot.retry.idempotency import IdempotencyTracker, request_digest
from AnarchyBot.retry.policy import (
    CERTAIN_NOT_PROCESSED_CAUSES,
    Outcome,
    OutcomeKind,
    RetryDecision,
    RetryPolicy,
    RetryReason,
    SafetyClass,
)

__all__ = [
    "CERTAIN_NOT_PROCESSED_CAUSES",
    "BreakerSnapshot",
    "BreakerState",
    "CircuitBreaker",
    "IdempotencyTracker",
    "Outcome",
    "OutcomeKind",
    "RetryDecision",
    "RetryPolicy",
    "RetryReason",
    "SafetyClass",
    "request_digest",
]
