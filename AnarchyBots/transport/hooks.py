"""Request / response / error / retry hooks.

Hooks are the observation and policy extension point of the transport (metrics, tracing, structured
logging, SaaS policy checks). They receive **redacted, frozen views** of what is happening: they can never see
the bot token, the ``Authorization`` header, webhook secrets or a request/response body, and they cannot
mutate the request. A hook is any callable taking one view object; it may be a plain function or a coroutine
function (coroutine functions are rejected by the *synchronous* transport at construction time).

Semantics (also documented in ``docs/architecture.md``):

* ``on_request`` runs before **every** attempt (after the rate limiter admitted it). An exception raised by a
  request hook **aborts the call** and propagates to the caller (this is how a policy check vetoes a request).
* ``on_response`` runs for every HTTP answer, including error statuses.
* ``on_error`` runs for every attempt that failed (network error, timeout, protocol error, API error), with
  ``will_retry`` telling whether another attempt follows.
* ``on_retry`` runs right before the transport sleeps for a retry.
* Exceptions raised by ``on_response`` / ``on_error`` / ``on_retry`` are logged and **do not** affect traffic
  (observability must not break delivery); they are never silently swallowed.

Hooks can be passed as bare callables grouped in :class:`TransportHooks`, or as any object exposing
``on_request`` / ``on_response`` / ``on_error`` / ``on_retry`` methods (duck typing).
"""

from __future__ import annotations

import inspect
import logging
from collections.abc import Awaitable, Callable, Iterable, Iterator, Mapping
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import Any, Final, TypeAlias, cast

__all__ = [
    "ErrorHook",
    "ErrorInfo",
    "HookRunner",
    "RequestHook",
    "RequestInfo",
    "ResponseHook",
    "ResponseInfo",
    "RetryHook",
    "RetryInfo",
    "TransportHooks",
]

_log = logging.getLogger("AnarchyBots.transport")


def _frozen_map(data: Mapping[str, str]) -> Mapping[str, str]:
    return MappingProxyType(dict(data))


@dataclass(frozen=True, slots=True)
class RequestInfo:
    """Redacted view of an outgoing attempt (no body, no credentials)."""

    request_id: str
    method: str
    endpoint: str
    url: str
    attempt: int
    safety: str
    headers: Mapping[str, str]
    body_size: int
    bot_id: str | None = None
    idempotency_key: str | None = None


@dataclass(frozen=True, slots=True)
class ResponseInfo:
    """Redacted view of an HTTP answer (no body)."""

    request: RequestInfo
    http_status: int
    headers: Mapping[str, str]
    duration: float
    replayed: bool = False
    retry_after: float | None = None
    rule: str | None = None
    cause: str | None = None
    will_retry: bool = False
    retry_delay: float | None = None


@dataclass(frozen=True, slots=True)
class ErrorInfo:
    """Redacted view of a failed attempt.

    ``error`` is the (already redacted) SDK exception that is raised if ``will_retry`` is false.
    """

    request: RequestInfo
    error: BaseException
    error_type: str
    message: str
    duration: float
    will_retry: bool
    reason: str
    retry_delay: float | None = None
    cause: str | None = None
    http_status: int | None = None


@dataclass(frozen=True, slots=True)
class RetryInfo:
    """Emitted right before the transport sleeps ahead of another attempt."""

    request: RequestInfo
    next_attempt: int
    delay: float
    reason: str
    error_type: str | None = None
    http_status: int | None = None
    cause: str | None = None


RequestHook: TypeAlias = Callable[[RequestInfo], "Awaitable[None] | None"]
ResponseHook: TypeAlias = Callable[[ResponseInfo], "Awaitable[None] | None"]
ErrorHook: TypeAlias = Callable[[ErrorInfo], "Awaitable[None] | None"]
RetryHook: TypeAlias = Callable[[RetryInfo], "Awaitable[None] | None"]

_HOOK_NAMES: Final = ("on_request", "on_response", "on_error", "on_retry")


@dataclass(frozen=True, slots=True)
class TransportHooks:
    """A bundle of hook callables (each field is a tuple of callables)."""

    on_request: tuple[RequestHook, ...] = ()
    on_response: tuple[ResponseHook, ...] = ()
    on_error: tuple[ErrorHook, ...] = ()
    on_retry: tuple[RetryHook, ...] = ()

    @classmethod
    def collect(cls, hooks: Iterable[object] | object | None) -> TransportHooks:
        """Merge :class:`TransportHooks` bundles and duck-typed hook objects into one bundle."""
        if hooks is None:
            return cls()
        items: Iterable[object] = (
            (hooks,) if isinstance(hooks, TransportHooks) else _as_iterable(hooks)
        )
        buckets: dict[str, list[Any]] = {name: [] for name in _HOOK_NAMES}
        for item in items:
            if isinstance(item, TransportHooks):
                for name in _HOOK_NAMES:
                    buckets[name].extend(getattr(item, name))
                continue
            found = False
            for name in _HOOK_NAMES:
                fn = getattr(item, name, None)
                if callable(fn):
                    buckets[name].append(fn)
                    found = True
            if not found:
                msg = (
                    "transport hooks must be TransportHooks or objects exposing on_request/on_response/"
                    f"on_error/on_retry; got {type(item).__name__}"
                )
                raise TypeError(msg)
        return cls(
            on_request=tuple(buckets["on_request"]),
            on_response=tuple(buckets["on_response"]),
            on_error=tuple(buckets["on_error"]),
            on_retry=tuple(buckets["on_retry"]),
        )

    @property
    def has_async(self) -> bool:
        """True if any hook is declared as a coroutine function."""
        return any(
            inspect.iscoroutinefunction(fn)
            for group in (self.on_request, self.on_response, self.on_error, self.on_retry)
            for fn in group
        )

    @property
    def is_empty(self) -> bool:
        return not (self.on_request or self.on_response or self.on_error or self.on_retry)


def _as_iterable(hooks: object) -> Iterable[object]:
    if isinstance(hooks, Iterable) and not isinstance(hooks, (str, bytes)):
        return cast("Iterable[object]", hooks)
    return (hooks,)


@dataclass(slots=True)
class HookRunner:
    """Runs hook groups with the exception policy described in the module docstring."""

    hooks: TransportHooks = field(default_factory=TransportHooks)

    # ----- async -----
    async def arun_request(self, info: RequestInfo) -> None:
        for fn in self.hooks.on_request:
            result = fn(info)
            if inspect.isawaitable(result):
                await result  # an exception here aborts the request (veto)

    async def arun_soft(self, group: str, info: object) -> None:
        for fn in getattr(self.hooks, group):
            try:
                result = fn(info)
                if inspect.isawaitable(result):
                    await result
            except Exception:
                _log.warning("transport %s hook %r failed", group, fn, exc_info=True)

    # ----- sync -----
    def run_request(self, info: RequestInfo) -> None:
        for fn in self.hooks.on_request:
            result = fn(info)
            _reject_awaitable(result, fn)

    def run_soft(self, group: str, info: object) -> None:
        for fn in getattr(self.hooks, group):
            try:
                result = fn(info)
                _reject_awaitable(result, fn)
            except Exception:
                _log.warning("transport %s hook %r failed", group, fn, exc_info=True)


def _reject_awaitable(result: object, fn: object) -> None:
    if inspect.isawaitable(result):
        if inspect.iscoroutine(result):
            result.close()
        msg = f"hook {fn!r} returned an awaitable but the synchronous Transport cannot await it"
        raise TypeError(msg)


def make_frozen_headers(data: Mapping[str, str]) -> Mapping[str, str]:
    """Read-only copy of an (already redacted) header mapping."""
    return _frozen_map(data)


class LazyRedactedHeaders(Mapping[str, str]):
    """Read-only header view that is **redacted the first time anyone reads it**.

    Most requests run without any hook, and redacting a request's and a response's headers costs
    about 70 us per request (a dozen regular expressions per value), so the work is deferred until a
    hook, a log record or ``repr`` actually looks at the view.

    ``pending`` must be a *private, fresh* dict that carries no credentials of its own (the
    transport replaces the ``Authorization`` value before building the view): redaction is the
    second line of defence, not the first. ``repr``, ``copy`` and ``pickle`` only ever expose the
    redacted form. Behaves like the ``MappingProxyType`` it replaces: read-only, ``==`` a dict.
    """

    __slots__ = ("_pending", "_redact", "_view")

    def __init__(
        self, pending: dict[str, str], redact: Callable[[Mapping[str, str]], dict[str, str]]
    ) -> None:
        self._pending: dict[str, str] | None = pending
        self._redact = redact
        self._view: Mapping[str, str] | None = None

    def _materialize(self) -> Mapping[str, str]:
        view = self._view
        if view is None:
            pending = self._pending
            view = MappingProxyType(self._redact(pending if pending is not None else {}))
            self._view = view
            self._pending = None  # drop the unredacted values as soon as they are not needed
        return view

    def __getitem__(self, key: str) -> str:
        return self._materialize()[key]

    def __iter__(self) -> Iterator[str]:
        return iter(self._materialize())

    def __len__(self) -> int:
        return len(self._materialize())

    def __repr__(self) -> str:
        return repr(dict(self._materialize()))

    def __reduce__(self) -> tuple[type[dict[str, str]], tuple[dict[str, str]]]:
        return dict, (dict(self._materialize()),)


def make_lazy_headers(
    data: dict[str, str], redact: Callable[[Mapping[str, str]], dict[str, str]]
) -> Mapping[str, str]:
    """Read-only view of ``data`` (a fresh dict, no credentials) that redacts on first read."""
    return LazyRedactedHeaders(data, redact)
