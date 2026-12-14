"""``wait_within``: timeout semantics, and the cancellation race that Python 3.11's ``asyncio.wait_for`` loses."""

from __future__ import annotations

import asyncio

import pytest

from AnarchyBots.utils.aio import wait_within


async def test_returns_the_result() -> None:
    async def inner() -> int:
        return 7

    assert await wait_within(inner(), 1.0) == 7
    assert await wait_within(inner(), None) == 7  # no deadline


async def test_raises_timeout_error_and_cancels_the_inner_awaitable() -> None:
    cancelled = asyncio.Event()

    async def inner() -> None:
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            cancelled.set()
            raise

    with pytest.raises(TimeoutError):
        await wait_within(inner(), 0.01)
    assert cancelled.is_set()


async def test_propagates_the_inner_exception() -> None:
    async def inner() -> None:
        raise ValueError("boom")

    with pytest.raises(ValueError, match="boom"):
        await wait_within(inner(), 1.0)


async def test_a_cancel_racing_with_completion_is_never_swallowed() -> None:
    """The awaited operation finishes in the SAME loop iteration as the caller's cancel().

    ``asyncio.wait_for`` on Python <= 3.11 returns the result and drops the cancellation; the caller then
    carries on as if it had never been cancelled (and e.g. sleeps for an hour).
    """
    finished = asyncio.Event()
    carried_on = False

    async def inner() -> int:
        await finished.wait()
        return 1

    async def caller() -> None:
        nonlocal carried_on
        await wait_within(inner(), 5.0)
        carried_on = True
        await asyncio.sleep(3600)

    task = asyncio.get_running_loop().create_task(caller())
    await asyncio.sleep(0.01)  # the caller is now waiting inside wait_within
    finished.set()  # the inner operation completes ...
    task.cancel()  # ... and the caller is cancelled in the same loop iteration
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(task, 2.0)
    assert carried_on is False
