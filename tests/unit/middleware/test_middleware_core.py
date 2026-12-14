"""The onion: ordering, short-circuit, error propagation, rebuilds, bounds, sync twin."""

from __future__ import annotations

import asyncio
from typing import Any

import pytest

from AnarchyBots.middleware import MiddlewareStack, SyncMiddlewareStack


def tracer(name: str, log: list[str]) -> Any:
    async def mw(subject: Any, call_next: Any) -> Any:
        log.append(f"{name}:in")
        result = await call_next(subject)
        log.append(f"{name}:out")
        return result

    return mw


class TestOrder:
    async def test_registration_order_in_and_reverse_out(self) -> None:
        log: list[str] = []
        stack: MiddlewareStack[str, str] = MiddlewareStack()
        for name in "ABC":
            stack.add(tracer(name, log))

        async def terminal(subject: str) -> str:
            log.append("terminal")
            return subject.upper()

        assert await stack.bind(terminal)("x") == "X"
        assert log == ["A:in", "B:in", "C:in", "terminal", "C:out", "B:out", "A:out"]

    async def test_insert_puts_a_layer_outside(self) -> None:
        log: list[str] = []
        stack: MiddlewareStack[str, None] = MiddlewareStack([tracer("inner", log)])
        stack.insert(0, tracer("outer", log))

        async def terminal(subject: str) -> None:
            log.append("t")

        await stack.run("x", terminal)
        assert log == ["outer:in", "inner:in", "t", "inner:out", "outer:out"]

    async def test_empty_stack_calls_the_terminal(self) -> None:
        async def terminal(subject: int) -> int:
            return subject + 1

        assert await MiddlewareStack[int, int]().bind(terminal)(1) == 2

    async def test_layers_can_replace_the_subject_and_result(self) -> None:
        async def double(subject: int, call_next: Any) -> int:
            return await call_next(subject * 2) + 1

        async def terminal(subject: int) -> int:
            return subject

        stack: MiddlewareStack[int, int] = MiddlewareStack([double, double])
        assert await stack.bind(terminal)(1) == (1 * 2 * 2) + 1 + 1


class TestFlowControl:
    async def test_short_circuit_never_reaches_inner_layers_or_terminal(self) -> None:
        log: list[str] = []

        async def veto(subject: str, call_next: Any) -> str:
            log.append("veto")
            return "vetoed"

        stack: MiddlewareStack[str, str] = MiddlewareStack([veto, tracer("inner", log)])

        async def terminal(subject: str) -> str:
            log.append("terminal")
            return "real"

        assert await stack.bind(terminal)("x") == "vetoed"
        assert log == ["veto"]

    async def test_call_next_may_be_called_repeatedly(self) -> None:
        attempts: list[int] = []

        async def retry(subject: int, call_next: Any) -> int:
            for _ in range(2):
                try:
                    return await call_next(subject)
                except RuntimeError:
                    continue
            return -1

        async def flaky(subject: int) -> int:
            attempts.append(1)
            if len(attempts) < 2:
                raise RuntimeError("once")
            return 7

        assert await MiddlewareStack[int, int]([retry]).bind(flaky)(0) == 7
        assert len(attempts) == 2

    async def test_exceptions_propagate_outward_through_every_layer(self) -> None:
        log: list[str] = []

        async def observer(subject: str, call_next: Any) -> None:
            try:
                await call_next(subject)
            except ValueError:
                log.append("saw")
                raise

        async def terminal(subject: str) -> None:
            raise ValueError("boom")

        stack: MiddlewareStack[str, None] = MiddlewareStack([observer, observer])
        with pytest.raises(ValueError, match="boom"):
            await stack.bind(terminal)("x")
        assert log == ["saw", "saw"]

    async def test_cancellation_passes_through(self) -> None:
        started = asyncio.Event()

        async def terminal(subject: str) -> None:
            started.set()
            await asyncio.sleep(30)

        stack: MiddlewareStack[str, None] = MiddlewareStack([tracer("a", [])])
        task = asyncio.create_task(stack.bind(terminal)("x"))
        await started.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    async def test_non_awaitable_middleware_is_a_clear_error(self) -> None:
        def sync_mw(subject: str, call_next: Any) -> str:
            return subject

        async def terminal(subject: str) -> str:
            return subject

        with pytest.raises(TypeError, match="async callable"):
            await MiddlewareStack[str, str]([sync_mw]).bind(terminal)("x")  # type: ignore[list-item]


class TestMutationAndBounds:
    async def test_bound_chain_follows_later_changes(self) -> None:
        log: list[str] = []
        stack: MiddlewareStack[str, None] = MiddlewareStack()

        async def terminal(subject: str) -> None:
            log.append("t")

        bound = stack.bind(terminal)
        await bound("x")
        layer = tracer("late", log)
        stack.add(layer)
        await bound("x")
        assert stack.remove(layer) is True
        assert stack.remove(layer) is False
        await bound("x")
        assert log == ["t", "late:in", "t", "late:out", "t"]

    def test_introspection(self) -> None:
        a, b = tracer("a", []), tracer("b", [])
        stack: MiddlewareStack[str, None] = MiddlewareStack([a, b])
        assert len(stack) == 2
        assert bool(stack) is True
        assert stack.middlewares == (a, b)
        assert list(stack) == [a, b]
        stack.clear()
        assert not stack

    def test_bounded_size(self) -> None:
        stack: MiddlewareStack[str, None] = MiddlewareStack(max_size=3)
        for _ in range(3):
            stack.add(tracer("x", []))
        with pytest.raises(ValueError, match="at most 3"):
            stack.add(tracer("x", []))
        with pytest.raises(ValueError, match="max_size"):
            MiddlewareStack(max_size=0)

    def test_must_be_callable(self) -> None:
        with pytest.raises(TypeError, match="callable"):
            MiddlewareStack().add("nope")  # type: ignore[arg-type]

    async def test_stacks_are_independent_instances(self) -> None:
        a: MiddlewareStack[str, None] = MiddlewareStack()
        b: MiddlewareStack[str, None] = MiddlewareStack()
        a.add(tracer("a", []))
        assert len(a) == 1
        assert len(b) == 0

    async def test_wrap_transforms_each_layer_at_compile_time(self) -> None:
        log: list[str] = []
        stack: MiddlewareStack[str, None] = MiddlewareStack([tracer("a", log)])

        def wrap(mw: Any) -> Any:
            async def wrapped(subject: str, call_next: Any) -> None:
                log.append("wrapped")
                await mw(subject, call_next)

            return wrapped

        async def terminal(subject: str) -> None: ...

        await stack.bind(terminal, wrap=wrap)("x")
        assert log == ["wrapped", "a:in", "a:out"]


class TestSyncStack:
    def test_order_and_result(self) -> None:
        log: list[str] = []

        def make(name: str) -> Any:
            def mw(subject: int, call_next: Any) -> int:
                log.append(f"{name}:in")
                out = call_next(subject)
                log.append(f"{name}:out")
                return out

            return mw

        stack: SyncMiddlewareStack[int, int] = SyncMiddlewareStack([make("A"), make("B")])
        assert stack.bind(lambda s: s * 3)(2) == 6
        assert log == ["A:in", "B:in", "B:out", "A:out"]
        assert stack.run(1, lambda s: s) == 1

    def test_rejects_async_middleware(self) -> None:
        with pytest.raises(TypeError, match="async middleware"):
            SyncMiddlewareStack().add(tracer("x", []))

    def test_follows_changes_and_wrap(self) -> None:
        stack: SyncMiddlewareStack[int, int] = SyncMiddlewareStack()
        bound = stack.bind(lambda s: s, wrap=lambda mw: mw)
        assert bound(1) == 1

        def plus(subject: int, call_next: Any) -> int:
            return call_next(subject) + 10

        stack.add(plus)
        assert bound(1) == 11
