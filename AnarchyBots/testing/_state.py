"""State objects of the fake world (plain dataclasses, public where tests need to inspect them)."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field

from AnarchyBots.testing._events import EventQueue
from AnarchyBots.testing._util import JsonDict

__all__ = [
    "FakeBot",
    "FakeRoom",
    "FakeThread",
    "FakeUser",
    "GalleryImage",
    "Membership",
    "StoredMessage",
    "WebhookHandler",
    "WebhookState",
]

#: ``handler(raw_body, headers) -> http status`` (``None`` means 200).  Raise ``TimeoutError`` to
# simulate a
#: delivery that exceeds the 5 s budget, ``OSError``/``ConnectionError`` for a network failure.
WebhookHandler = Callable[[bytes, dict[str, str]], "int | None"]


@dataclass(eq=False)
class FakeUser:
    """A person in a community (events carry their ``uid``/``nickname``/``role``/``level``)."""

    uid: str
    nickname: str | None
    role: int | None = None  # 100 Agent, 101 leader, 102 curator, None: not a member
    level: int = 0

    def as_user(self) -> JsonDict:
        return {"uid": self.uid, "nickname": self.nickname}


@dataclass(eq=False)
class Membership:
    """A bot's presence in a chat; ``added_time`` is ``None`` when it is only there through a live
    room."""

    added_time: float | None


@dataclass(eq=False)
class StoredMessage:
    """A chat message (a person's or a bot's)."""

    message_id: str
    thread_id: str
    author_kind: str  # "person" | "bot"
    author_uid: str
    author_nickname: str | None
    author_role: int | None
    author_level: int
    created_time: float
    content: str | None
    bot_id: str | None = None
    media_type: int = 0
    media_value: str | None = None
    buttons: list[dict[str, str]] = field(default_factory=list[dict[str, str]])
    embed: JsonDict | None = None
    text: str | None = None
    reply_message_id: str | None = None
    mentions: list[str] = field(default_factory=list[str])
    edited_time: float | None = None
    deleted: bool = False

    @property
    def is_photo(self) -> bool:
        return self.media_type == 100


@dataclass(eq=False)
class FakeThread:
    """A public chat of a community."""

    thread_id: str
    ndc_id: int
    title: str | None
    icon: str | None = None
    allow_bots: bool = True
    messages: dict[str, StoredMessage] = field(default_factory=dict[str, StoredMessage])


@dataclass(eq=False)
class FakeRoom:
    """A live voice/video room (its chat is ``thread_id``)."""

    thread_id: str
    ndc_id: int
    title: str | None
    channel_type: str = "voice"
    live: bool = True
    # uid -> (user, speaker)
    participants: dict[str, tuple[FakeUser, bool]] = field(
        default_factory=dict[str, tuple[FakeUser, bool]]
    )


@dataclass(eq=False)
class GalleryImage:
    url: str
    ref_id: str
    caption: str | None = None


@dataclass(eq=False)
class WebhookState:
    """Webhook health as shown by ``GET /me`` and driven by deliveries."""

    last_success_time: float | None = None
    last_failure_time: float | None = None
    last_failure_reason: str | None = None
    failure_streak: int = 0
    paused_until: float | None = None
    failures: list[JsonDict] = field(
        default_factory=list[JsonDict]
    )  # newest last; ``time`` is epoch seconds

    def paused(self, now: float) -> bool:
        return self.paused_until is not None and now < self.paused_until


@dataclass(eq=False)
class FakeBot:
    """A bot account known to the fake server.  ``token`` and ``webhook_secret`` are synthetic."""

    bot_id: str
    uid: str
    name: str
    token: str
    kind: str  # "developer" | "community"
    ndc_id: int | None
    created_time: float
    command_prefix: str = "!"
    read_all_messages: bool = False
    status: int = 0
    status_text: str | None = None
    icon: str | None = None
    revoked: bool = False
    # profile
    bio: str | None = None
    cover: str | None = None
    background_color: str | None = None
    accent_color: str | None = None
    cover_animation: str | None = None
    gallery: list[GalleryImage] = field(default_factory=list[GalleryImage])
    # webhook
    webhook_url: str | None = None
    webhook_secret: str | None = None
    webhook_handler: WebhookHandler | None = None
    webhook_busy: bool = False
    webhook_state: WebhookState = field(default_factory=WebhookState)
    # relations
    memberships: dict[str, Membership] = field(default_factory=dict[str, Membership])
    queue: EventQueue = field(default_factory=EventQueue)
    joined_rooms: dict[str, str] = field(
        default_factory=dict[str, str]
    )  # thread_id -> LiveKit identity
    kicked_until: dict[str, float] = field(default_factory=dict[str, float])
    # thread_id -> (tokens, stamp)
    room_budget: dict[str, tuple[float, float]] = field(
        default_factory=dict[str, tuple[float, float]]
    )

    @property
    def events_mode(self) -> str:
        return "webhook" if self.webhook_url else "polling"

    @property
    def is_community(self) -> bool:
        return self.kind == "community"

    def __repr__(self) -> str:  # never reveal the token / secret
        return (
            f"FakeBot(bot_id={self.bot_id!r}, name={self.name!r}, kind={self.kind!r}, "
            f"token=<redacted>, webhook_url={self.webhook_url!r})"
        )

    def wake_queue(self) -> None:
        """Make the polling queue start keeping events (what the first ``GET /events`` does)."""
        self.queue.active = True
