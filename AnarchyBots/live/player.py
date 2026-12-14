"""Cancellation-safe audio playback onto an :class:`~AnarchyBots.live.audio.AudioSink`.

One :class:`AudioPlayer` drives one sink (one published track). ``play()`` replaces whatever is
playing; ``pause()``/``resume()`` gate the frame pump and flush the sink's buffer so silence is
immediate; ``stop()`` cancels the pump and always closes the source and clears the sink.

Real-time pacing: sinks with back-pressure (``sink.paced`` - the LiveKit source) pace the pump
themselves; for other sinks the player sleeps one frame duration per frame on the injected clock.
Nothing here ever reads a network resource: sources are supplied by the caller.
"""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass
from enum import StrEnum
from typing import TYPE_CHECKING, Final, Protocol

from AnarchyBots.live.errors import AudioFormatError, AudioOutputError
from AnarchyBots.utils.clock import Clock, SystemClock

if TYPE_CHECKING:
    from collections.abc import Callable

    from AnarchyBots.live.audio import AudioSink, AudioSource

__all__ = [
    "AudioPlayer",
    "Playback",
    "PlaybackController",
    "PlaybackResult",
    "PlaybackState",
]

_LOGGER: Final = logging.getLogger("AnarchyBots.live.player")


class PlaybackState(StrEnum):
    """State of an :class:`AudioPlayer`."""

    IDLE = "idle"
    PLAYING = "playing"
    PAUSED = "paused"


@dataclass(frozen=True, slots=True)
class PlaybackResult:
    """How a playback ended.

    ``completed`` is ``True`` only when the source was played to its end; ``stopped`` when
    ``stop()``/``play()`` interrupted it; ``error`` is set when it failed (the player itself stays usable,
    except after an :class:`~AnarchyBots.live.errors.AudioOutputError`, which means the track must be
    re-published).
    """

    completed: bool
    stopped: bool = False
    error: BaseException | None = None
    frames: int = 0


class Playback:
    """Handle of one ``play()`` call."""

    __slots__ = ("_future",)

    def __init__(self, future: asyncio.Future[PlaybackResult]) -> None:
        self._future = future

    @property
    def done(self) -> bool:
        """Whether the playback has ended."""
        return self._future.done()

    @property
    def result(self) -> PlaybackResult | None:
        """The final result once :attr:`done`."""
        return self._future.result() if self._future.done() else None

    async def wait(self) -> PlaybackResult:
        """Wait for the end of this playback (cancelling the waiter does not stop the playback)."""
        return await asyncio.shield(self._future)

    def add_done_callback(self, callback: Callable[[PlaybackResult], None]) -> None:
        """Call ``callback(result)`` on the event loop when the playback ends."""
        self._future.add_done_callback(lambda fut: callback(fut.result()))


class PlaybackController(Protocol):
    """What a playlist runner needs: start a source and stop the current one."""

    async def play(self, source: AudioSource) -> Playback:
        """Start playing ``source`` (replacing the current one)."""
        ...

    async def stop_playback(self) -> None:
        """Stop the current playback (idempotent)."""
        ...


class AudioPlayer:
    """Pumps :class:`AudioFrame` s from a source into a sink, with pause/resume and clean cancellation."""

    def __init__(
        self,
        sink: AudioSink,
        *,
        clock: Clock | None = None,
        logger: logging.Logger | None = None,
    ) -> None:
        self._sink = sink
        self._clock: Clock = clock or SystemClock()
        self._log = logger or _LOGGER
        self._task: asyncio.Task[None] | None = None
        self._future: asyncio.Future[PlaybackResult] | None = None
        self._source: AudioSource | None = None
        self._gate = asyncio.Event()
        self._gate.set()
        self._state = PlaybackState.IDLE
        self._lock = asyncio.Lock()
        self._closed = False

    # ------------------------------------------------------------------------------- inspection
    @property
    def state(self) -> PlaybackState:
        """Whether the player is idle, playing or paused."""
        return self._state

    @property
    def current(self) -> AudioSource | None:
        """The source being played, if any."""
        return self._source

    # ----------------------------------------------------------------------------------- control
    async def play(self, source: AudioSource) -> Playback:
        """Play ``source``, first stopping whatever is playing.

        Raises:
            AudioFormatError: the source's rate/channels differ from the published track (the source is
                closed before raising).
        """
        async with self._lock:
            if self._closed:
                await source.aclose()
                raise AudioOutputError("The audio player is closed")
            if (source.sample_rate, source.channels) != (
                self._sink.sample_rate,
                self._sink.channels,
            ):
                found = (source.sample_rate, source.channels)
                expected = (self._sink.sample_rate, self._sink.channels)
                await source.aclose()
                raise AudioFormatError(
                    f"Audio source is {found[0]} Hz / {found[1]} ch but the published track is "
                    f"{expected[0]} Hz / {expected[1]} ch"
                )
            await self._stop_locked()
            loop = asyncio.get_running_loop()
            future: asyncio.Future[PlaybackResult] = loop.create_future()
            self._source = source
            self._future = future
            self._gate.set()
            self._state = PlaybackState.PLAYING
            self._task = asyncio.create_task(
                self._pump(source, future), name="anarchy-live-playback"
            )
            return Playback(future)

    def pause(self) -> None:
        """Pause: stop pulling frames and flush the sink so silence is immediate."""
        if self._state is PlaybackState.PLAYING:
            self._gate.clear()
            self._state = PlaybackState.PAUSED
            self._sink.clear_queue()

    def resume(self) -> None:
        """Resume after :meth:`pause`."""
        if self._state is PlaybackState.PAUSED:
            self._state = PlaybackState.PLAYING
            self._gate.set()

    async def stop(self) -> None:
        """Stop the current playback; the source is closed and the sink flushed. Idempotent."""
        async with self._lock:
            await self._stop_locked()

    stop_playback = stop

    async def aclose(self) -> None:
        """Stop playing and refuse further ``play()`` calls."""
        async with self._lock:
            self._closed = True
            await self._stop_locked()

    # ----------------------------------------------------------------------------------- internals
    async def _stop_locked(self) -> None:
        task, self._task = self._task, None
        future, self._future = self._future, None
        source = self._source
        if task is None:
            return
        task.cancel()
        outer_cancelled = False
        try:
            await task
        except asyncio.CancelledError:
            current = asyncio.current_task()
            outer_cancelled = current is not None and current.cancelling() > 0
        except Exception:  # pragma: no cover - _pump never raises
            self._log.exception("playback task failed while stopping")
        if future is not None and not future.done():
            # The task was cancelled before its first step, so _pump's cleanup never ran: do it here
            # (otherwise ``Playback.wait()`` would hang forever and the source would leak).
            if source is not None:
                try:
                    await source.aclose()
                except Exception:
                    self._log.warning("closing the audio source failed", exc_info=True)
            self._sink.clear_queue()
            if self._source is source:
                self._source = None
                self._state = PlaybackState.IDLE
                self._gate.set()
            future.set_result(PlaybackResult(completed=False, stopped=True))
        if outer_cancelled:
            raise asyncio.CancelledError

    async def _pump(self, source: AudioSource, future: asyncio.Future[PlaybackResult]) -> None:
        frames = 0
        completed = False
        error: BaseException | None = None
        cancelled = False
        try:
            while True:
                await self._gate.wait()
                frame = await source.read_frame()
                if frame is None:
                    completed = True
                    break
                await self._gate.wait()
                await self._sink.capture_frame(frame)
                frames += 1
                if not self._sink.paced:
                    await self._clock.sleep(frame.duration)
            await self._sink.wait_for_playout()
        except asyncio.CancelledError:
            cancelled = True
            raise
        except Exception as exc:
            error = exc
            self._log.warning("audio playback failed: %s", type(exc).__name__, exc_info=True)
        finally:
            try:
                await source.aclose()
            except Exception:
                self._log.warning("closing the audio source failed", exc_info=True)
            if not completed:
                self._sink.clear_queue()
            if self._source is source:
                self._source = None
                self._state = PlaybackState.IDLE
                self._gate.set()
            if not future.done():
                future.set_result(
                    PlaybackResult(
                        completed=completed and error is None,
                        stopped=cancelled,
                        error=error,
                        frames=frames,
                    )
                )
