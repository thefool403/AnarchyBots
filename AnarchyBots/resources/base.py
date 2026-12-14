"""Base classes of the resource namespaces (``bot.profile``, ``bot.messages`` ...).

A resource holds a reference to its client and nothing else: every behaviour lives in the sans-IO builders of
:mod:`AnarchyBots.resources._ops`; a resource method only builds a flow and asks the client to run it.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Protocol, TypeVar

if TYPE_CHECKING:
    from AnarchyBots.resources._context import ClientContext
    from AnarchyBots.resources._flow import Flow
    from AnarchyBots.storage import Storage
    from AnarchyBots.utils.clock import Clock

__all__ = ["AsyncHost", "AsyncResource", "SyncHost", "SyncResource"]

T = TypeVar("T")


class AsyncHost(Protocol):
    """What an async resource needs from its client."""

    @property
    def _ctx(self) -> ClientContext: ...

    @property
    def _clock(self) -> Clock: ...

    async def _run(self, flow: Flow[T]) -> T: ...

    async def _verified_bot_id(self) -> str: ...

    def _storage(self) -> Storage: ...


class SyncHost(Protocol):
    """What a sync resource needs from its client."""

    @property
    def _ctx(self) -> ClientContext: ...

    @property
    def _clock(self) -> Clock: ...

    def _run(self, flow: Flow[T]) -> T: ...

    def _verified_bot_id(self) -> str: ...

    def _storage(self) -> Storage: ...


class AsyncResource:
    """Base of the asynchronous namespaces."""

    __slots__ = ("_client",)

    def __init__(self, client: AsyncHost) -> None:
        self._client = client

    @property
    def _ctx(self) -> ClientContext:
        return self._client._ctx  # pyright: ignore[reportPrivateUsage]

    async def _run(self, flow: Flow[T]) -> T:
        return await self._client._run(flow)  # pyright: ignore[reportPrivateUsage]


class SyncResource:
    """Base of the synchronous namespaces."""

    __slots__ = ("_client",)

    def __init__(self, client: SyncHost) -> None:
        self._client = client

    @property
    def _ctx(self) -> ClientContext:
        return self._client._ctx  # pyright: ignore[reportPrivateUsage]

    def _run(self, flow: Flow[T]) -> T:
        return self._client._run(flow)  # pyright: ignore[reportPrivateUsage]
