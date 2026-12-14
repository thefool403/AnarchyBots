"""Small asyncio helpers that stay correct on every supported Python (3.11+)."""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING, TypeVar

if TYPE_CHECKING:
    from collections.abc import Awaitable

__all__ = ["wait_within"]

_T = TypeVar("_T")


async def wait_within(awaitable: Awaitable[_T], timeout: float | None) -> _T:  # noqa: ASYNC109
    """Await ``awaitable`` and raise :class:`TimeoutError` after ``timeout`` seconds (``None``: no limit).

    Use this instead of ``asyncio.wait_for`` on cancellation-sensitive paths (shutdown, ``wait_ready``,
    draining): on Python 3.11 ``wait_for`` could swallow a cancellation of the *caller* that arrived in the same
    event-loop iteration as the awaited operation's completion (CPython gh-86296, fixed in 3.12), leaving a
    cancelled task running forever. ``asyncio.timeout`` has no such race.
    """
    async with asyncio.timeout(timeout):
        return await awaitable
