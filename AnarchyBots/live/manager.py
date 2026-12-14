"""Manage the live-room sessions of **one bot**.

:class:`LiveRoomManager` is what an application normally uses::

    manager = LiveRoomManager(client.live, bot_id=me.bot.bot_id, bot_kind=me.bot.kind)
    manager.attach(dispatcher)                    # routes room.* events to the right session
    session = await manager.join("48213")         # JOINING -> ... -> READY (after room.ready)
    await session.play(session.file_source("welcome.wav"))
    ...
    await manager.shutdown()

* **Capability check before any request.** If the bot's kind is known and is not ``community`` a
  :class:`~AnarchyBots.exceptions.CapabilityError` is raised locally; if it is unknown the server decides
  (``not_community_bot`` is mapped by the REST layer).
* **Room cap.** At most ``LiveConfig.max_rooms`` (upstream: 3) rooms at a time are joined or being
  joined; slots are reserved atomically so concurrent ``join()`` calls cannot overshoot. The server's own
  ``too_many_rooms`` answer is still honoured.
* **Isolation.** A manager belongs to one bot and shares nothing with other managers (no module state);
  events carrying another bot's id never reach a session.
* Sessions that were removed by the host stay in the manager so their rejoin cooldown keeps being
  enforced; sessions that failed or ended without a cooldown are dropped.
"""

from __future__ import annotations

import asyncio
import logging
from types import MappingProxyType
from typing import TYPE_CHECKING, Any, Final, Protocol, Self

from AnarchyBots.config import LiveConfig
from AnarchyBots.exceptions import CapabilityError
from AnarchyBots.live.errors import RoomLimitError, RoomSessionClosedError
from AnarchyBots.live.session import LiveRoomSession
from AnarchyBots.live.state import RoomState
from AnarchyBots.utils.ids import normalize_numeric_id

if TYPE_CHECKING:
    from collections.abc import Mapping

    from AnarchyBots.events.types import Event
    from AnarchyBots.live.adapter import AdapterFactory, LiveAPI
    from AnarchyBots.models.live import LiveRoom
    from AnarchyBots.observability.metrics import MetricsRecorder
    from AnarchyBots.utils.clock import Clock

__all__ = ["ROOM_EVENT_TYPES", "LiveRoomManager"]

_LOGGER: Final = logging.getLogger("AnarchyBots.live.manager")

#: The upstream event types the live subsystem consumes.
ROOM_EVENT_TYPES: Final = (
    "room.join",
    "room.leave",
    "room.speaker",
    "room.ready",
    "room.kicked",
    "room.end",
)


class _SupportsAddHandler(Protocol):
    def add_handler(self, handler: Any, *types: str, **kwargs: Any) -> object: ...


class LiveRoomManager:
    """Sessions of one community bot, keyed by room id.

    Args:
        api: ``client.live`` (or any :class:`~AnarchyBots.live.adapter.LiveAPI`).
        config: Live settings.
        bot_id: The verified bot id.
        bot_kind: ``"community"`` / ``"developer"`` if known (from ``GET /me``); ``None`` lets the
            server decide.
        adapter_factory: Creates a new RTC adapter per connection attempt; defaults to
            :class:`~AnarchyBots.live.livekit_adapter.LiveKitAdapter` (needs the ``[live]`` extra).
        clock / logger / metrics: Injected collaborators passed to every session.
        session_options: Extra keyword arguments for :class:`LiveRoomSession` (reconnect/publish tuning).
    """

    def __init__(
        self,
        api: LiveAPI,
        config: LiveConfig | None = None,
        *,
        bot_id: str,
        bot_kind: str | None = None,
        adapter_factory: AdapterFactory | None = None,
        clock: Clock | None = None,
        logger: logging.Logger | None = None,
        metrics: MetricsRecorder | None = None,
        session_options: Mapping[str, Any] | None = None,
    ) -> None:
        self._api = api
        self._config = config or LiveConfig()
        self._bot_id = bot_id
        self._bot_kind = bot_kind
        self._adapter_factory = adapter_factory or _default_adapter_factory
        self._clock = clock
        self._log = logger or _LOGGER
        self._metrics = metrics
        self._session_options: dict[str, Any] = dict(session_options or {})
        self._sessions: dict[str, LiveRoomSession] = {}
        self._reserved: set[str] = set()
        self._lock = asyncio.Lock()
        self._closed = False

    # ------------------------------------------------------------------------------- inspection
    @property
    def bot_id(self) -> str:
        """The bot this manager belongs to."""
        return self._bot_id

    @property
    def sessions(self) -> Mapping[str, LiveRoomSession]:
        """A read-only snapshot of the sessions by room id."""
        return MappingProxyType(dict(self._sessions))

    @property
    def active_count(self) -> int:
        """Rooms joined or being joined (what counts toward the cap)."""
        active = {tid for tid, s in self._sessions.items() if s.is_active}
        return len(active | self._reserved)

    @property
    def closed(self) -> bool:
        """Whether :meth:`shutdown` was called."""
        return self._closed

    def get(self, thread_id: str | int) -> LiveRoomSession | None:
        """The session of a room, if any."""
        return self._sessions.get(normalize_numeric_id(thread_id, name="thread_id"))

    def set_bot_kind(self, kind: str | None) -> None:
        """Record the bot kind once known (e.g. after ``client.me()``)."""
        self._bot_kind = kind

    # ---------------------------------------------------------------------------------- actions
    def _ensure_open(self) -> None:
        if self._closed:
            raise RoomSessionClosedError("The live-room manager is shut down")

    def ensure_community(self) -> None:
        """Raise :class:`CapabilityError` locally when the bot is known not to be a community bot."""
        if self._bot_kind is not None and self._bot_kind != "community":
            error = CapabilityError(
                "Live rooms are only available to community bots "
                f"(this bot is a {self._bot_kind} bot).",
                bot_id=self._bot_id,
            )
            error.capability = "live_rooms"
            raise error

    async def list_rooms(self) -> list[LiveRoom]:
        """The live voice/video rooms of the bot's community (``GET /live-rooms``)."""
        self._ensure_open()
        self.ensure_community()
        return await self._api.list_rooms()

    async def join(self, thread_id: str | int) -> LiveRoomSession:
        """Join a room and return its session once it is ``READY`` (idempotent for a joined room).

        Raises:
            CapabilityError: the bot is known not to be a community bot.
            RoomLimitError: ``max_rooms`` rooms are already joined.
            RejoinCooldownError: the host removed the bot from this room recently.
            LiveRoomError / APIError: see :meth:`LiveRoomSession.join`.
        """
        self._ensure_open()
        self.ensure_community()
        tid = normalize_numeric_id(thread_id, name="thread_id")
        async with self._lock:
            session = self._sessions.get(tid)
            if session is not None and session.is_active:
                if session.state in (RoomState.READY, RoomState.PLAYING):
                    return session
                raise RoomLimitError(f"Room {tid} is already being joined ({session.state.value})")
            active = {t for t, s in self._sessions.items() if s.is_active} | self._reserved
            if len(active) >= self._config.max_rooms:
                raise RoomLimitError(
                    f"Already in {len(active)} rooms (limit {self._config.max_rooms})"
                )
            if session is None:
                session = self._new_session(tid)
                self._sessions[tid] = session
            self._reserved.add(tid)
        try:
            await session.join()
        except BaseException:
            self._reserved.discard(tid)
            await self._prune(tid)
            raise
        self._reserved.discard(tid)
        return session

    async def leave(self, thread_id: str | int) -> None:
        """Leave a room (no-op if the bot is not in it)."""
        tid = normalize_numeric_id(thread_id, name="thread_id")
        session = self._sessions.get(tid)
        if session is None:
            return
        await session.leave()
        await self._prune(tid)

    async def handle_event(self, event: Event) -> bool:
        """Route a ``room.*`` event to the session of its room; returns whether one handled it."""
        if self._closed:
            return False
        thread_id = getattr(event, "thread_id", None)
        if thread_id is None or (event.bot_id and event.bot_id != self._bot_id):
            return False
        session = self._sessions.get(thread_id)
        if session is None:
            return False
        handled = await session.handle_event(event)
        if session.state in (RoomState.ENDED, RoomState.FAILED):
            await self._prune(thread_id)
        return handled

    def attach(self, dispatcher: _SupportsAddHandler) -> object:
        """Register :meth:`handle_event` on an :class:`~AnarchyBots.events.dispatcher.EventDispatcher`
        for every ``room.*`` event type; returns the registration."""
        return dispatcher.add_handler(self.handle_event, *ROOM_EVENT_TYPES)

    async def shutdown(self) -> None:
        """Leave every room and close every session. Idempotent; one failure never blocks the rest."""
        self._closed = True
        sessions = list(self._sessions.values())
        results = await asyncio.gather(*(s.aclose() for s in sessions), return_exceptions=True)
        for result in results:
            if isinstance(result, BaseException):
                self._log.warning("closing a live-room session failed: %s", type(result).__name__)
        self._sessions.clear()
        self._reserved.clear()

    aclose = shutdown

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(self, *exc_info: object) -> None:
        await self.shutdown()

    # ----------------------------------------------------------------------------------- internals
    def _new_session(self, thread_id: str) -> LiveRoomSession:
        session = LiveRoomSession(
            self._bot_id,
            thread_id,
            self._api,
            self._adapter_factory,
            self._config,
            clock=self._clock,
            logger=self._log,
            **self._session_options,
        )
        if self._metrics is not None:
            from AnarchyBots.observability.recorders import record_live_transition

            metrics = self._metrics
            session.add_state_listener(
                lambda t: record_live_transition(
                    metrics, t.old.value, t.new.value, rooms_active=self.active_count
                )
            )
        return session

    async def _prune(self, thread_id: str) -> None:
        """Drop a session that holds no room and no cooldown."""
        session = self._sessions.get(thread_id)
        if session is None or session.is_active or session.rejoin_available_in > 0:
            return
        if session.state is RoomState.KICKED:
            return
        self._sessions.pop(thread_id, None)
        await session.aclose()


def _default_adapter_factory() -> Any:
    from AnarchyBots.live.livekit_adapter import LiveKitAdapter

    return LiveKitAdapter()
