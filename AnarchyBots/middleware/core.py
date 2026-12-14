"""The onion: a small, composable middleware stack (async and sync flavours).

A *middleware* is a callable ``(subject, call_next) -> result``. ``subject`` is whatever flows through
the stack (a :class:`~AnarchyBots.transport.spec.RequestSpec`, an
:class:`~AnarchyBots.events.types.Event`, a command context, ...) and ``call_next(subject)`` continues
with the rest of the chain and finally the *terminal* (the real transport call / handler).

Execution order (deterministic, documented in ``docs/middleware.md``)
---------------------------------------------------------------------
Middleware run in **registration order on the way in** and in **reverse registration order on the way
out**: the first one added is the outermost layer::

    stack.add(A); stack.add(B)
    A(before) -> B(before) -> terminal -> B(after) -> A(after)

Rules
-----
* A middleware may call ``call_next`` zero times (short-circuit / veto), once (normal) or several times
  (e.g. a retry layer). It may pass a *different* subject to ``call_next`` (copy-on-write; request
  middleware is additionally validated, see :mod:`AnarchyBots.middleware.request`).
* Exceptions propagate outward unchanged, exactly like nested ``try`` blocks; a middleware that wants to
  translate or swallow an error must do so explicitly (see :class:`~AnarchyBots.middleware.builtin.ErrorMiddleware`).
  ``asyncio.CancelledError`` is never intercepted by anything in this package.
* The stack holds no per-bot global state: create one per client/app. The compiled chain is cached and
  only rebuilt when the stack changes, so the steady-state cost is one Python call per layer.
* The stack is bounded (``max_size``, default 32) so a misconfigured application cannot build an
  unboundedly deep call chain.
"""

# pyright: reportPrivateUsage=false
# (the bound-chain classes are friend classes of the stacks.)
from __future__ import annotations

import inspect
from collections.abc import Awaitable, Callable, Iterable
from typing import Any, Generic, TypeVar

__all__ = [
    "AsyncHandler",
    "AsyncMiddleware",
    "MiddlewareStack",
    "SyncHandler",
    "SyncMiddleware",
    "SyncMiddlewareStack",
]

T = TypeVar("T")
R = TypeVar("R")

AsyncHandler = Callable[[T], Awaitable[R]]
"""``async def handler(subject) -> result``."""
AsyncMiddleware = Callable[[T, AsyncHandler[T, R]], Awaitable[R]]
"""``async def middleware(subject, call_next) -> result``."""
SyncHandler = Callable[[T], R]
SyncMiddleware = Callable[[T, SyncHandler[T, R]], R]

DEFAULT_MAX_SIZE = 32


class _StackBase(Generic[T, R]):
    """Shared registration logic of the async and sync stacks."""

    def __init__(
        self, middlewares: Iterable[Any] = (), *, max_size: int = DEFAULT_MAX_SIZE
    ) -> None:
        if max_size < 1:
            raise ValueError("max_size must be >= 1")
        self._max_size = max_size
        self._items: list[Any] = []
        self._version = 0
        for middleware in middlewares:
            self.add(middleware)

    # ------------------------------------------------------------------ registration
    def add(self, middleware: Any) -> None:
        """Append ``middleware`` (it becomes the innermost layer registered so far)."""
        self._check(middleware)
        self._items.append(middleware)
        self._version += 1

    def insert(self, index: int, middleware: Any) -> None:
        """Insert ``middleware`` at ``index`` (``0`` = outermost)."""
        self._check(middleware)
        self._items.insert(index, middleware)
        self._version += 1

    def remove(self, middleware: Any) -> bool:
        """Remove the first occurrence of ``middleware``; returns whether it was registered."""
        try:
            self._items.remove(middleware)
        except ValueError:
            return False
        self._version += 1
        return True

    def clear(self) -> None:
        """Remove every middleware."""
        self._items.clear()
        self._version += 1

    def _check(self, middleware: Any) -> None:
        if not callable(middleware):
            msg = f"middleware must be callable, got {type(middleware).__name__}"
            raise TypeError(msg)
        if len(self._items) >= self._max_size:
            msg = f"a middleware stack holds at most {self._max_size} layers"
            raise ValueError(msg)

    # ------------------------------------------------------------------ introspection
    def __len__(self) -> int:
        return len(self._items)

    def __bool__(self) -> bool:
        return bool(self._items)

    def __iter__(self) -> Any:
        return iter(tuple(self._items))

    @property
    def middlewares(self) -> tuple[Any, ...]:
        """The registered middleware, outermost first."""
        return tuple(self._items)


class MiddlewareStack(_StackBase[T, R]):
    """Async onion. ``bind(terminal)`` returns the composed callable; ``run`` is a one-shot helper."""

    def add(self, middleware: AsyncMiddleware[T, R]) -> None:
        """Append an async middleware (see the module docstring for the ordering contract)."""
        super().add(middleware)

    def bind(
        self,
        terminal: AsyncHandler[T, R],
        *,
        wrap: Callable[[Any], Any] | None = None,
    ) -> AsyncHandler[T, R]:
        """Return ``async def call(subject)`` running the stack around ``terminal``.

        The chain is compiled lazily and rebuilt automatically after :meth:`add` / :meth:`remove`.
        ``wrap`` (optional) transforms every middleware when the chain is compiled; the request
        middleware wrapper uses it to enforce its guard rails on each layer.
        """
        return _AsyncBound(self, terminal, wrap)

    async def run(self, subject: T, terminal: AsyncHandler[T, R]) -> R:
        """Run ``subject`` through the stack and ``terminal`` once (compiles every call)."""
        return await _compile_async(tuple(self._items), terminal)(subject)


class SyncMiddlewareStack(_StackBase[T, R]):
    """Blocking twin of :class:`MiddlewareStack` for the synchronous client."""

    def add(self, middleware: SyncMiddleware[T, R]) -> None:
        """Append a synchronous middleware."""
        if inspect.iscoroutinefunction(middleware):
            msg = "an async middleware cannot be used in a synchronous stack"
            raise TypeError(msg)
        super().add(middleware)

    def bind(
        self,
        terminal: SyncHandler[T, R],
        *,
        wrap: Callable[[Any], Any] | None = None,
    ) -> SyncHandler[T, R]:
        """Return ``def call(subject)`` running the stack around ``terminal`` (see async ``bind``)."""
        return _SyncBound(self, terminal, wrap)

    def run(self, subject: T, terminal: SyncHandler[T, R]) -> R:
        """Run ``subject`` through the stack and ``terminal`` once."""
        return _compile_sync(tuple(self._items), terminal)(subject)


# ---------------------------------------------------------------------------------------------
# compilation
def _compile_async(items: tuple[Any, ...], terminal: AsyncHandler[T, R]) -> AsyncHandler[T, R]:
    chain: AsyncHandler[T, R] = terminal
    for middleware in reversed(items):
        chain = _layer_async(middleware, chain)
    return chain


def _layer_async(middleware: Any, nxt: AsyncHandler[T, R]) -> AsyncHandler[T, R]:
    async def call(subject: T) -> R:
        result = middleware(subject, nxt)
        if not inspect.isawaitable(result):
            msg = (
                f"middleware {getattr(middleware, '__qualname__', repr(middleware))} "
                "must be an async callable (it returned a non-awaitable)"
            )
            raise TypeError(msg)
        return await result  # type: ignore[no-any-return]

    return call


def _compile_sync(items: tuple[Any, ...], terminal: SyncHandler[T, R]) -> SyncHandler[T, R]:
    chain: SyncHandler[T, R] = terminal
    for middleware in reversed(items):
        chain = _layer_sync(middleware, chain)
    return chain


def _layer_sync(middleware: Any, nxt: SyncHandler[T, R]) -> SyncHandler[T, R]:
    def call(subject: T) -> R:
        return middleware(subject, nxt)  # type: ignore[no-any-return]

    return call


class _AsyncBound:
    """A compiled async chain that follows later changes to its stack."""

    __slots__ = ("_built", "_chain", "_stack", "_terminal", "_wrap")

    def __init__(
        self,
        stack: MiddlewareStack[Any, Any],
        terminal: AsyncHandler[Any, Any],
        wrap: Callable[[Any], Any] | None,
    ) -> None:
        self._stack = stack
        self._terminal = terminal
        self._wrap = wrap
        self._built = -1
        self._chain: AsyncHandler[Any, Any] = terminal

    async def __call__(self, subject: Any) -> Any:
        stack = self._stack
        if self._built != stack._version:
            items = tuple(stack._items)
            if self._wrap is not None:
                items = tuple(self._wrap(m) for m in items)
            self._chain = _compile_async(items, self._terminal)
            self._built = stack._version
        return await self._chain(subject)


class _SyncBound:
    __slots__ = ("_built", "_chain", "_stack", "_terminal", "_wrap")

    def __init__(
        self,
        stack: SyncMiddlewareStack[Any, Any],
        terminal: SyncHandler[Any, Any],
        wrap: Callable[[Any], Any] | None,
    ) -> None:
        self._stack = stack
        self._terminal = terminal
        self._wrap = wrap
        self._built = -1
        self._chain: SyncHandler[Any, Any] = terminal

    def __call__(self, subject: Any) -> Any:
        stack = self._stack
        if self._built != stack._version:
            items = tuple(stack._items)
            if self._wrap is not None:
                items = tuple(self._wrap(m) for m in items)
            self._chain = _compile_sync(items, self._terminal)
            self._built = stack._version
        return self._chain(subject)
