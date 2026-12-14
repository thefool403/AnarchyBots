"""A provider-agnostic playback queue.

The SDK embeds **no music provider**. A :class:`QueueItem` carries an ``open`` callable that *your*
code supplies; it returns (or awaits to) an :class:`~AnarchyBots.live.audio.AudioSource`. Where the audio
comes from - a local folder, a licensed catalogue, a TTS engine - is entirely up to the application, and
so is holding the rights to play it (upstream terms: "Third-party bots"). Never build an item from a URL
a chat member typed; map names to items from a list you control.

* :class:`PlaybackQueue` is a bounded FIFO with ``skip``/``clear``/``remove`` and loop modes.
* :class:`PlaylistRunner` drives a :class:`~AnarchyBots.live.player.PlaybackController` (a
  :class:`~AnarchyBots.live.session.LiveRoomSession` or an :class:`~AnarchyBots.live.player.AudioPlayer`)
  through the queue and reports progress through callbacks.
"""

from __future__ import annotations

import asyncio
import inspect
import logging
import uuid
from collections import deque
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Final, Literal

from AnarchyBots.live.errors import PlaylistFullError

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    from AnarchyBots.live.audio import AudioSource
    from AnarchyBots.live.player import PlaybackController, PlaybackResult

__all__ = ["LoopMode", "PlaybackQueue", "PlaylistRunner", "QueueItem"]

_LOGGER: Final = logging.getLogger("AnarchyBots.live.playlist")

LoopMode = Literal["off", "track", "queue"]


@dataclass(frozen=True, slots=True)
class QueueItem:
    """One entry of the queue.

    Attributes:
        open: Creates the audio source when the item is about to play (called again for every repeat).
        title: Optional human-readable label (e.g. for the seat status).
        item_id: Opaque unique id (used by :meth:`PlaybackQueue.remove`).
    """

    open: Callable[[], AudioSource | Awaitable[AudioSource]] = field(repr=False)
    title: str | None = None
    item_id: str = field(default_factory=lambda: uuid.uuid4().hex)


class PlaybackQueue:
    """A bounded FIFO of :class:`QueueItem` with loop modes. Single event loop, not thread-safe."""

    def __init__(self, *, max_size: int = 100, loop: LoopMode = "off") -> None:
        if max_size < 1:
            raise ValueError("max_size must be at least 1")
        self._items: deque[QueueItem] = deque()
        self._max_size = max_size
        self._loop: LoopMode = loop
        self._changed = asyncio.Event()

    # ---------------------------------------------------------------------------------- inspection
    @property
    def loop(self) -> LoopMode:
        """``"off"``, ``"track"`` (repeat the current item) or ``"queue"`` (cycle the whole queue)."""
        return self._loop

    @loop.setter
    def loop(self, mode: LoopMode) -> None:
        if mode not in ("off", "track", "queue"):
            raise ValueError(f"unknown loop mode {mode!r}")
        self._loop = mode

    @property
    def max_size(self) -> int:
        """Maximum number of waiting items."""
        return self._max_size

    @property
    def items(self) -> tuple[QueueItem, ...]:
        """The waiting items, next one first."""
        return tuple(self._items)

    def __len__(self) -> int:
        return len(self._items)

    # ------------------------------------------------------------------------------------ mutation
    def enqueue(self, item: QueueItem) -> int:
        """Append ``item``; returns its 1-based position. Raises :class:`PlaylistFullError` when full."""
        if len(self._items) >= self._max_size:
            raise PlaylistFullError(f"The playback queue is full ({self._max_size} items)")
        self._items.append(item)
        self._changed.set()
        return len(self._items)

    def remove(self, item_id: str) -> bool:
        """Remove a waiting item by id; returns whether it was there."""
        for existing in self._items:
            if existing.item_id == item_id:
                self._items.remove(existing)
                return True
        return False

    def clear(self) -> int:
        """Drop every waiting item; returns how many were dropped."""
        count = len(self._items)
        self._items.clear()
        return count

    def pop_next(self) -> QueueItem | None:
        """Take the next item (``None`` if empty)."""
        return self._items.popleft() if self._items else None

    def requeue_after(self, item: QueueItem, *, completed: bool, failed: bool = False) -> None:
        """Called by the runner after ``item`` ended, according to the loop mode.

        ``track`` repeats an item only if it played to its end (a skip moves on, a failure never
        repeats); ``queue`` cycles every item that did not fail (a skipped one goes to the back).
        """
        if failed:
            return
        if self._loop == "track" and completed:
            self._items.appendleft(item)
        elif self._loop == "queue" and len(self._items) < self._max_size:
            self._items.append(item)

    async def wait_for_item(self) -> QueueItem:
        """Wait until an item is available and take it."""
        while True:
            item = self.pop_next()
            if item is not None:
                return item
            self._changed.clear()
            await self._changed.wait()

    def wake(self) -> None:
        """Wake a runner waiting in :meth:`wait_for_item` (used when stopping)."""
        self._changed.set()


class PlaylistRunner:
    """Plays a :class:`PlaybackQueue` one item after the other through a controller.

    Args:
        queue: The queue to drain.
        controller: Anything with ``play(source)`` and ``stop_playback()``.
        on_start: ``callback(item)`` when an item starts.
        on_end: ``callback(item, result)`` when it ends (completed, skipped, or failed).
        on_empty: ``callback()`` when the queue ran dry and nothing is playing.
        on_error: ``callback(item, exc)`` when opening or playing an item failed.

    Callbacks may be plain functions or coroutine functions; their errors are logged, never raised into
    the runner.
    """

    def __init__(
        self,
        queue: PlaybackQueue,
        controller: PlaybackController,
        *,
        on_start: Callable[[QueueItem], object] | None = None,
        on_end: Callable[[QueueItem, PlaybackResult], object] | None = None,
        on_empty: Callable[[], object] | None = None,
        on_error: Callable[[QueueItem, BaseException], object] | None = None,
    ) -> None:
        self._queue = queue
        self._controller = controller
        self._on_start = on_start
        self._on_end = on_end
        self._on_empty = on_empty
        self._on_error = on_error
        self._task: asyncio.Task[None] | None = None
        self._current: QueueItem | None = None
        self._stopping = False

    @property
    def current(self) -> QueueItem | None:
        """The item being played right now."""
        return self._current

    @property
    def running(self) -> bool:
        """Whether the runner loop is active."""
        return self._task is not None and not self._task.done()

    def start(self) -> None:
        """Start the runner loop (idempotent)."""
        if self.running:
            return
        self._stopping = False
        self._task = asyncio.create_task(self._run(), name="anarchy-live-playlist")

    async def skip(self) -> None:
        """Skip the current item (the runner moves on to the next one)."""
        await self._controller.stop_playback()

    async def clear(self, *, stop_current: bool = False) -> int:
        """Empty the queue (and optionally stop what is playing); returns how many items were dropped."""
        dropped = self._queue.clear()
        if stop_current:
            await self._controller.stop_playback()
        return dropped

    async def stop(self) -> None:
        """Stop the runner and the current playback. Idempotent, cancellation-safe."""
        self._stopping = True
        task, self._task = self._task, None
        if task is not None:
            task.cancel()
            self._queue.wake()
            try:
                await task
            except asyncio.CancelledError:
                current = asyncio.current_task()
                if current is not None and current.cancelling():
                    raise
        await self._controller.stop_playback()

    async def _call(self, callback: Callable[..., object] | None, *args: object) -> None:
        if callback is None:
            return
        try:
            result = callback(*args)
            if inspect.isawaitable(result):
                await result
        except Exception:
            _LOGGER.warning("playlist callback failed", exc_info=True)

    async def _run(self) -> None:
        announced_empty = False
        while not self._stopping:
            if not len(self._queue) and not announced_empty:
                announced_empty = True
                await self._call(self._on_empty)
            item = await self._queue.wait_for_item()
            announced_empty = False
            self._current = item
            completed = False
            failed = False
            try:
                opened = item.open()
                source = await opened if inspect.isawaitable(opened) else opened
                playback = await self._controller.play(source)
                await self._call(self._on_start, item)
                result = await playback.wait()
                completed = result.completed
                if result.error is not None:
                    failed = True
                    await self._call(self._on_error, item, result.error)
                await self._call(self._on_end, item, result)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                failed = True
                _LOGGER.warning("playlist item failed: %s", type(exc).__name__, exc_info=True)
                await self._call(self._on_error, item, exc)
            finally:
                self._current = None
            self._queue.requeue_after(item, completed=completed, failed=failed)
            await asyncio.sleep(0)
