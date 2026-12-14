"""Retry policy: pure decision logic (sans-IO).

The policy never sleeps, never performs I/O and never raises: given *what happened* on an attempt
(:class:`Outcome`), the request's *safety class* and the bookkeeping (attempts so far, elapsed time, age of
the idempotency key) it returns a :class:`RetryDecision`. The transport executor turns that decision into
a sleep, a retry or an exception.

The rules implement ``docs/architecture.md`` §4.6.1:

* ``401``/``400``/``403``/``404``/``409``/``413`` are never retried (credentials are never retried).
* ``read`` and ``idempotent`` requests are retried on network errors, timeouts, ``429`` and
  ``500``/``502``/``503``/``504``.
* ``keyed`` requests (message sends carrying an ``Idempotency-Key``) are retried on network errors,
  timeouts, ``429`` and ``503`` with the same key and a byte-identical body, and only while the key's
  server-side lifetime has not elapsed.
* ``unsafe`` requests are retried **only** when the server certainly did not act: ``429`` (limits are charged
  before any work), the documented ``image_busy`` cause, connection failures that happened before any byte
  was sent, and a bare ``503`` only if ``retry_unsafe_on_503`` is enabled.
* A failure that is *ambiguous* (the request may have been processed) and is not retried on a state-changing
  request is flagged ``delivery_uncertain`` so the caller can raise ``DeliveryUncertainError``.
* ``Retry-After`` takes precedence over the computed backoff but is capped by ``max_retry_after``: above the
  cap the policy refuses to retry instead of sleeping.
"""

from __future__ import annotations

import random
from dataclasses import dataclass
from typing import TYPE_CHECKING, Final, Literal

from AnarchyBots.constants import Limits

if TYPE_CHECKING:
    from AnarchyBots.config import RetryConfig

__all__ = [
    "CERTAIN_NOT_PROCESSED_CAUSES",
    "Outcome",
    "OutcomeKind",
    "RetryDecision",
    "RetryPolicy",
    "RetryReason",
    "SafetyClass",
]

SafetyClass = Literal["read", "idempotent", "keyed", "unsafe"]
OutcomeKind = Literal["response", "network", "timeout", "protocol"]


class RetryReason:
    """Stable, low-cardinality reason strings (safe to use as metric labels)."""

    NETWORK: Final = "network_error"
    NETWORK_UNSENT: Final = "network_error_unsent"
    TIMEOUT: Final = "timeout"
    RATE_LIMITED: Final = "rate_limited"
    SERVER_ERROR: Final = "server_error"
    SERVICE_UNAVAILABLE: Final = "service_unavailable"
    IMAGE_BUSY: Final = "image_busy"
    # Terminal reasons (retry=False)
    NON_RETRYABLE: Final = "non_retryable"
    TLS_ERROR: Final = "tls_error"
    PROTOCOL_ERROR: Final = "protocol_error"
    UNSAFE_AMBIGUOUS: Final = "unsafe_ambiguous"
    UNSAFE_NOT_RETRIED: Final = "unsafe_not_retried"
    KEYED_NOT_RETRIED: Final = "keyed_not_retried"
    READS_DISABLED: Final = "retries_disabled_for_reads"
    MAX_ATTEMPTS: Final = "max_attempts"
    MAX_ELAPSED: Final = "max_elapsed"
    RETRY_AFTER_CAP: Final = "retry_after_exceeds_cap"
    KEY_LIFETIME: Final = "idempotency_key_lifetime"
    CLOSED: Final = "client_closed"


#: Documented causes whose answer means "nothing was done, try again in a moment".
CERTAIN_NOT_PROCESSED_CAUSES: Final[frozenset[str]] = frozenset({"image_busy", "live_unavailable"})

#: Causes that are retried even for ``unsafe`` requests (documented "retry in a few seconds").
_UNSAFE_RETRY_CAUSES: Final[frozenset[str]] = frozenset({"image_busy"})

_RETRYABLE_READ_STATUSES: Final[frozenset[int]] = frozenset({500, 502, 503, 504})
_RETRYABLE_KEYED_STATUSES: Final[frozenset[int]] = frozenset({503})


@dataclass(frozen=True, slots=True)
class Outcome:
    """What happened on one attempt, reduced to what the retry rules need.

    Attributes:
        kind: ``response`` (an HTTP answer, possibly an API error), ``network`` (connection level failure),
            ``timeout`` (any timeout) or ``protocol`` (an answer that could not be understood).
        status: Effective HTTP status for ``response`` (and for a ``protocol`` failure that had a status).
        cause: The stable ``anarchy:error`` cause when the server named one.
        retry_after: Parsed ``Retry-After`` seconds (already validated, finite, non-negative) or ``None``.
        request_sent: ``False`` when the request certainly never reached the server (DNS/connect failure,
            pool timeout). ``True`` when it may have been (fully or partly) sent.
        tls: ``True`` for deterministic TLS failures (certificate verification, handshake); never retried.
    """

    kind: OutcomeKind
    status: int | None = None
    cause: str | None = None
    retry_after: float | None = None
    request_sent: bool = True
    tls: bool = False

    @property
    def is_success_status(self) -> bool:
        """True for a 2xx response (a ``protocol`` failure with a 2xx status means "processed, unreadable")."""
        return self.status is not None and 200 <= self.status < 300


@dataclass(frozen=True, slots=True)
class RetryDecision:
    """The policy's verdict for one failed attempt.

    Attributes:
        retry: Whether the executor should try again after ``delay`` seconds.
        delay: Seconds to wait before the next attempt (``0.0`` when ``retry`` is ``False``).
        reason: A stable :class:`RetryReason` string describing *why* (retry reason or terminal reason).
        delivery_uncertain: ``True`` when the failure is ambiguous for a state-changing request and no
            further attempt will be made: the caller must raise ``DeliveryUncertainError``.
    """

    retry: bool
    delay: float
    reason: str
    delivery_uncertain: bool = False


def _no(reason: str, *, uncertain: bool = False) -> RetryDecision:
    return RetryDecision(retry=False, delay=0.0, reason=reason, delivery_uncertain=uncertain)


class RetryPolicy:
    """Exponential backoff with jitter, capped ``Retry-After`` precedence and request-safety awareness."""

    def __init__(
        self,
        *,
        max_attempts: int = 3,
        base_delay: float = 0.5,
        max_delay: float = 30.0,
        multiplier: float = 2.0,
        jitter: Literal["none", "full", "equal"] = "full",
        max_elapsed: float = 60.0,
        max_retry_after: float = 60.0,
        retry_reads: bool = True,
        retry_unsafe_on_503: bool = False,
        allow_retry_beyond_dedup: bool = False,
        rng: random.Random | None = None,
    ) -> None:
        if max_attempts < 1:
            msg = "max_attempts must be >= 1"
            raise ValueError(msg)
        self.max_attempts = max_attempts
        self.base_delay = base_delay
        self.max_delay = max_delay
        self.multiplier = multiplier
        self.jitter = jitter
        self.max_elapsed = max_elapsed
        self.max_retry_after = max_retry_after
        self.retry_reads = retry_reads
        self.retry_unsafe_on_503 = retry_unsafe_on_503
        self.allow_retry_beyond_dedup = allow_retry_beyond_dedup
        # A private Random instance: no shared module-level state between bots.
        self._rng = rng if rng is not None else random.Random()  # noqa: S311 - backoff jitter, not a security decision  # nosec B311

    @classmethod
    def from_config(cls, config: RetryConfig, *, rng: random.Random | None = None) -> RetryPolicy:
        """Build a policy from :class:`AnarchyBots.config.RetryConfig`."""
        return cls(
            max_attempts=config.max_attempts,
            base_delay=config.base_delay,
            max_delay=config.max_delay,
            multiplier=config.multiplier,
            jitter=config.jitter,
            max_elapsed=config.max_elapsed,
            max_retry_after=config.max_retry_after,
            retry_reads=config.retry_reads,
            retry_unsafe_on_503=config.retry_unsafe_on_503,
            allow_retry_beyond_dedup=config.allow_retry_beyond_dedup,
            rng=rng,
        )

    # ------------------------------------------------------------------ backoff
    def backoff(self, attempts_made: int) -> float:
        """Computed (jittered) backoff after ``attempts_made`` failed attempts (1-based)."""
        exponent = max(attempts_made - 1, 0)
        try:
            raw = self.base_delay * (self.multiplier**exponent)
        except OverflowError:
            raw = self.max_delay
        capped = min(raw, self.max_delay)
        return self._apply_jitter(capped)

    def _apply_jitter(self, delay: float) -> float:
        if delay <= 0 or self.jitter == "none":
            return max(delay, 0.0)
        if self.jitter == "full":
            return self._rng.uniform(0.0, delay)
        return delay / 2 + self._rng.uniform(0.0, delay / 2)  # "equal"

    def _retry_after_delay(self, retry_after: float) -> float:
        """``Retry-After`` has precedence; a little extra jitter spreads synchronized retries (never below it)."""
        if self.jitter == "none":
            return retry_after
        spread = min(1.0, retry_after * 0.1)
        return retry_after + self._rng.uniform(0.0, spread)

    # ------------------------------------------------------------------ decision
    def decide(
        self,
        *,
        safety: SafetyClass,
        attempts_made: int,
        elapsed: float,
        outcome: Outcome,
        key_age: float | None = None,
    ) -> RetryDecision:
        """Decide whether to retry after a failed attempt.

        Args:
            safety: The request's safety class.
            attempts_made: Attempts already made, including the one that just failed (>= 1).
            elapsed: Seconds since the logical request started (monotonic).
            outcome: What happened on the failed attempt.
            key_age: Seconds since the idempotency key was first sent (``keyed`` requests only).
        """
        state_changing = safety in ("keyed", "unsafe")
        ambiguous = state_changing and self.is_ambiguous(outcome)

        wants = self._wants_retry(safety, outcome)
        if wants is None:  # not retryable by class
            return _no(self._terminal_reason(safety, outcome), uncertain=ambiguous)
        reason, uses_retry_after = wants

        if attempts_made >= self.max_attempts:
            return _no(RetryReason.MAX_ATTEMPTS, uncertain=ambiguous)

        if uses_retry_after and outcome.retry_after is not None:
            if outcome.retry_after > self.max_retry_after:
                return _no(RetryReason.RETRY_AFTER_CAP, uncertain=ambiguous)
            delay = self._retry_after_delay(outcome.retry_after)
        else:
            delay = self.backoff(attempts_made)

        if elapsed + delay > self.max_elapsed:
            return _no(RetryReason.MAX_ELAPSED, uncertain=ambiguous)

        if (
            safety == "keyed"
            and key_age is not None
            and not self.allow_retry_beyond_dedup
            and key_age + delay >= Limits.IDEMPOTENCY_KEY_TTL_S
        ):
            # Beyond the server's deduplication guarantee a retry could double-post.
            return _no(RetryReason.KEY_LIFETIME, uncertain=True)

        return RetryDecision(retry=True, delay=delay, reason=reason)

    # ------------------------------------------------------------------ internals
    @staticmethod
    def is_ambiguous(outcome: Outcome) -> bool:
        """Could the server have processed the request even though we got no usable answer?"""
        if outcome.tls:
            return False
        if outcome.kind in ("network", "timeout"):
            return outcome.request_sent
        if outcome.kind == "protocol":
            # A 2xx we could not read: it was processed. A 5xx / no status: unknown. A 3xx/4xx: refused.
            status = outcome.status
            return status is None or 200 <= status < 300 or status >= 500
        # response
        status = outcome.status or 0
        if status == 429 or outcome.cause == "rate_limited":
            return False
        if outcome.cause in CERTAIN_NOT_PROCESSED_CAUSES:
            return False
        return status >= 500

    def _terminal_reason(self, safety: SafetyClass, outcome: Outcome) -> str:  # noqa: PLR0911
        if outcome.tls:
            return RetryReason.TLS_ERROR
        if outcome.kind == "protocol":
            return RetryReason.PROTOCOL_ERROR
        if safety == "unsafe" and self.is_ambiguous(outcome):
            return RetryReason.UNSAFE_AMBIGUOUS
        if safety == "unsafe" and (outcome.status or 0) >= 500:
            return RetryReason.UNSAFE_NOT_RETRIED
        if safety == "keyed" and (outcome.status or 0) >= 500:
            return RetryReason.KEYED_NOT_RETRIED
        if (
            safety in ("read", "idempotent")
            and not self.retry_reads
            and self._read_would_retry(outcome)
        ):
            return RetryReason.READS_DISABLED
        return RetryReason.NON_RETRYABLE

    def _read_would_retry(self, outcome: Outcome) -> bool:
        if outcome.kind in ("network", "timeout"):
            return True
        return outcome.kind == "response" and (outcome.status or 0) in _RETRYABLE_READ_STATUSES

    def _wants_retry(  # noqa: PLR0911 - a flat decision table
        self, safety: SafetyClass, outcome: Outcome
    ) -> tuple[str, bool] | None:
        """Return ``(reason, honours_retry_after)`` if this outcome is retryable for ``safety``, else ``None``."""
        if outcome.tls or outcome.kind == "protocol":
            return None

        status = outcome.status or 0
        cause = outcome.cause

        # 429 is certain-not-processed: retry for every safety class (reads may opt out of nothing here).
        if outcome.kind == "response" and (status == 429 or cause == "rate_limited"):
            return (RetryReason.RATE_LIMITED, True)

        # Credentials / client errors are never retried.
        if outcome.kind == "response" and status < 500:
            return None

        if outcome.kind in ("network", "timeout"):
            reason = RetryReason.TIMEOUT if outcome.kind == "timeout" else RetryReason.NETWORK
            if not outcome.request_sent:
                # Certainly never reached the server: safe for every class (even unsafe).
                return (RetryReason.NETWORK_UNSENT, False)
            if safety in ("read", "idempotent"):
                return (reason, False) if self.retry_reads else None
            if safety == "keyed":
                return (reason, False)
            return None  # unsafe + ambiguous transport failure

        # 5xx answers
        if cause in _UNSAFE_RETRY_CAUSES:
            return (RetryReason.IMAGE_BUSY, True)
        sreason = RetryReason.SERVICE_UNAVAILABLE if status == 503 else RetryReason.SERVER_ERROR
        if safety in ("read", "idempotent"):
            if self.retry_reads and status in _RETRYABLE_READ_STATUSES:
                return (sreason, True)
            return None
        if safety == "keyed":
            return (sreason, True) if status in _RETRYABLE_KEYED_STATUSES else None
        # unsafe
        if status == 503 and self.retry_unsafe_on_503:
            return (sreason, True)
        return None
