"""Ready-made middleware: logging, timing, metrics, policy and error handling.

Every middleware here works for *any* subject that flows through a stack - a
:class:`~AnarchyBots.transport.spec.RequestSpec`, an :class:`~AnarchyBots.events.types.Event`, a command
or interaction context - because they only look at a **safe description** of the subject
(:func:`describe_subject`: kind, a low-cardinality name and the event type). Chat content, user ids,
message ids, tokens and request bodies are never read, logged or used as a metric label.

What is deliberately *not* here: rate limiting, authentication and retries. Those are engine components
(``AnarchyBots.rate_limits``, ``AnarchyBots.auth`` and ``AnarchyBots.retry``) that the transport already
runs for every attempt; re-implementing them as middleware would only create a second, subtly
different copy. See ``docs/middleware.md`` for where each integration point lives.
"""

from __future__ import annotations

import asyncio
import inspect
import logging
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Final, Literal

from AnarchyBots.middleware.errors import PolicyDeniedError
from AnarchyBots.transport.spec import RequestSpec
from AnarchyBots.utils.clock import Clock, SystemClock

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    from AnarchyBots.observability.metrics import MetricsRecorder

__all__ = [
    "ErrorMiddleware",
    "LoggingMiddleware",
    "MetricsMiddleware",
    "PolicyDecision",
    "PolicyMiddleware",
    "SubjectInfo",
    "Suppress",
    "TimingMiddleware",
    "describe_subject",
]

_LOG: Final = logging.getLogger("AnarchyBots.middleware")
_OTHER: Final = "other"


@dataclass(frozen=True, slots=True)
class SubjectInfo:
    """A safe, low-cardinality description of what is flowing through a stack.

    Attributes:
        kind: ``"request"``, ``"event"``, ``"command"``, ``"interaction"`` or the subject's type name.
        name: Endpoint template (``"POST /threads/:threadId/messages"``), event type, command name or
            button route pattern - never a user-supplied free-form value.
        event_type: The upstream event type behind an event/command/interaction, else ``None``.
    """

    kind: str
    name: str
    event_type: str | None = None


def describe_subject(subject: object) -> SubjectInfo:
    """Describe ``subject`` without touching its content (duck-typed to avoid import cycles)."""
    if isinstance(subject, RequestSpec):
        return SubjectInfo("request", subject.endpoint)
    event = getattr(subject, "event", None)
    event_type = getattr(event, "type", None)
    event_type = event_type if isinstance(event_type, str) else None
    command_name = getattr(subject, "command_name", None)
    if isinstance(command_name, str):
        return SubjectInfo("command", command_name, event_type)
    route = getattr(subject, "route", None)
    if route is not None and event_type is not None:
        return SubjectInfo("interaction", str(route), event_type)
    own_type = getattr(subject, "type", None)
    if isinstance(own_type, str) and isinstance(getattr(subject, "event_id", None), str):
        return SubjectInfo("event", own_type, own_type)
    name = type(subject).__name__
    return SubjectInfo(name, name)


async def _maybe_await(value: Any) -> Any:
    if inspect.isawaitable(value):
        return await value
    return value


# ---------------------------------------------------------------------------------------------
class LoggingMiddleware:
    """Log the start/end of every subject with its duration and outcome (never its content).

    Success is logged at ``level`` (default ``DEBUG``); a failure at ``error_level`` (default
    ``WARNING``) with the exception *type* only - exception messages from application handlers can
    contain chat text, so they are not logged unless ``include_error_message=True`` (SDK exceptions are
    already redacted).
    """

    def __init__(
        self,
        logger: logging.Logger | None = None,
        *,
        level: int = logging.DEBUG,
        error_level: int = logging.WARNING,
        include_error_message: bool = False,
        clock: Clock | None = None,
    ) -> None:
        self._log = logger if logger is not None else _LOG
        self._level = level
        self._error_level = error_level
        self._include_message = include_error_message
        self._clock: Clock = clock if clock is not None else SystemClock()

    async def __call__(self, subject: Any, call_next: Callable[[Any], Awaitable[Any]]) -> Any:
        log = self._log
        if not (log.isEnabledFor(self._level) or log.isEnabledFor(self._error_level)):
            return await call_next(subject)
        info = describe_subject(subject)
        started = self._clock.monotonic()
        try:
            result = await call_next(subject)
        except asyncio.CancelledError:
            log.log(self._level, "%s %s cancelled", info.kind, info.name)
            raise
        except Exception as exc:
            elapsed = self._clock.monotonic() - started
            detail = f": {exc}" if self._include_message else ""
            log.log(
                self._error_level,
                "%s %s failed after %.1f ms (%s)%s",
                info.kind,
                info.name,
                elapsed * 1000.0,
                type(exc).__name__,
                detail,
            )
            raise
        if log.isEnabledFor(self._level):
            log.log(
                self._level,
                "%s %s ok in %.1f ms",
                info.kind,
                info.name,
                (self._clock.monotonic() - started) * 1000.0,
            )
        return result


class TimingMiddleware:
    """Report how long each subject took to ``callback(info, seconds, outcome)``.

    ``outcome`` is ``"ok"`` or ``"error"``. The callback may be sync or async; an exception raised by
    the callback is logged and never affects the subject (observability must not break delivery).
    """

    def __init__(
        self,
        callback: Callable[[SubjectInfo, float, str], Any],
        *,
        clock: Clock | None = None,
        logger: logging.Logger | None = None,
    ) -> None:
        self._callback = callback
        self._clock: Clock = clock if clock is not None else SystemClock()
        self._log = logger if logger is not None else _LOG

    async def __call__(self, subject: Any, call_next: Callable[[Any], Awaitable[Any]]) -> Any:
        started = self._clock.monotonic()
        outcome = "ok"
        try:
            return await call_next(subject)
        except asyncio.CancelledError:
            outcome = "cancelled"
            raise
        except Exception:
            outcome = "error"
            raise
        finally:
            await self._report(subject, self._clock.monotonic() - started, outcome)

    async def _report(self, subject: Any, seconds: float, outcome: str) -> None:
        try:
            await _maybe_await(self._callback(describe_subject(subject), seconds, outcome))
        except Exception:
            self._log.warning("timing callback failed", exc_info=True)


class MetricsMiddleware:
    """Record event/command/interaction latency and outcome through a ``MetricsRecorder``.

    Uses the bounded-cardinality helpers of :mod:`AnarchyBots.observability.recorders` (the event type
    is bucketed to the known upstream types, everything else is ``"other"``). Requests are *not*
    recorded here: HTTP metrics come from ``ObservabilityHooks`` on the transport, which sees every
    attempt (retries included). Note the dispatcher already records ``anarchy_events_processed_total``
    for events; add this to the **command** stack when you want command-level granularity.
    """

    def __init__(self, metrics: MetricsRecorder, *, clock: Clock | None = None) -> None:
        self._metrics = metrics
        self._clock: Clock = clock if clock is not None else SystemClock()

    async def __call__(self, subject: Any, call_next: Callable[[Any], Awaitable[Any]]) -> Any:
        metrics = self._metrics
        if not metrics.enabled:
            return await call_next(subject)
        from AnarchyBots.observability.recorders import (
            record_event_processed,
            record_handler_failure,
        )

        info = describe_subject(subject)
        event_type = info.event_type or _OTHER
        started = self._clock.monotonic()
        try:
            result = await call_next(subject)
        except asyncio.CancelledError:
            raise
        except Exception:
            if info.kind != "request":
                record_handler_failure(metrics, event_type)
                record_event_processed(
                    metrics, event_type, self._clock.monotonic() - started, "error"
                )
            raise
        if info.kind != "request":
            record_event_processed(metrics, event_type, self._clock.monotonic() - started, "ok")
        return result


# ---------------------------------------------------------------------------------------------
@dataclass(frozen=True, slots=True)
class PolicyDecision:
    """An explicit allow/deny with a short non-sensitive ``reason`` (returned by predicates)."""

    allowed: bool
    reason: str | None = None

    @classmethod
    def allow(cls) -> PolicyDecision:
        return cls(True)

    @classmethod
    def deny(cls, reason: str | None = None) -> PolicyDecision:
        return cls(False, reason)


class PolicyMiddleware:
    """Gate every subject on a user-supplied (sync or async) predicate. **Fails closed.**

    ``predicate(subject)`` returns ``True`` / ``False`` or a :class:`PolicyDecision`. Anything that is
    not a clear allow denies: a falsy result, a non-bool result, or an exception raised by the predicate
    (logged, never swallowed into an allow). A denied subject either raises :class:`PolicyDeniedError`
    (``deny="raise"``, the default - always used for requests, because a request must produce a response)
    or is dropped quietly (``deny="skip"``; useful for event middleware, where the dispatcher would
    otherwise report the raise as a failed event).

    This is the supported hook for SaaS-style tenant checks (see ``docs/middleware.md``): the predicate
    can consult your own database, plan limits or kill switch without touching SDK internals.
    """

    def __init__(
        self,
        predicate: Callable[[Any], Any],
        *,
        deny: Literal["raise", "skip"] = "raise",
        name: str = "policy",
        logger: logging.Logger | None = None,
    ) -> None:
        if deny not in ("raise", "skip"):
            raise ValueError("deny must be 'raise' or 'skip'")
        self._predicate = predicate
        self._deny = deny
        self._name = name
        self._log = logger if logger is not None else _LOG

    async def __call__(self, subject: Any, call_next: Callable[[Any], Awaitable[Any]]) -> Any:
        decision = await self._decide(subject)
        if decision.allowed:
            return await call_next(subject)
        info = describe_subject(subject)
        self._log.info("%s denied %s %s", self._name, info.kind, info.name)
        if self._deny == "skip" and info.kind != "request":
            return None
        raise PolicyDeniedError(f"Denied by {self._name}", reason=decision.reason)

    async def _decide(self, subject: Any) -> PolicyDecision:
        try:
            result = await _maybe_await(self._predicate(subject))
        except asyncio.CancelledError:
            raise
        except Exception:
            self._log.warning(
                "%s predicate raised; denying (fail closed)", self._name, exc_info=True
            )
            return PolicyDecision.deny("policy check failed")
        if isinstance(result, PolicyDecision):
            return result
        if result is True:
            return PolicyDecision.allow()
        return PolicyDecision.deny()


# ---------------------------------------------------------------------------------------------
@dataclass(frozen=True, slots=True)
class Suppress:
    """Returned by an :class:`ErrorMiddleware` handler to swallow an error **explicitly**.

    ``reason`` is mandatory and is logged: nothing is ever swallowed silently. ``result`` is what the
    stack returns instead (``None`` for events and commands).
    """

    reason: str
    result: Any = None

    def __post_init__(self) -> None:
        if not self.reason:
            raise ValueError("Suppress needs a non-empty reason")


class ErrorMiddleware:
    """Translate or explicitly suppress errors raised further in.

    ``handler(exc, subject)`` (sync or async) returns:

    * ``None`` - re-raise the original error (the default behaviour);
    * an exception instance - raise it instead (chained ``from`` the original);
    * a :class:`Suppress` - swallow the error, log ``reason`` at WARNING and return ``Suppress.result``.

    Only ``Exception`` subclasses are offered to the handler: ``asyncio.CancelledError``,
    ``KeyboardInterrupt`` and ``SystemExit`` always propagate. If the handler itself raises, that error
    propagates chained from the original.
    """

    def __init__(
        self,
        handler: Callable[[Exception, Any], Any],
        *,
        logger: logging.Logger | None = None,
    ) -> None:
        self._handler = handler
        self._log = logger if logger is not None else _LOG

    async def __call__(self, subject: Any, call_next: Callable[[Any], Awaitable[Any]]) -> Any:
        try:
            return await call_next(subject)
        except Exception as exc:
            try:
                outcome = await _maybe_await(self._handler(exc, subject))
            except asyncio.CancelledError:
                raise
            except Exception as handler_exc:
                raise handler_exc from exc
            if outcome is None:
                raise
            if isinstance(outcome, Suppress):
                info = describe_subject(subject)
                self._log.warning(
                    "suppressed %s in %s %s: %s",
                    type(exc).__name__,
                    info.kind,
                    info.name,
                    outcome.reason,
                )
                return outcome.result
            if isinstance(outcome, Exception):
                raise outcome from exc
            msg = "an ErrorMiddleware handler must return None, an Exception or Suppress"
            raise TypeError(msg) from exc
