"""The sans-IO flow drivers: results, exceptions thrown into flows, cleanup on cancellation."""

from __future__ import annotations

import asyncio
from typing import Any

import pytest

from AnarchyBots.resources._flow import Flow, drive_async, drive_sync


def _flow_returning(value: int) -> Flow[int]:
    got = yield "step-1"  # type: ignore[misc]
    return value + got


def _flow_catching() -> Flow[str]:
    try:
        yield "boom"  # type: ignore[misc]
    except ValueError as exc:
        return f"caught:{exc}"
    return "no-error"


def _flow_not_catching() -> Flow[str]:
    yield "boom"  # type: ignore[misc]
    return "unreachable"


def _flow_without_steps() -> Flow[str]:
    return "immediate"
    yield  # pragma: no cover  (makes this a generator)


def test_sync_driver_returns_the_flow_value_and_feeds_step_results() -> None:
    assert drive_sync(_flow_returning(10), lambda step: 5) == 15  # type: ignore[arg-type]


def test_sync_driver_throws_step_errors_into_the_flow() -> None:
    def failing(_step: Any) -> Any:
        raise ValueError("x")

    assert drive_sync(_flow_catching(), failing) == "caught:x"
    with pytest.raises(ValueError, match="x"):
        drive_sync(_flow_not_catching(), failing)


def test_sync_driver_handles_a_flow_without_steps() -> None:
    assert drive_sync(_flow_without_steps(), lambda step: None) == "immediate"


def test_sync_driver_closes_the_flow_when_a_base_exception_escapes() -> None:
    closed: list[bool] = []

    def flow() -> Flow[None]:
        try:
            yield "step"  # type: ignore[misc]
        finally:
            closed.append(True)

    def interrupt(_step: Any) -> Any:
        raise KeyboardInterrupt

    with pytest.raises(KeyboardInterrupt):
        drive_sync(flow(), interrupt)
    assert closed == [True]


async def test_async_driver_matches_the_sync_one() -> None:
    async def ok(_step: Any) -> int:
        return 5

    async def failing(_step: Any) -> Any:
        raise ValueError("x")

    assert await drive_async(_flow_returning(10), ok) == 15  # type: ignore[arg-type]
    assert await drive_async(_flow_catching(), failing) == "caught:x"
    with pytest.raises(ValueError, match="x"):
        await drive_async(_flow_not_catching(), failing)
    assert await drive_async(_flow_without_steps(), ok) == "immediate"


async def test_async_driver_never_throws_cancellation_into_the_flow_and_closes_it() -> None:
    seen: list[str] = []

    def flow() -> Flow[None]:
        try:
            yield "step"  # type: ignore[misc]
        except BaseException as exc:
            seen.append(type(exc).__name__)
            raise
        finally:
            seen.append("closed")

    async def slow(_step: Any) -> Any:
        await asyncio.sleep(10)

    task = asyncio.create_task(drive_async(flow(), slow))
    await asyncio.sleep(0)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    # closing a suspended generator raises GeneratorExit inside it; CancelledError is never thrown in
    assert seen == ["GeneratorExit", "closed"]
