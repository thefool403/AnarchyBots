"""Per-client state shared by the resources of **one** client instance (never module-level).

:class:`ClientContext` is the only mutable thing the sans-IO operations touch: the cached bot identity, the
media URL guard/cache and the per-client poller registry. Two clients never share a context.
"""

from __future__ import annotations

import threading
from typing import TYPE_CHECKING, Final, Literal

from AnarchyBots.capabilities import require_live_rooms
from AnarchyBots.events.poller import PollerRegistry
from AnarchyBots.exceptions import ClosedClientError
from AnarchyBots.media import MediaCache, MediaUrlGuard

if TYPE_CHECKING:
    from collections.abc import Callable

    from AnarchyBots.config import ClientConfig
    from AnarchyBots.models.bot import BotIdentity, BotInfo
    from AnarchyBots.observability.logging import InstanceLogger

__all__ = ["DEFAULT_UPLOAD_CONTENT_TYPE_MODE", "ClientContext", "UploadContentTypeMode"]

UploadContentTypeMode = Literal["sniffed", "octet-stream"]

DEFAULT_UPLOAD_CONTENT_TYPE_MODE: Final[UploadContentTypeMode] = "sniffed"
"""How the ``Content-Type`` of a raw image upload is chosen (``POST /media``, ``PUT /me/icon`` ...).

The upstream reference sends the real MIME type in its curl examples (``image/png``), while the official
single-file TypeScript client sends ``application/octet-stream`` (docs/upstream-contract.md, section
"contradictions"). The server "goes through the same checks as a person's photo", i.e. it inspects the bytes,
so both are expected to work; ``"sniffed"`` follows the documentation. Switch per client with
``AsyncAnarchyClient(upload_content_type="octet-stream")`` if a deployment ever needs the other form.
"""


class ClientContext:
    """Mutable, per-client facts the resource operations need.

    Thread-safe for the operations it exposes (single attribute assignments plus a small lock for
    merging bot info).
    """

    def __init__(
        self,
        *,
        config: ClientConfig,
        log: InstanceLogger,
        media_guard: MediaUrlGuard | None = None,
        media_cache: MediaCache | None = None,
        upload_content_type: UploadContentTypeMode = DEFAULT_UPLOAD_CONTENT_TYPE_MODE,
        bot_id_hint: str | None = None,
    ) -> None:
        if upload_content_type not in ("sniffed", "octet-stream"):
            from AnarchyBots.exceptions import ConfigurationError

            raise ConfigurationError("upload_content_type must be 'sniffed' or 'octet-stream'")
        self.config = config
        self.log = log
        self.media_guard = media_guard if media_guard is not None else MediaUrlGuard()
        self.media_cache = media_cache
        self.upload_content_type: UploadContentTypeMode = upload_content_type
        self.poller_registry = PollerRegistry()
        self._bot_id_hint = bot_id_hint
        self._identity: BotIdentity | None = None
        self._identity_listeners: list[Callable[[BotIdentity], None]] = []
        self._lock = threading.Lock()
        self.closed = False

    # ------------------------------------------------------------------ lifecycle
    def ensure_open(self) -> None:
        if self.closed:
            raise ClosedClientError(bot_id=self.bot_id)

    # ------------------------------------------------------------------ identity
    @property
    def identity(self) -> BotIdentity | None:
        """The cached ``GET /me`` result (``None`` until the first ``me()`` call)."""
        return self._identity

    @property
    def bot_id(self) -> str | None:
        """The *verified* bot id once ``GET /me`` succeeded, else the caller-supplied hint."""
        ident = self._identity
        return ident.bot.bot_id if ident is not None else self._bot_id_hint

    def on_identity(self, listener: Callable[[BotIdentity], None]) -> None:
        """Call ``listener`` whenever a verified identity is stored (e.g. to bind metrics to the bot id)."""
        self._identity_listeners.append(listener)

    def set_identity(self, identity: BotIdentity) -> None:
        with self._lock:
            self._identity = identity
        self.log.set_bot_id(identity.bot.bot_id)
        for listener in self._identity_listeners:
            listener(identity)

    def clear_identity(self) -> None:
        with self._lock:
            self._identity = None

    def merge_bot_info(self, bot: BotInfo) -> None:
        """Fold the ``bot`` object of a profile write into the cached identity.

        Profile answers carry no ``kind`` / ``eventsMode``; those keep their cached values.
        """
        with self._lock:
            current = self._identity
            if current is None:
                return
            changes = bot.model_dump(exclude_unset=True)
            changes.pop("kind", None)
            changes.pop("events_mode", None)
            self._identity = current.model_copy(
                update={"bot": current.bot.model_copy(update=changes)}
            )

    def require_live_rooms(self) -> None:
        """Fail fast when the cached identity proves the bot is not a community bot."""
        require_live_rooms(self._identity)

    # ------------------------------------------------------------------ media
    def register_media_url(self, url: str | None) -> None:
        """Remember a URL the server returned so it may be used as ``image`` / ``embed.image``."""
        if url:
            try:
                self.media_guard.register(url)
            except Exception:
                # A malformed URL from the server must never break the call that returned it.
                self.log.debug("ignored an unregistrable media url from the server")
