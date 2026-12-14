"""One bot in one live room: the state machine, the grant, the RTC connection and the audio output.

Flow (see :mod:`AnarchyBots.live.state` for the diagram)::

    join():  JOINING   POST /live-rooms/:id/join          -> single-use 60 s grant
             CONNECTING   adapter.connect(grant)            -> joins UNABLE to publish, no subscriptions
             WAITING_READY  wait for the documented ``room.ready`` event (fed through handle_event)
             READY        adapter.publish_audio()           -> only now is a track created
             PLAYING <-> READY   play(source) / playback ends

Guarantees:

* **Nothing is published before** ``room.ready``. A ``room.ready`` that arrives before the connection
  attempt started (a stale event from a previous session) is ignored, and so is any ready/kicked/end event
  older than the current attempt (:attr:`stale_event_tolerance`).
* **Grants are single-use and never reused**: every (re)connection asks the API for a fresh one.
* **A host removal is respected.** ``room.kicked`` (or a ``room_kicked`` answer to a join) enters
  ``KICKED`` and starts the cooldown (``retryAfter`` of the event, default 30 min); ``join()``/``rejoin()``
  raise :class:`RejoinCooldownError` until it elapses and nothing reconnects automatically meanwhile.
* **Connection loss reconnects** with exponential back-off, bounded attempts and a fresh grant each
  time, then ends in ``FAILED`` (playback is not resumed automatically; listen for the ``PLAYING/READY``
  transitions or use :meth:`add_state_listener`).
* **A kick/end/leave interrupts any in-flight join or reconnect** (epoch counter), so the newest fact wins.
* Lifecycle operations are serialised by one lock; ``leave()``/``aclose()`` are idempotent and shielded
  from cancellation so the RTC connection and the server-side membership are always released; no task
  outlives ``aclose()``.
* No chat content or user identifiers are stored; grants are never logged.

Everything is per session: no module-level mutable state, so any number of sessions (of any number of
bots) run independently.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from functools import partial
from typing import TYPE_CHECKING, Final, Self

from AnarchyBots.config import LiveConfig
from AnarchyBots.constants import Limits
from AnarchyBots.events.types import (
    RoomEndEvent,
    RoomJoinEvent,
    RoomKickedEvent,
    RoomLeaveEvent,
    RoomReadyEvent,
    RoomSpeakerEvent,
)
from AnarchyBots.exceptions import (
    APIError,
    LiveRoomError,
    NetworkError,
    RateLimitError,
    RequestTimeoutError,
    RoomKickedError,
    RoomNotFoundError,
    ServerError,
)
from AnarchyBots.live.errors import (
    AudioOutputError,
    GrantExpiredError,
    RejoinCooldownError,
    RoomInterruptedError,
    RoomNotReadyError,
    RoomReadyTimeoutError,
    RoomSessionClosedError,
    RtcConnectionError,
)
from AnarchyBots.live.grants import GrantLease
from AnarchyBots.live.player import AudioPlayer, Playback, PlaybackResult, PlaybackState
from AnarchyBots.live.state import (
    ACTIVE_STATES,
    CONNECTED_STATES,
    JOINABLE_STATES,
    RoomState,
    RoomStateMachine,
    Transition,
)
from AnarchyBots.utils.clock import Clock, SystemClock
from AnarchyBots.utils.ids import normalize_numeric_id

if TYPE_CHECKING:
    import os
    from collections.abc import Callable

    from AnarchyBots.events.types import Event
    from AnarchyBots.live.adapter import AdapterFactory, LiveAPI, RtcAdapter
    from AnarchyBots.live.audio import AudioSink, AudioSource, LocalFileSource
    from AnarchyBots.observability.metrics import MetricsRecorder

__all__ = ["LiveRoomSession"]

_LOGGER: Final = logging.getLogger("AnarchyBots.live.session")
_MAX_COOLDOWN_S: Final = 7 * 24 * 3600.0

#: Failures worth another reconnect attempt (everything else - bad credentials, forbidden, missing
#: optional dependency ... - fails the session immediately).
_RETRYABLE: Final = (
    NetworkError,
    RequestTimeoutError,
    ServerError,
    RateLimitError,
    RtcConnectionError,
    RoomReadyTimeoutError,
    GrantExpiredError,
    AudioOutputError,
)


class LiveRoomSession:
    """The lifecycle of a community bot inside one live room.

    Args:
        bot_id: The verified bot id (events for other bots are ignored).
        thread_id: The room (chat) id, a string of digits.
        api: ``client.live`` (or any :class:`~AnarchyBots.live.adapter.LiveAPI`).
        adapter_factory: Creates a **new** RTC adapter per connection attempt, e.g. ``LiveKitAdapter``.
        config: Live settings (defaults to :class:`~AnarchyBots.config.LiveConfig`).
        clock: Injected clock (monotonic for deadlines/cooldowns, ``time`` for event staleness).
        reconnect_attempts / reconnect_base_delay / reconnect_max_delay: Bounded exponential
            back-off for automatic reconnection after a lost connection.
        publish_attempts / publish_retry_delay: How often ``publish_audio`` is retried (Anarchy
            enables publishing a few seconds after ``room.ready``).
        connect_timeout: Seconds for ``adapter.connect`` (default: ``config.ready_timeout``).
        leave_on_terminal: Call ``POST .../leave`` (best effort) after a kick/end so the server-side
            slot is released.
        stale_event_tolerance: Events older than the current attempt by more than this many seconds
            are ignored (protects a fresh session from delayed duplicates of an old kick/end).
        metrics: Optional recorder; every state transition is counted.
    """

    def __init__(
        self,
        bot_id: str,
        thread_id: str | int,
        api: LiveAPI,
        adapter_factory: AdapterFactory,
        config: LiveConfig | None = None,
        *,
        clock: Clock | None = None,
        logger: logging.Logger | None = None,
        reconnect_attempts: int = 3,
        reconnect_base_delay: float = 1.0,
        reconnect_max_delay: float = 15.0,
        publish_attempts: int = 5,
        publish_retry_delay: float = 0.5,
        connect_timeout: float | None = None,
        leave_on_terminal: bool = True,
        stale_event_tolerance: float = 30.0,
        metrics: MetricsRecorder | None = None,
    ) -> None:
        self._bot_id = bot_id
        self._thread_id = normalize_numeric_id(thread_id, name="thread_id")
        self._api = api
        self._adapter_factory = adapter_factory
        self._config = config or LiveConfig()
        self._clock: Clock = clock or SystemClock()
        self._log = logger or _LOGGER
        self._reconnect_attempts = max(0, reconnect_attempts)
        self._reconnect_base_delay = max(0.0, reconnect_base_delay)
        self._reconnect_max_delay = max(0.0, reconnect_max_delay)
        self._publish_attempts = max(1, publish_attempts)
        self._publish_retry_delay = max(0.0, publish_retry_delay)
        self._connect_timeout = connect_timeout or self._config.ready_timeout
        self._leave_on_terminal = leave_on_terminal
        self._stale_tolerance = stale_event_tolerance

        self._machine = RoomStateMachine(clock=self._clock)
        if metrics is not None:
            from AnarchyBots.observability.recorders import record_live_transition

            self._machine.add_listener(
                lambda t: record_live_transition(metrics, t.old.value, t.new.value)
            )
        self._op_lock = asyncio.Lock()
        self._ready = asyncio.Event()
        self._epoch = 0
        self._adapter: RtcAdapter | None = None
        self._sink: AudioSink | None = None
        self._player: AudioPlayer | None = None
        self._lost_adapter: RtcAdapter | None = None
        self._loop: asyncio.AbstractEventLoop | None = None
        self._kicked_until: float | None = None
        self._attempt_wall_start: float = float("-inf")  # wall clock when the current attempt began
        self._reconnect_task: asyncio.Task[None] | None = None
        self._release_tasks: set[asyncio.Task[None]] = set()
        self._leave_task: asyncio.Task[None] | None = None
        self._closed = False
        self._room_listeners: list[Callable[[Event], None]] = []

    # --------------------------------------------------------------------------------- inspection
    @property
    def bot_id(self) -> str:
        """The bot this session belongs to."""
        return self._bot_id

    @property
    def thread_id(self) -> str:
        """The room id."""
        return self._thread_id

    @property
    def state(self) -> RoomState:
        """The current :class:`RoomState`."""
        return self._machine.state

    @property
    def is_active(self) -> bool:
        """Whether the bot is (or is becoming) a member of the room (counts toward the room cap)."""
        return self._machine.state in ACTIVE_STATES

    @property
    def closed(self) -> bool:
        """Whether :meth:`aclose` was called."""
        return self._closed

    @property
    def player(self) -> AudioPlayer | None:
        """The audio player (exists from ``READY`` until the connection is torn down)."""
        return self._player

    @property
    def history(self) -> tuple[Transition, ...]:
        """The most recent state transitions."""
        return self._machine.history

    @property
    def rejoin_available_in(self) -> float:
        """Seconds left of the post-kick cooldown (``0`` when rejoining is allowed)."""
        return self._cooldown_remaining()

    def add_state_listener(self, listener: Callable[[Transition], None]) -> Callable[[], None]:
        """Call ``listener(transition)`` on every state change; returns an unsubscribe function."""
        return self._machine.add_listener(listener)

    def add_room_event_listener(self, listener: Callable[[Event], None]) -> Callable[[], None]:
        """Call ``listener(event)`` for the room's ``join``/``leave``/``speaker``/``ready``/``kicked``/
        ``end`` events; returns an unsubscribe function. Only the *event* is passed: the session keeps
        no roster of people."""
        self._room_listeners.append(listener)

        def remove() -> None:
            if listener in self._room_listeners:
                self._room_listeners.remove(listener)

        return remove

    def file_source(
        self,
        path: str | os.PathLike[str],
        *,
        base_dir: str | os.PathLike[str] | None = None,
        max_seconds: float | None = None,
    ) -> LocalFileSource:
        """A safe local-file source in this session's track format (see :class:`LocalFileSource`)."""
        from AnarchyBots.live.audio import LocalFileSource

        return LocalFileSource(
            path,
            sample_rate=self._config.sample_rate,
            channels=self._config.channels,
            frame_ms=self._config.frame_ms,
            base_dir=base_dir,
            ffmpeg_path=self._config.ffmpeg_path,
            max_seconds=max_seconds,
        )

    # -------------------------------------------------------------------------------- lifecycle
    async def join(self) -> None:
        """Join the room and bring the audio output up (``READY``).

        Raises:
            RejoinCooldownError: the host removed the bot and the cooldown has not elapsed.
            RoomInterruptedError: a kick/end/leave happened while joining.
            RoomReadyTimeoutError: ``room.ready`` did not arrive in time.
            RoomSessionClosedError / LiveRoomError / APIError: as documented per case.
        """
        self._ensure_open()
        if self._reconnect_task is not None and not self._reconnect_task.done():
            raise LiveRoomError("A reconnect is in progress")
        async with self._op_lock:
            self._ensure_open()
            state = self.state
            if state not in JOINABLE_STATES:
                raise LiveRoomError(f"Cannot join while the session is {state.value}")
            self._check_cooldown()
            self._kicked_until = None
            await self._establish(reason="join")

    async def rejoin(self) -> None:
        """Join again after ``KICKED``/``ENDED``/``FAILED`` (refused while the kick cooldown runs)."""
        if self.state not in (RoomState.KICKED, RoomState.ENDED, RoomState.FAILED):
            raise LiveRoomError(f"Nothing to rejoin: the session is {self.state.value}")
        await self.join()

    async def leave(self) -> None:
        """Leave the room: stop audio, disconnect, ``POST .../leave``. Idempotent and shielded from
        cancellation; API errors while leaving are logged, never raised."""
        task = self._leave_task
        if task is None or task.done():
            task = asyncio.ensure_future(self._leave_impl())
            task.add_done_callback(self._log_task_failure)
            self._leave_task = task
        await asyncio.shield(task)

    async def aclose(self) -> None:
        """Leave and release everything; no background task survives. Idempotent."""
        self._closed = True
        await self.leave()  # also cancels a reconnect in flight and drains every resource release
        self._room_listeners.clear()

    async def __aenter__(self) -> Self:
        await self.join()
        return self

    async def __aexit__(self, *exc_info: object) -> None:
        await self.aclose()

    # ------------------------------------------------------------------------------------ audio
    async def play(self, source: AudioSource) -> Playback:
        """Play ``source`` (replacing any current playback). Only valid once ``READY``.

        Raises:
            RoomNotReadyError: not joined / ``room.ready`` not received yet.
            AudioFormatError: the source does not match the track format (it is closed).
        """
        self._ensure_open()
        player = self._player
        if self.state not in (RoomState.READY, RoomState.PLAYING) or player is None:
            await source.aclose()
            raise RoomNotReadyError(
                f"Audio can only be played once the room is READY (state: {self.state.value})"
            )
        playback = await player.play(source)
        if self.state is RoomState.READY:
            self._machine.transition(RoomState.PLAYING, reason="play")
        playback.add_done_callback(self._on_playback_done)
        return playback

    async def stop_playback(self) -> None:
        """Stop the current playback (the room stays joined)."""
        if self._player is not None:
            await self._player.stop()

    def pause(self) -> None:
        """Pause playback (silence is immediate)."""
        self._require_player().pause()

    def resume(self) -> None:
        """Resume paused playback."""
        self._require_player().resume()

    def _require_player(self) -> AudioPlayer:
        if self._player is None or self.state not in (RoomState.READY, RoomState.PLAYING):
            raise RoomNotReadyError(f"No audio output (state: {self.state.value})")
        return self._player

    def _on_playback_done(self, result: PlaybackResult) -> None:
        player = self._player
        if (
            self._machine.state is RoomState.PLAYING
            and player is not None
            and player.state is PlaybackState.IDLE
        ):
            self._machine.transition(RoomState.READY, reason="playback finished")
        if isinstance(result.error, AudioOutputError) and self._adapter is not None:
            self._handle_connection_lost(self._adapter, "audio_output_invalid")

    # ----------------------------------------------------------------------------------- events
    async def handle_event(self, event: Event) -> bool:
        """Feed a dispatcher event; returns whether it concerned this session.

        Consumes ``room.ready`` (authorises publishing), ``room.kicked``, ``room.end`` and passes
        ``room.join``/``room.leave``/``room.speaker`` to the room-event listeners. Events for other
        threads or other bots are ignored (isolation), as are stale ready/kicked/end events.
        """
        if self._closed or getattr(event, "thread_id", None) != self._thread_id:
            return False
        if event.bot_id and event.bot_id != self._bot_id:
            return False
        handled = False
        if isinstance(event, RoomReadyEvent):
            handled = self._on_ready(event)
        elif isinstance(event, RoomKickedEvent):
            handled = await self._on_kicked(event)
        elif isinstance(event, RoomEndEvent):
            handled = await self._on_end(event)
        elif isinstance(event, RoomJoinEvent | RoomLeaveEvent | RoomSpeakerEvent):
            self._notify_room_listeners(event)
            handled = True
        return handled

    def _is_stale(self, event: Event) -> bool:
        return event.event_time.timestamp() < self._attempt_wall_start - self._stale_tolerance

    def _on_ready(self, event: RoomReadyEvent) -> bool:
        # Only meaningful while connecting/waiting: Anarchy cannot enable publishing before the bot
        # connected, so a ready seen in JOINING (or later, or stale) belongs to something else.
        if self.state not in (RoomState.CONNECTING, RoomState.WAITING_READY) or self._is_stale(
            event
        ):
            return False
        self._ready.set()
        self._notify_room_listeners(event)
        return True

    async def _on_kicked(self, event: RoomKickedEvent) -> bool:
        if self.state in (RoomState.DISCONNECTED, RoomState.LEAVING) or self._is_stale(event):
            return False
        cooldown = float(Limits.KICK_COOLDOWN_S if event.retry_after is None else event.retry_after)
        cooldown = min(max(cooldown, 0.0), _MAX_COOLDOWN_S)
        self._notify_room_listeners(event)
        await self._terminate(RoomState.KICKED, cooldown=cooldown, reason="room.kicked")
        return True

    async def _on_end(self, event: RoomEndEvent) -> bool:
        if self.state in (RoomState.DISCONNECTED, RoomState.LEAVING) or self._is_stale(event):
            return False
        self._notify_room_listeners(event)
        await self._terminate(RoomState.ENDED, cooldown=None, reason="room.end")
        return True

    def _notify_room_listeners(self, event: Event) -> None:
        for listener in tuple(self._room_listeners):
            try:
                listener(event)
            except Exception:
                self._log.warning("room-event listener failed", exc_info=True)

    # ------------------------------------------------------------------------------- internals
    def _ensure_open(self) -> None:
        if self._closed:
            raise RoomSessionClosedError("The live-room session is closed")

    def _cooldown_remaining(self) -> float:
        if self._kicked_until is None:
            return 0.0
        return max(0.0, self._kicked_until - self._clock.monotonic())

    def _extend_cooldown(self, seconds: float) -> None:
        """Start (or extend) the removal cooldown. It can only grow: a duplicate, replayed or spoofed
        ``room.kicked`` carrying a smaller ``retryAfter`` must never shorten an active cooldown."""
        until = self._clock.monotonic() + seconds
        if self._kicked_until is None or until > self._kicked_until:
            self._kicked_until = until

    def _check_cooldown(self) -> None:
        remaining = self._cooldown_remaining()
        if remaining > 0:
            raise RejoinCooldownError(self._thread_id, remaining)

    def _bump_epoch(self) -> int:
        self._epoch += 1
        return self._epoch

    def _check_epoch(self, epoch: int) -> None:
        if self._epoch != epoch:
            raise RoomInterruptedError(f"The join was interrupted (room state: {self.state.value})")

    async def _establish(self, *, reason: str, enter_joining: bool = True) -> None:
        """Run JOINING -> ... -> READY. Caller holds ``_op_lock``.

        ``enter_joining=False`` means the state machine is already in ``JOINING`` (a lost connection
        moves it there synchronously, so nobody observes ``READY`` without an audio output).
        """
        epoch = self._bump_epoch()
        self._loop = asyncio.get_running_loop()
        self._attempt_wall_start = self._clock.time()
        self._lost_adapter = None
        self._ready.clear()
        if enter_joining:
            self._machine.transition(RoomState.JOINING, reason=reason)
        joined = False
        try:
            # Fail fast (e.g. livekit not installed) BEFORE a grant/room slot is requested.
            adapter = self._adapter_factory()
            grant = await self._api.join(self._thread_id)
            joined = True
            self._check_epoch(epoch)
            lease = GrantLease.issue(
                grant, clock=self._clock, margin=self._config.grant_safety_margin
            )
            self._machine.transition(RoomState.CONNECTING)
            self._adapter = adapter
            adapter.set_disconnect_callback(partial(self._on_adapter_lost, adapter))
            await self._connect(adapter, lease)
            self._check_epoch(epoch)
            self._machine.transition(RoomState.WAITING_READY)
            await self._wait_ready(adapter, epoch)
            await self._start_publishing(adapter, epoch)  # only now: room.ready was received
            self._raise_if_lost(adapter, "while joining")
            self._machine.transition(RoomState.READY, reason="room.ready")  # READY => output exists
        except RoomInterruptedError:
            raise
        except asyncio.CancelledError:
            await asyncio.shield(self._abort(joined=joined, final=RoomState.DISCONNECTED))
            raise
        except RoomKickedError as exc:
            self._extend_cooldown(min(exc.cooldown_seconds, _MAX_COOLDOWN_S))
            await self._abort(joined=False, final=RoomState.KICKED)
            raise
        except RoomNotFoundError:
            await self._abort(joined=False, final=RoomState.ENDED)
            raise
        except Exception:
            await self._abort(joined=joined, final=RoomState.FAILED)
            raise

    async def _connect(self, adapter: RtcAdapter, lease: GrantLease) -> None:
        grant = lease.take(self._clock)
        scope = asyncio.timeout(self._connect_timeout)
        try:
            async with scope:
                await adapter.connect(grant)
        except TimeoutError as exc:
            if scope.expired():
                raise RtcConnectionError(
                    f"Connecting to the room timed out after {self._connect_timeout:.0f} s"
                ) from exc
            raise

    async def _wait_ready(self, adapter: RtcAdapter, epoch: int) -> None:
        try:
            async with asyncio.timeout(self._config.ready_timeout):
                await self._ready.wait()
        except TimeoutError as exc:  # the deadline: Event.wait() raises nothing else
            raise RoomReadyTimeoutError(
                f"room.ready was not received within {self._config.ready_timeout:.0f} s"
            ) from exc
        self._check_epoch(epoch)
        self._raise_if_lost(adapter, "while waiting for room.ready")

    async def _start_publishing(self, adapter: RtcAdapter, epoch: int) -> None:
        last: LiveRoomError | None = None
        for attempt in range(1, self._publish_attempts + 1):
            self._check_epoch(epoch)
            self._raise_if_lost(adapter, "before publishing")
            try:
                sink = await adapter.publish_audio(
                    sample_rate=self._config.sample_rate, channels=self._config.channels
                )
            except LiveRoomError as exc:
                last = exc
                if attempt < self._publish_attempts:
                    await self._clock.sleep(self._publish_retry_delay)
                continue
            self._check_epoch(epoch)
            self._sink = sink
            self._player = AudioPlayer(sink, clock=self._clock, logger=self._log)
            return
        raise RtcConnectionError(
            f"Publishing the audio track was refused {self._publish_attempts} times"
        ) from last

    def _raise_if_lost(self, adapter: RtcAdapter, when: str) -> None:
        if self._lost_adapter is adapter:
            raise RtcConnectionError(f"The RTC connection was lost {when}")

    async def _abort(self, *, joined: bool, final: RoomState) -> None:
        """Failure path of :meth:`_establish`: free everything and settle in ``final``.

        If a kick/end/leave already moved the state out of the active set, that newer fact is kept and
        the party that moved it has already released the server-side membership.
        """
        was_active = self.state in ACTIVE_STATES and self.state is not RoomState.LEAVING
        if was_active:
            if final is RoomState.DISCONNECTED:
                self._machine.transition(RoomState.LEAVING, reason="join cancelled")
                self._machine.transition(RoomState.DISCONNECTED, reason="join cancelled")
            elif self._machine.can_transition(final):
                self._machine.transition(final, reason="join failed")
        await self._teardown_connection()
        if was_active and joined and self._leave_on_terminal:
            await self._best_effort_leave()

    async def _terminate(
        self, new_state: RoomState, *, cooldown: float | None, reason: str
    ) -> None:
        """Handle a server-side removal (kick) or the end of the room."""
        was_member = self.state in ACTIVE_STATES
        self._bump_epoch()
        if cooldown is not None:
            self._extend_cooldown(cooldown)
        if self._machine.can_transition(new_state):
            self._machine.transition(new_state, reason=reason)
        self._ready.set()  # wake an in-flight join; it will see the epoch change
        await self._cancel_reconnect()
        await self._teardown_connection()
        if was_member and self._leave_on_terminal:
            await self._best_effort_leave()

    async def _teardown_connection(self) -> None:
        """Stop audio and close the RTC connection. Idempotent; individual failures are logged.

        The resources are detached synchronously and released by a task of their own, so a caller that is
        cancelled half-way (a kick cancelling a reconnect, a shutdown ...) can never leave the RTC
        connection open: the release still runs to completion (see :meth:`_drain_releases`).
        """
        adapter, self._adapter = self._adapter, None
        player, self._player = self._player, None
        self._sink = None
        if adapter is None and player is None:
            return
        task = asyncio.ensure_future(self._release(adapter, player))
        self._release_tasks.add(task)
        task.add_done_callback(self._release_tasks.discard)
        await asyncio.shield(task)

    async def _release(self, adapter: RtcAdapter | None, player: AudioPlayer | None) -> None:
        if player is not None:
            try:
                await player.aclose()
            except Exception:
                self._log.warning("stopping playback failed", exc_info=True)
        if adapter is not None:
            adapter.set_disconnect_callback(None)
            for step in (adapter.unpublish, adapter.disconnect):
                try:
                    await step()
                except Exception:
                    self._log.warning("RTC cleanup step failed", exc_info=True)

    async def _drain_releases(self) -> None:
        """Wait for every in-flight resource release (used by ``leave``/``aclose``)."""
        while True:
            self._release_tasks.difference_update([t for t in self._release_tasks if t.done()])
            if not self._release_tasks:
                return
            await asyncio.gather(*tuple(self._release_tasks), return_exceptions=True)

    async def _best_effort_leave(self) -> None:
        try:
            await self._api.leave(self._thread_id)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            level = logging.DEBUG if isinstance(exc, APIError) else logging.WARNING
            self._log.log(level, "leaving room %s failed: %s", self._thread_id, type(exc).__name__)

    # ----------------------------------------------------------------------- connection loss
    def _on_adapter_lost(self, adapter: RtcAdapter, reason: str | None) -> None:
        """Adapter callback; may run on any thread."""
        loop = self._loop
        if loop is None or loop.is_closed():
            return
        with contextlib.suppress(RuntimeError):  # loop closed in the meantime
            loop.call_soon_threadsafe(self._handle_connection_lost, adapter, reason)

    def _handle_connection_lost(self, adapter: RtcAdapter, reason: str | None) -> None:
        if self._closed or adapter is not self._adapter or self.state not in CONNECTED_STATES:
            return
        if self._op_lock.locked():
            # A join/reconnect attempt is in progress: make *it* fail so the attempt is retried.
            self._lost_adapter = adapter
            self._ready.set()
            return
        self._log.warning(
            "live room %s: connection lost (%s); reconnecting with a fresh grant",
            self._thread_id,
            reason or "unknown",
        )
        self._machine.transition(RoomState.JOINING, reason="connection lost")
        task = asyncio.ensure_future(self._reconnect(reason or "connection lost"))
        task.add_done_callback(self._log_task_failure)
        self._reconnect_task = task

    async def _cancel_reconnect(self) -> None:
        task, self._reconnect_task = self._reconnect_task, None
        if task is None or task.done() or task is asyncio.current_task():
            return
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError, Exception):
            await task

    def _settle_after_giving_up(self) -> None:
        """A reconnect that stops without having tried again must not strand the state in JOINING."""
        if self._machine.state is RoomState.JOINING and self._machine.can_transition(
            RoomState.FAILED
        ):
            self._machine.transition(RoomState.FAILED, reason="reconnect abandoned")

    async def _reconnect(self, reason: str) -> None:
        async with self._op_lock:
            if self._closed:
                self._settle_after_giving_up()
                return
            await self._teardown_connection()
            for attempt in range(1, self._reconnect_attempts + 1):
                if self.closed or self._cooldown_remaining() > 0:
                    self._settle_after_giving_up()
                    return
                try:
                    await self._establish(
                        reason=f"reconnect {attempt}/{self._reconnect_attempts}: {reason}",
                        enter_joining=attempt
                        != 1,  # attempt 1 starts from the JOINING set on connection loss
                    )
                except RoomInterruptedError:
                    return
                except (RoomKickedError, RoomNotFoundError):
                    return  # _establish already moved to KICKED / ENDED
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    self._log.warning(
                        "live room %s: reconnect %d/%d failed (%s)",
                        self._thread_id,
                        attempt,
                        self._reconnect_attempts,
                        type(exc).__name__,
                    )
                    if not isinstance(exc, _RETRYABLE) or attempt >= self._reconnect_attempts:
                        return
                    delay = min(
                        self._reconnect_base_delay * (2 ** (attempt - 1)), self._reconnect_max_delay
                    )
                    if isinstance(exc, RateLimitError) and exc.retry_after:
                        delay = max(delay, min(exc.retry_after, 60.0))
                    await self._clock.sleep(delay)
                else:
                    self._log.info("live room %s: reconnected", self._thread_id)
                    return

    # ------------------------------------------------------------------------------------ leave
    async def _leave_impl(self) -> None:
        self._bump_epoch()
        self._ready.set()
        await self._cancel_reconnect()
        async with self._op_lock:
            await self._leave_locked()
        await self._drain_releases()

    async def _leave_locked(self) -> None:
        state = self.state
        if state in (
            RoomState.DISCONNECTED,
            RoomState.KICKED,
            RoomState.ENDED,
            RoomState.FAILED,
        ):
            await self._teardown_connection()
            if state is not RoomState.DISCONNECTED:
                self._machine.transition(RoomState.DISCONNECTED, reason="leave")
            return
        self._machine.transition(RoomState.LEAVING, reason="leave")
        try:
            await self._teardown_connection()
            await self._best_effort_leave()
        finally:
            self._machine.transition(RoomState.DISCONNECTED, reason="left")

    def _log_task_failure(self, task: asyncio.Future[None]) -> None:
        if task.cancelled():
            return
        exc = task.exception()
        if exc is not None:
            self._log.warning(
                "live-room background task failed: %s", type(exc).__name__, exc_info=exc
            )

    def __repr__(self) -> str:
        return (
            f"LiveRoomSession(bot_id={self._bot_id!r}, thread_id={self._thread_id!r}, "
            f"state={self.state.value})"
        )
