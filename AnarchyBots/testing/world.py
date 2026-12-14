"""The fake Anarchy *world*: bots, chats, people, rooms, queues and webhooks.

:class:`World` is everything that is not HTTP.  It is what a test drives to make things
*happen* on the platform side ("Ana writes `!ping` in chat 48213", "the host kicks the bot out of
the room", "the webhook receiver starts failing"), while the SDK under test talks HTTP to the fake
API (:class:`~AnarchyBots.testing.core.FakeAnarchyCore`), which reads and mutates the same world.

All methods are thread-safe (one re-entrant lock).  Methods that accept a ``bot``, ``thread``,
``user`` or ``room`` take either the object or its id.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import random
import re
import threading
from typing import TYPE_CHECKING, Any

from AnarchyBots.testing import _spec as spec
from AnarchyBots.testing._events import EventQueue
from AnarchyBots.testing._images import image_dimensions
from AnarchyBots.testing._state import (
    FakeBot,
    FakeRoom,
    FakeThread,
    FakeUser,
    Membership,
    StoredMessage,
    WebhookHandler,
    WebhookState,
)
from AnarchyBots.testing._util import JsonDict, ServerClock, SystemServerClock, iso, new_uuid
from AnarchyBots.testing._validate import ApiError
from AnarchyBots.testing._webhooks import DeliveryOutcome, deliver, validate_webhook_url

if TYPE_CHECKING:
    from collections.abc import Iterable

__all__ = ["World"]

_BASE62 = "0123456789abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ"
_COMMAND_RE = re.compile(r"^(?P<name>[^\W\d_][\w-]*)(?:\s+(?P<rest>.*))?$", re.DOTALL)
LIVEKIT_URL = "wss://livekit.fake.anarchy.test"


class World:
    """State and domain operations of the fake platform (no HTTP in here).

    Args:
        clock: Time source (``time()``/``monotonic()`` and optionally ``sleep``/``sleep_sync``),
            e.g. the SDK's
            ``FakeClock``.  Defaults to the system clock.
        seed: Seeds ids, tokens and secrets so runs are reproducible.
        origin: Public origin used for media URLs (``<origin>/media/…``).
        queue_starts_active: Upstream keeps events only after the first ``GET /events`` ("wakes the
            queue").
            ``False`` (default) is faithful; ``True`` keeps events from the start (convenient for
            quick tests).
        room_ready_delay: Seconds between a community bot joining a room and ``room.ready`` (0 =
            immediate).
        allow_insecure_webhooks: Accept ``http://`` / private webhook URLs (local receivers in
            tests).
        live_available: ``False`` makes ``live-rooms/:id/join`` answer ``live_unavailable``.
    """

    def __init__(
        self,
        *,
        clock: ServerClock | None = None,
        seed: int | None = None,
        origin: str = spec.DEFAULT_ORIGIN,
        queue_starts_active: bool = False,
        room_ready_delay: float = 0.0,
        allow_insecure_webhooks: bool = False,
        live_available: bool = True,
    ) -> None:
        self.clock: ServerClock = clock if clock is not None else SystemServerClock()
        self.rng = random.Random(seed)  # synthetic test data for the fake server  # nosec B311
        self.origin = origin.rstrip("/")
        self.queue_starts_active = queue_starts_active
        self.room_ready_delay = room_ready_delay
        self.allow_insecure_webhooks = allow_insecure_webhooks
        self.live_available = live_available
        self.lock = threading.RLock()
        self.bots: dict[str, FakeBot] = {}
        self.threads: dict[str, FakeThread] = {}
        self.users: dict[str, FakeUser] = {}
        self.rooms: dict[str, FakeRoom] = {}
        self.media: dict[str, JsonDict] = {}
        self.idempotency: dict[tuple[str, str, str], tuple[float, str]] = {}
        self._tokens: dict[str, FakeBot] = {}
        self._next_message = 90210
        self._next_thread = 48213
        self._pending_ready: list[tuple[float, FakeBot, str]] = []
        self._jwt_key = self.rng.getrandbits(256).to_bytes(32, "big")

    # ------------------------------------------------------------------ time and ids
    def now(self) -> float:
        """Wall-clock seconds (the injected clock)."""
        return float(self.clock.time())

    def mono(self) -> float:
        return float(self.clock.monotonic())

    def new_uuid(self) -> str:
        return new_uuid(self.rng)

    def next_message_id(self) -> str:
        with self.lock:
            value = self._next_message
            self._next_message += 1
            return str(value)

    def short_id(self, length: int) -> str:
        return "".join(self.rng.choice(_BASE62) for _ in range(length))

    # ------------------------------------------------------------------ lookups
    def bot(self, ref: FakeBot | str) -> FakeBot:
        if isinstance(ref, FakeBot):
            return ref
        found = self.bots.get(ref)
        if found is None:
            raise KeyError(f"unknown bot {ref!r}")
        return found

    def thread(self, ref: FakeThread | str) -> FakeThread:
        if isinstance(ref, FakeThread):
            return ref
        found = self.threads.get(str(ref))
        if found is None:
            raise KeyError(f"unknown thread {ref!r}")
        return found

    def room(self, ref: FakeRoom | str) -> FakeRoom:
        if isinstance(ref, FakeRoom):
            return ref
        found = self.rooms.get(str(ref))
        if found is None:
            raise KeyError(f"unknown room {ref!r}")
        return found

    def user(self, ref: FakeUser | str) -> FakeUser:
        if isinstance(ref, FakeUser):
            return ref
        by_uid = self.users.get(ref)
        if by_uid is not None:
            return by_uid
        for candidate in self.users.values():
            if candidate.nickname == ref:
                return candidate
        return self.create_user(ref)

    def bot_for_token(self, token: str) -> FakeBot | None:
        """The (non-revoked) bot a token belongs to."""
        bot = self._tokens.get(token)
        return None if bot is None or bot.revoked else bot

    def bots_in(self, thread: FakeThread) -> list[FakeBot]:
        return [b for b in self.bots.values() if thread.thread_id in b.memberships]

    # ------------------------------------------------------------------ setup
    def create_bot(
        self,
        *,
        kind: str = "developer",
        name: str = "Mi bot",
        token: str | None = None,
        ndc_id: int | None = None,
        command_prefix: str = "!",
        read_all_messages: bool = False,
        bot_id: str | None = None,
        icon: str | None = None,
        webhook_url: str | None = None,
        webhook_secret: str | None = None,
        webhook_handler: WebhookHandler | None = None,
    ) -> FakeBot:
        """Register a bot.  Developer bots have ``ndc_id=None``; community bots default to
        community 12."""
        if kind not in ("developer", "community"):
            raise ValueError("kind must be 'developer' or 'community'")
        with self.lock:
            bot = FakeBot(
                bot_id=bot_id or self.new_uuid(),
                uid=self.new_uuid(),
                name=name,
                token=token or f"anb_test_{self.rng.getrandbits(128):032x}",
                kind=kind,
                ndc_id=(ndc_id if ndc_id is not None else 12) if kind == "community" else None,
                created_time=self.now(),
                command_prefix=command_prefix,
                read_all_messages=read_all_messages,
                icon=icon,
                webhook_secret=webhook_secret or f"whsec_test_{self.rng.getrandbits(128):032x}",
                queue=EventQueue(starts_active=self.queue_starts_active),
            )
            self.bots[bot.bot_id] = bot
            self._tokens[bot.token] = bot
            if webhook_url is not None:
                self.set_webhook(bot, webhook_url, handler=webhook_handler)
            return bot

    def create_user(
        self,
        nickname: str | None,
        *,
        role: int | None = None,
        level: int = 0,
        uid: str | None = None,
    ) -> FakeUser:
        """A person (``role``: 100 Agent, 101 leader, 102 curator, ``None`` not a member)."""
        with self.lock:
            user = FakeUser(uid or self.new_uuid(), nickname, role, level)
            self.users[user.uid] = user
            return user

    def add_thread(
        self,
        *,
        title: str | None = "General",
        ndc_id: int = 12,
        thread_id: str | None = None,
        icon: str | None = None,
        allow_bots: bool = True,
    ) -> FakeThread:
        with self.lock:
            if thread_id is None:
                while (
                    str(self._next_thread) in self.threads
                ):  # skip ids taken by an explicit thread_id=
                    self._next_thread += 1
                thread_id = str(self._next_thread)
                self._next_thread += 1
            if thread_id in self.threads:
                raise ValueError(f"thread {thread_id} already exists")
            thread = FakeThread(thread_id, ndc_id, title, icon, allow_bots)
            self.threads[thread_id] = thread
            return thread

    def add_bot_to_thread(self, bot: FakeBot | str, thread: FakeThread | str) -> Membership:
        """A leader adds the bot to a chat (emits ``thread.added``)."""
        with self.lock:
            b, t = self.bot(bot), self.thread(thread)
            existing = b.memberships.get(t.thread_id)
            if existing is not None and existing.added_time is not None:
                return existing
            if len(self.bots_in(t)) >= spec.BOTS_PER_CHAT and existing is None:
                raise ValueError("a chat holds up to 5 bots")
            if b.kind == "community" and b.ndc_id != t.ndc_id:
                raise ValueError("a community bot can only be added to chats of its own community")
            membership = Membership(self.now())
            b.memberships[t.thread_id] = membership
            self.emit(b, self.build_event(b, "thread.added", t))
            return membership

    def remove_bot_from_thread(self, bot: FakeBot | str, thread: FakeThread | str) -> bool:
        """Staff remove the bot from a chat (emits ``thread.removed``)."""
        with self.lock:
            b, t = self.bot(bot), self.thread(thread)
            if b.memberships.pop(t.thread_id, None) is None:
                return False
            b.joined_rooms.pop(t.thread_id, None)
            self.emit(b, self.build_event(b, "thread.removed", t))
            return True

    def set_webhook(
        self,
        bot: FakeBot | str,
        url: str,
        *,
        secret: str | None = None,
        handler: WebhookHandler | None = None,
    ) -> None:
        """Give the bot a webhook (polling then answers 409 ``webhook_mode``).

        ``handler(raw_body, headers) -> status`` plays the receiver; raise
        ``TimeoutError``/``OSError`` to
        simulate a timeout / network failure.  Raises ``ValueError`` with the upstream wording if
        the URL is
        rejected (https only, public host, no credentials).
        """
        b = self.bot(bot)
        validate_webhook_url(url, allow_insecure=self.allow_insecure_webhooks)
        with self.lock:
            b.webhook_url = url
            b.webhook_handler = handler
            b.webhook_state = WebhookState()
            if secret is not None:
                b.webhook_secret = secret

    def clear_webhook(self, bot: FakeBot | str) -> None:
        b = self.bot(bot)
        with self.lock:
            b.webhook_url = None
            b.webhook_handler = None

    def rotate_token(self, bot: FakeBot | str) -> str:
        """Generate a new token; the old one stops working at once."""
        b = self.bot(bot)
        with self.lock:
            self._tokens.pop(b.token, None)
            b.token = f"anb_test_{self.rng.getrandbits(128):032x}"
            self._tokens[b.token] = b
            return b.token

    def revoke(self, bot: FakeBot | str) -> None:
        """Delete/ban the bot: its token now answers ``invalid_token``."""
        self.bot(bot).revoked = True

    # ------------------------------------------------------------------ media
    def register_media(self, data: bytes, kind: str) -> str:
        """Store an uploaded image and return its server URL
        (``<origin>/media/<id>-<w>-<h>v2_00.webp``)."""
        width, height = image_dimensions(data, kind)
        with self.lock:
            url = f"{self.origin}/media/{self.short_id(7)}-{width}-{height}v2_00.webp"
            self.media[url] = {"kind": kind, "size": len(data), "width": width, "height": height}
            return url

    def is_media_url(self, url: str) -> bool:
        return url in self.media

    # ------------------------------------------------------------------ events
    def build_event(
        self,
        bot: FakeBot,
        event_type: str,
        chat: FakeThread | None = None,
        **fields: Any,
    ) -> JsonDict:
        """An event with the common fields filled in (``threadId``/``ndcId`` are absent for
        ``ping``).

        ``thread.added`` gets its ``thread: {"title": …}`` object from ``chat`` unless ``fields``
        has one.
        """
        event: JsonDict = {"type": event_type}
        if event_type != "ping":
            event["threadId"] = chat.thread_id if chat else None
            event["ndcId"] = chat.ndc_id if chat else bot.ndc_id
        if event_type == "thread.added" and chat is not None and "thread" not in fields:
            fields["thread"] = {"title": chat.title}
        event.update(fields)
        event["eventId"] = self.new_uuid()
        event["eventTime"] = iso(self.now())
        event["botId"] = bot.bot_id
        return event

    def push_event(
        self,
        bot: FakeBot | str,
        event: str | JsonDict,
        *,
        thread: FakeThread | str | None = None,
        **fields: Any,
    ) -> JsonDict:
        """Deliver an arbitrary event to a bot (queue or webhook).

        ``event`` is a type name (the common fields are generated; ``fields`` add/override the rest
        — pass
        an unknown type to test forward compatibility) or a complete dict (missing
        ``eventId``/``eventTime``/
        ``botId`` are filled in).  Returns the event as delivered.
        """
        with self.lock:
            b = self.bot(bot)
            t = self.thread(thread) if thread is not None else None
            if isinstance(event, str):
                built = self.build_event(b, event, t, **fields)
            else:
                built = {**event, **fields}
                built.setdefault("eventId", self.new_uuid())
                built.setdefault("eventTime", iso(self.now()))
                built.setdefault("botId", b.bot_id)
            self.emit(b, built)
            return built

    def emit(self, bot: FakeBot, event: JsonDict, *, force_queue: bool = False) -> bool:
        """Route an event to the webhook or the polling queue.  Returns whether it was accepted."""
        with self.lock:
            now = self.now()
            etype = str(event.get("type"))
            if (
                etype.startswith("room.")
                and etype != "room.end"
                and not self._room_budget_ok(bot, str(event.get("threadId")), now)
            ):
                return False
            if bot.webhook_url:
                outcome = deliver(
                    bot,
                    event,
                    now=now,
                    monotonic=self.mono,
                    allow_insecure=self.allow_insecure_webhooks,
                )
                return outcome is not None and outcome.ok
            return bot.queue.push(event, now, force=force_queue)

    def deliver_test(self, bot: FakeBot, event: JsonDict) -> DeliveryOutcome | None:
        """Webhook delivery of a ``ping`` (works while paused)."""
        with self.lock:
            return deliver(
                bot,
                event,
                now=self.now(),
                monotonic=self.mono,
                is_test=True,
                allow_insecure=self.allow_insecure_webhooks,
            )

    def _room_budget_ok(self, bot: FakeBot, thread_id: str, now: float) -> bool:
        tokens, stamp = bot.room_budget.get(thread_id, (float(spec.ROOM_EVENT_BURST), now))
        tokens = min(float(spec.ROOM_EVENT_BURST), tokens + (now - stamp) * spec.ROOM_EVENT_PER_S)
        if tokens < 1.0:
            bot.room_budget[thread_id] = (tokens, now)
            return False
        bot.room_budget[thread_id] = (tokens - 1.0, now)
        return True

    # ------------------------------------------------------------------ people writing in chats
    def classify(
        self, bot: FakeBot, thread: FakeThread, msg: StoredMessage
    ) -> tuple[str | None, JsonDict | None]:
        """``(trigger, command)`` for a person's message as seen by ``bot`` (upstream: command >
        mention > reply)."""
        content = msg.content or ""
        prefix = bot.command_prefix
        if prefix and content.startswith(prefix):
            match = _COMMAND_RE.match(content[len(prefix) :])
            if match:
                rest = (match.group("rest") or "").strip()
                return "command", {"name": match.group("name"), "args": rest.split(), "text": rest}
        if bot.uid in msg.mentions or bot.bot_id in msg.mentions:
            return "mention", None
        if msg.reply_message_id is not None:
            quoted = thread.messages.get(msg.reply_message_id)
            if quoted is not None and quoted.bot_id == bot.bot_id:
                return "reply", None
        return None, None

    def event_message(self, msg: StoredMessage) -> JsonDict:
        """The ``message`` object carried by ``message`` / ``message.edited`` events."""
        out: JsonDict = {
            "messageId": msg.message_id,
            "content": msg.content,
            "createdTime": iso(msg.created_time),
            "mentions": list(msg.mentions),
            "author": {
                "uid": msg.author_uid,
                "nickname": msg.author_nickname,
                "role": msg.author_role,
                "level": msg.author_level,
            },
        }
        if msg.reply_message_id is not None:
            out["replyMessageId"] = msg.reply_message_id
        if msg.edited_time is not None:
            out["editedTime"] = iso(msg.edited_time)
        return out

    def _receives_text(self, bot: FakeBot, trigger: str | None) -> bool:
        return bot.kind == "developer" or trigger is not None or bot.read_all_messages

    def _reads_everything(self, bot: FakeBot) -> bool:
        return bot.kind == "developer" or bot.read_all_messages

    def say(
        self,
        thread: FakeThread | str,
        user: FakeUser | str,
        text: str,
        *,
        reply_to: str | None = None,
        mentions: Iterable[str] = (),
    ) -> StoredMessage:
        """A person writes ``text`` in a chat; every bot that would receive it gets a ``message``
        event.

        ``mentions`` are bot ids/uids mentioned in the text; ``reply_to`` is the id of the quoted
        message.
        """
        with self.lock:
            t, u = self.thread(thread), self.user(user)
            msg = StoredMessage(
                message_id=self.next_message_id(),
                thread_id=t.thread_id,
                author_kind="person",
                author_uid=u.uid,
                author_nickname=u.nickname,
                author_role=u.role,
                author_level=u.level,
                created_time=self.now(),
                content=text,
                reply_message_id=reply_to,
                mentions=list(mentions),
            )
            t.messages[msg.message_id] = msg
            for bot in self.bots_in(t):
                self._send_message_event(bot, t, msg, "message")
            return msg

    def _send_message_event(
        self, bot: FakeBot, t: FakeThread, msg: StoredMessage, etype: str
    ) -> None:
        membership = bot.memberships[t.thread_id]
        trigger, command = self.classify(bot, t, msg)
        if not self._receives_text(bot, trigger):
            return
        if etype == "message.edited" and (
            membership.added_time is None or membership.added_time > msg.created_time
        ):
            return  # present only through the room, or added after the message was written
        extra: JsonDict = {"message": self.event_message(msg), "trigger": trigger}
        if command is not None:
            extra["command"] = command
        self.emit(bot, self.build_event(bot, etype, t, **extra))

    def edit_user_message(
        self, thread: FakeThread | str, message_id: str, new_text: str
    ) -> StoredMessage:
        """A person edits their message (emits ``message.edited`` to the bots that would have got
        it)."""
        with self.lock:
            t = self.thread(thread)
            msg = t.messages.get(message_id)
            if msg is None or msg.deleted or msg.author_kind != "person":
                raise KeyError(f"no editable person message {message_id!r}")
            msg.content = new_text
            msg.edited_time = self.now()
            for bot in self.bots_in(t):
                self._send_message_event(bot, t, msg, "message.edited")
            return msg

    def delete_user_message(self, thread: FakeThread | str, message_id: str) -> bool:
        """Delete a person's message: ``message.deleted`` goes to the bots that read the whole chat
        (once)
        and the message's queued events are blanked.  Returns ``False`` if it was already
        deleted."""
        with self.lock:
            t = self.thread(thread)
            msg = t.messages.get(message_id)
            if msg is None or msg.author_kind != "person" or msg.deleted:
                return False
            msg.deleted = True
            for bot in self.bots_in(t):
                bot.queue.blank_message(t.thread_id, message_id)
                if self._reads_everything(bot):
                    self.emit(
                        bot, self.build_event(bot, "message.deleted", t, messageId=message_id)
                    )
            return True

    def press_button(
        self,
        thread: FakeThread | str,
        message_id: str,
        button_id: str,
        user: FakeUser | str,
    ) -> JsonDict:
        """A person presses a button of a bot message (emits ``interaction`` to the message's bot).

        Raises ``LookupError`` if the message or button no longer exists (the server refuses such
        presses).
        """
        with self.lock:
            t, u = self.thread(thread), self.user(user)
            msg = t.messages.get(message_id)
            if msg is None or msg.deleted or msg.author_kind != "bot" or msg.bot_id is None:
                raise LookupError(f"no bot message {message_id!r} in thread {t.thread_id}")
            button = next((b for b in msg.buttons if b["id"] == button_id), None)
            if button is None:
                raise LookupError(f"button {button_id!r} is no longer on message {message_id}")
            bot = self.bots[msg.bot_id]
            if t.thread_id not in bot.memberships:
                raise LookupError("the bot is no longer in the chat")
            event = self.build_event(
                bot,
                "interaction",
                t,
                messageId=message_id,
                buttonId=button_id,
                label=button["label"],
                user=u.as_user(),
            )
            self.emit(bot, event)
            return event

    # ------------------------------------------------------------------ live rooms
    def add_live_room(
        self,
        *,
        thread: FakeThread | str | None = None,
        ndc_id: int = 12,
        title: str | None = "Música",
        channel_type: str = "voice",
    ) -> FakeRoom:
        """Make a chat a live room (creating the chat when ``thread`` is omitted)."""
        with self.lock:
            t = (
                self.thread(thread)
                if thread is not None
                else self.add_thread(title=title, ndc_id=ndc_id)
            )
            room = FakeRoom(t.thread_id, t.ndc_id, title or t.title, channel_type)
            self.rooms[t.thread_id] = room
            return room

    def _joined_bots(self, room: FakeRoom) -> list[FakeBot]:
        return [b for b in self.bots.values() if room.thread_id in b.joined_rooms]

    def _room_event(self, room: FakeRoom, etype: str, **fields: Any) -> None:
        t = self.threads[room.thread_id]
        for bot in self._joined_bots(room):
            self.emit(bot, self.build_event(bot, etype, t, **fields))

    def user_join_room(
        self, room: FakeRoom | str, user: FakeUser | str, *, speaker: bool = False
    ) -> None:
        with self.lock:
            r, u = self.room(room), self.user(user)
            r.participants[u.uid] = (u, speaker)
            self._room_event(r, "room.join", user=u.as_user(), speaker=speaker)

    def user_leave_room(self, room: FakeRoom | str, user: FakeUser | str) -> None:
        with self.lock:
            r, u = self.room(room), self.user(user)
            if r.participants.pop(u.uid, None) is not None:
                self._room_event(r, "room.leave", user=u.as_user())

    def user_speaker(self, room: FakeRoom | str, user: FakeUser | str, speaker: bool) -> None:
        with self.lock:
            r, u = self.room(room), self.user(user)
            r.participants[u.uid] = (u, speaker)
            self._room_event(r, "room.speaker", user=u.as_user(), speaker=speaker)

    def kick_bot(self, bot: FakeBot | str, room: FakeRoom | str) -> None:
        """The host removes the bot: ``room.kicked`` (``retryAfter`` 1800) and a 30-minute rejoin
        cooldown."""
        with self.lock:
            b, r = self.bot(bot), self.room(room)
            if r.thread_id not in b.joined_rooms:
                return
            t = self.threads[r.thread_id]
            self.emit(b, self.build_event(b, "room.kicked", t, retryAfter=spec.KICK_COOLDOWN_S))
            b.kicked_until[r.thread_id] = self.now() + spec.KICK_COOLDOWN_S
            self._leave(b, r.thread_id)

    def end_room(self, room: FakeRoom | str) -> None:
        """The room ends: ``room.end`` (never dropped by the burst cap) to every joined bot."""
        with self.lock:
            r = self.room(room)
            self._room_event(r, "room.end")
            for bot in self._joined_bots(r):
                self._leave(bot, r.thread_id)
            r.live = False
            r.participants.clear()

    def _leave(self, bot: FakeBot, thread_id: str) -> None:
        bot.joined_rooms.pop(thread_id, None)
        membership = bot.memberships.get(thread_id)
        if membership is not None and membership.added_time is None:
            del bot.memberships[thread_id]
        self._pending_ready = [
            p for p in self._pending_ready if not (p[1] is bot and p[2] == thread_id)
        ]

    def bot_join_room(self, bot: FakeBot, thread_id: str) -> JsonDict:
        """``POST /live-rooms/:threadId/join``; raises :class:`ApiError` for the documented
        refusals."""
        with self.lock:
            room = self.rooms.get(thread_id)
            if room is None or not room.live or room.ndc_id != bot.ndc_id:
                raise ApiError("room_not_found")
            now = self.now()
            if bot.kicked_until.get(thread_id, 0.0) > now:
                raise ApiError("room_kicked")
            if not self.live_available:
                raise ApiError("live_unavailable")
            if thread_id not in bot.joined_rooms and len(bot.joined_rooms) >= spec.ROOMS_MAX:
                raise ApiError("too_many_rooms")
            identity = f"bot:{bot.bot_id}:{self.rng.getrandbits(48):012x}"
            first_time = thread_id not in bot.joined_rooms
            bot.joined_rooms[thread_id] = identity
            bot.memberships.setdefault(thread_id, Membership(None))
            if first_time:
                if self.room_ready_delay <= 0:
                    self._emit_ready(bot, thread_id)
                else:
                    self._pending_ready.append((now + self.room_ready_delay, bot, thread_id))
            return self._grant(bot, thread_id, identity, now)

    def bot_leave_room(self, bot: FakeBot, thread_id: str) -> None:
        with self.lock:
            self._leave(bot, thread_id)

    def release_due(self) -> None:
        """Emit ``room.ready`` events whose delay elapsed (called at the start of every request)."""
        if not self._pending_ready:
            return
        with self.lock:
            now = self.now()
            due = [p for p in self._pending_ready if p[0] <= now]
            self._pending_ready = [p for p in self._pending_ready if p[0] > now]
            for _, bot, thread_id in due:
                if thread_id in bot.joined_rooms:
                    self._emit_ready(bot, thread_id)

    def _emit_ready(self, bot: FakeBot, thread_id: str) -> None:
        self.emit(bot, self.build_event(bot, "room.ready", self.threads[thread_id]))

    def _grant(self, bot: FakeBot, thread_id: str, identity: str, now: float) -> JsonDict:
        """A fake LiveKit grant: JWT-shaped (HS256, 60 s) but **not** accepted by a real LiveKit
        server."""

        def b64(raw: bytes) -> str:
            return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")

        header = b64(json.dumps({"alg": "HS256", "typ": "JWT"}).encode())
        payload = b64(
            json.dumps(
                {
                    "iss": "fake-livekit",
                    "sub": identity,
                    "name": bot.name,
                    "nbf": int(now),
                    "exp": int(now) + spec.LIVEKIT_GRANT_TTL_S,
                    "video": {
                        "room": thread_id,
                        "roomJoin": True,
                        "canPublish": False,
                        "canSubscribe": False,
                        "canPublishData": False,
                    },
                }
            ).encode()
        )
        signature = b64(
            hmac.new(self._jwt_key, f"{header}.{payload}".encode(), hashlib.sha256).digest()
        )
        return {
            "url": LIVEKIT_URL,
            "token": f"{header}.{payload}.{signature}",
            "identity": identity,
        }

    # ------------------------------------------------------------------ housekeeping
    def purge_idempotency(self, now: float) -> None:
        """Drop expired idempotency entries (keeps long benchmark runs bounded)."""
        expired = [k for k, (exp, _) in self.idempotency.items() if exp <= now]
        for key in expired:
            del self.idempotency[key]
