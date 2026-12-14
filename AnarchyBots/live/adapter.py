"""The seams of the live subsystem: the RTC backend and the REST API it needs.

* :class:`RtcAdapter` is the only thing that talks to LiveKit. The shipped implementations are
  :class:`~AnarchyBots.live.livekit_adapter.LiveKitAdapter` (real, optional ``[live]`` extra) and
  :class:`~AnarchyBots.live.mock_adapter.MockRtcAdapter` (tests / dry runs).
* :class:`LiveAPI` is the subset of the REST client the live layer uses. It matches
  ``AsyncAnarchyClient.live`` (``list_rooms`` / ``join`` / ``leave``), so ``client.live`` can be passed
  directly; the live package never imports the REST client.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import TYPE_CHECKING, Protocol, TypeAlias, runtime_checkable

if TYPE_CHECKING:
    from AnarchyBots.live.audio import AudioSink
    from AnarchyBots.models.live import LiveGrant, LiveRoom

__all__ = ["AdapterFactory", "DisconnectCallback", "LiveAPI", "RtcAdapter"]

DisconnectCallback: TypeAlias = Callable[[str | None], None]
"""``callback(reason)``: the RTC connection was lost (``reason`` is a short, non-sensitive tag)."""


@runtime_checkable
class RtcAdapter(Protocol):
    """One RTC connection to one room (create a new adapter for every connection attempt)."""

    @property
    def connected(self) -> bool:
        """Whether the connection is currently established."""
        ...

    def set_disconnect_callback(self, callback: Callable[[str | None], None] | None) -> None:
        """Register the function called when the connection drops unexpectedly. The adapter must
        **not** call it for a disconnect requested through :meth:`disconnect`. It may be invoked from
        any thread."""
        ...

    async def connect(self, grant: LiveGrant) -> None:
        """Connect with a fresh grant. Must join **unable to publish** and must not subscribe to any
        remote track (no user audio is ever received) or open a data channel.

        Raises:
            RtcConnectionError: the connection could not be established.
        """
        ...

    async def publish_audio(self, *, sample_rate: int, channels: int) -> AudioSink:
        """Create and publish ONE local audio track and return its sink. Only called after the
        documented ``room.ready`` event; may fail while Anarchy has not yet enabled publishing.

        Raises:
            RtcConnectionError: publishing was refused (the caller retries a few times).
        """
        ...

    async def unpublish(self) -> None:
        """Unpublish the audio track (idempotent)."""
        ...

    async def disconnect(self) -> None:
        """Close the connection (idempotent). Never triggers the disconnect callback."""
        ...


AdapterFactory: TypeAlias = Callable[[], RtcAdapter]
"""Creates a *new* adapter per connection attempt."""


@runtime_checkable
class LiveAPI(Protocol):
    """The REST operations of the live subsystem (``client.live`` of the async client)."""

    async def list_rooms(self) -> list[LiveRoom]:
        """``GET /live-rooms``."""
        ...

    async def join(self, thread_id: str) -> LiveGrant:
        """``POST /live-rooms/:threadId/join`` -> a single-use 60 s LiveKit grant."""
        ...

    async def leave(self, thread_id: str) -> None:
        """``POST /live-rooms/:threadId/leave``."""
        ...
