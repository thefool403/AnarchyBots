"""``bot.events``: poll the event queue (bots **without** a webhook) and send a test ``ping``.

Upstream: https://api.anarchyapps.org/developers/bots#eventos. Delivery is **at-least-once**: the same
``event_id`` may be seen again after a restart or a failed handler; de-duplicate on it
(:class:`~AnarchyBots.events.EventDeduplicator`). Nothing here claims exactly-once.

* :meth:`poll` - one ``GET /events`` call (long polling with ``wait`` up to 25 s). Never call it in a
  tight loop: if a call with ``wait`` returns empty in under a second, the server is full of waiters and you
  must pause 1-2 s.
* :meth:`stream` - the complete, documented polling behaviour as an iterator: queue activation, cursor
  continuation, jittered pause after fast empty pages, back-off on 429/5xx/network, ``invalid_cursor``
  recovery, ``missed`` reporting, and a **stop** (the error is raised) on ``invalid_token`` and ``webhook_mode``
  - retrying cannot fix those, and a webhook bot must not keep polling. The cursor is persisted in the
  client's storage only after you finished a page (``EventConfig.ack="after_handle"``), so a restart loses and
  repeats nothing beyond that page.
* :meth:`test` - ``POST /events/test``: a ``ping`` to the webhook (or into the queue).
"""

from __future__ import annotations

import contextlib
from typing import TYPE_CHECKING, cast

from AnarchyBots.events.poller import EventPoller, PageSource, SyncPageSource, iter_events_sync
from AnarchyBots.resources import _ops
from AnarchyBots.resources.base import AsyncResource, SyncResource
from AnarchyBots.utils.sentinel import UNSET

if TYPE_CHECKING:
    from collections.abc import (
        AsyncGenerator,
        AsyncIterator,
        Awaitable,
        Callable,
        Iterator,
        Sequence,
    )

    from AnarchyBots.config import EventConfig
    from AnarchyBots.events.poller import MissedEvents, PollerError
    from AnarchyBots.events.types import Event, EventPage
    from AnarchyBots.models import TestDelivery

__all__ = ["AsyncEventsResource", "EventsResource"]


def _stream_config(
    base: EventConfig, wait: int | None, limit: int | None, types: Sequence[str] | None
) -> EventConfig:
    update: dict[str, object] = {}
    if wait is not None:
        update["wait"] = wait
    if limit is not None:
        update["limit"] = limit
    if types is not None:
        update["types"] = tuple(types)
    return base.model_copy(update=update) if update else base


class _AsyncPages(PageSource):
    """Adapts ``events.poll`` to the poller's page-source protocol."""

    def __init__(self, events: AsyncEventsResource) -> None:
        self._events = events

    async def fetch(
        self, after: str | None, wait: int, limit: int, types: Sequence[str]
    ) -> EventPage:
        return await self._events.poll(
            after=UNSET if after is None else after, wait=wait, limit=limit, types=types
        )


class _SyncPages(SyncPageSource):
    def __init__(self, events: EventsResource) -> None:
        self._events = events

    def fetch(self, after: str | None, wait: int, limit: int, types: Sequence[str]) -> EventPage:
        return self._events.poll(
            after=UNSET if after is None else after, wait=wait, limit=limit, types=types
        )


class AsyncEventsResource(AsyncResource):
    """Asynchronous ``bot.events``."""

    async def poll(
        self,
        *,
        after: str | int | object | None = UNSET,
        wait: int = 0,
        limit: int | None = None,
        types: Sequence[str] | str | None = None,
    ) -> EventPage:
        """One ``GET /events`` call.

        Args:
            after: The ``cursor`` of the previous page. Omitted (``UNSET``/``None``): start at the newest
                event; ``"0"``: everything kept (24 h / 1000 events). A cursor ahead of the queue raises
                ``InvalidCursorError`` - call again without ``after``.
            wait: Long-poll seconds, 0-25 (the call returns as soon as an event exists).
            limit: Events per page, 1-100 (server default 50).
            types: Only these event types (``"message"``, ``"interaction"``, ...).

        Returns:
            An :class:`~AnarchyBots.events.EventPage` (``events``, ``cursor``, ``missed``). ``missed=True``
            means events were lost between your cursor and this page.

        Raises:
            WebhookModeError: the bot has a webhook (the two modes are exclusive); stop polling.
        """
        return await self._run(
            _ops.one(
                _ops.events_poll_op(self._ctx, after=after, wait=wait, limit=limit, types=types)
            )
        )

    async def stream(
        self,
        *,
        after: str | None = None,
        wait: int | None = None,
        limit: int | None = None,
        types: Sequence[str] | None = None,
        persist_cursor: bool = True,
        on_missed: Callable[[MissedEvents], Awaitable[None] | None] | None = None,
        on_invalid_cursor: Callable[[str | None], Awaitable[None] | None] | None = None,
        on_error: Callable[[PollerError], Awaitable[None] | None] | None = None,
    ) -> AsyncIterator[Event]:
        """Yield events forever (until you stop iterating or a terminal error is raised).

        Close the generator when you break out: ``async with contextlib.aclosing(bot.events.stream()) as it``.
        Events of a page you did not finish are delivered again by the next poll (at-least-once).

        Args:
            after: ``None`` = continue from the stored cursor, else the newest event; ``"0"`` = everything kept.
            wait / limit / types: Override ``EventConfig`` for this stream.
            persist_cursor: Store the cursor in the client's storage (memory/SQLite/Redis per ``StorageConfig``).
            on_missed / on_invalid_cursor / on_error: Notifications (sync or async). ``missed`` is never silent.

        Raises:
            PollerConflictError: another poller is already active for this bot.
            InvalidTokenError / WebhookModeError: terminal; waiting cannot fix them.
        """
        host = self._client
        bot_id = await host._verified_bot_id()  # pyright: ignore[reportPrivateUsage]
        config = _stream_config(self._ctx.config.events, wait, limit, types)
        store = host._storage().cursors if persist_cursor else None  # pyright: ignore[reportPrivateUsage]
        poller = EventPoller(
            _AsyncPages(self),
            config,
            bot_id=bot_id,
            cursor_store=store,
            initial_after=after,
            clock=host._clock,  # pyright: ignore[reportPrivateUsage]
            registry=self._ctx.poller_registry,
            on_missed=on_missed,
            on_invalid_cursor=on_invalid_cursor,
            on_error=on_error,
        )
        async with contextlib.aclosing(
            cast("AsyncGenerator[Event, None]", poller.stream())
        ) as events:
            async for event in events:
                yield event

    async def test(self) -> TestDelivery:
        """``POST /events/test``: send a ``ping`` and report how the delivery went (``via``, ``ok``, ``attempts``,
        ``status``, ``reason``...). Without a webhook the ping waits in your queue (``poll(after="0")``)."""
        return await self._run(_ops.one(_ops.events_test_op(self._ctx)))


class EventsResource(SyncResource):
    """Synchronous ``bot.events`` (same semantics; iteration blocks the calling thread)."""

    def poll(
        self,
        *,
        after: str | int | object | None = UNSET,
        wait: int = 0,
        limit: int | None = None,
        types: Sequence[str] | str | None = None,
    ) -> EventPage:
        """One ``GET /events`` call (see :meth:`AsyncEventsResource.poll`)."""
        return self._run(
            _ops.one(
                _ops.events_poll_op(self._ctx, after=after, wait=wait, limit=limit, types=types)
            )
        )

    def stream(
        self,
        *,
        after: str | None = None,
        wait: int | None = None,
        limit: int | None = None,
        types: Sequence[str] | None = None,
        persist_cursor: bool = True,
        on_missed: Callable[[MissedEvents], None] | None = None,
        on_invalid_cursor: Callable[[str | None], None] | None = None,
        on_error: Callable[[PollerError], None] | None = None,
        should_stop: Callable[[], bool] | None = None,
    ) -> Iterator[Event]:
        """Blocking iterator over events (``for event in bot.events.stream(): ...``).

        Same rules as the async stream. ``should_stop`` is checked between polls (set a flag from a signal
        handler; the current long poll, up to 25 s, finishes first). Close the iterator (``break`` /
        ``.close()``) to release the single-poller guard.
        """
        host = self._client
        bot_id = host._verified_bot_id()  # pyright: ignore[reportPrivateUsage]
        config = _stream_config(self._ctx.config.events, wait, limit, types)
        store = host._storage().cursors if persist_cursor else None  # pyright: ignore[reportPrivateUsage]
        yield from iter_events_sync(
            _SyncPages(self),
            config,
            bot_id=bot_id,
            cursor_store=store,
            initial_after=after,
            clock=host._clock,  # pyright: ignore[reportPrivateUsage]
            registry=self._ctx.poller_registry,
            on_missed=on_missed,
            on_invalid_cursor=on_invalid_cursor,
            on_error=on_error,
            should_stop=should_stop,
        )

    def test(self) -> TestDelivery:
        """``POST /events/test``: send a ``ping`` and report how the delivery went."""
        return self._run(_ops.one(_ops.events_test_op(self._ctx)))
