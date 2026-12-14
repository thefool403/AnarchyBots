"""Contexts handed to command and button handlers, and the minimal client protocol they need.

The framework is typed against :class:`CommandClient` (``client.messages.send`` / ``edit``) instead of
importing the REST client, so it works with ``AsyncAnarchyClient``, with a test double, or with any
application wrapper that has the same two methods.

Replies are **idempotent per event**: the Idempotency-Key of ``ctx.reply`` is derived from the event id
and a per-context counter. Events are delivered at least once, so a redelivered ``!ping`` would otherwise
post a second "pong"; with the key, the server (which remembers a key for 10 minutes) returns the first
message instead. Disable with ``CommandApp(idempotent_replies=False)``.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, Protocol, runtime_checkable

from AnarchyBots.commands.errors import CommandError

if TYPE_CHECKING:
    from collections.abc import Sequence

    from AnarchyBots.commands.app import CommandApp
    from AnarchyBots.commands.command import Command
    from AnarchyBots.events.types import InteractionEvent, MessageLikeEvent
    from AnarchyBots.models import MessageAuthor, User

__all__ = ["CommandClient", "CommandContext", "InteractionContext", "MessagesAPI"]


@runtime_checkable
class MessagesAPI(Protocol):
    """The two ``client.messages`` operations the framework uses."""

    async def send(
        self,
        thread_id: str,
        content: str | None = None,
        *,
        buttons: Any = None,
        embed: Any = None,
        image: Any = None,
        reply_to: str | None = None,
        idempotency_key: str | None = None,
    ) -> Any: ...

    async def edit(self, thread_id: str, message_id: str, *, remove_buttons: Any = ...) -> Any: ...


@runtime_checkable
class CommandClient(Protocol):
    """Anything with a ``messages`` namespace like ``AsyncAnarchyClient.messages``."""

    @property
    def messages(self) -> MessagesAPI: ...


class _Responder:
    """Reply / send helpers shared by both contexts."""

    __slots__ = ("_replies", "app", "client", "thread_id")

    app: CommandApp
    client: CommandClient | None
    thread_id: str
    _replies: int

    def _event_key(self) -> str | None:
        raise NotImplementedError

    def _quote_id(self) -> str | None:
        raise NotImplementedError

    def _require_client(self) -> CommandClient:
        if self.client is None:
            raise CommandError(
                "This context has no client; pass one to CommandApp(client) or app.set_client()."
            )
        return self.client

    def _key(self) -> str | None:
        if not self.app.idempotent_replies:
            return None
        event_key = self._event_key()
        if not event_key:
            return None
        self._replies += 1
        # <=64 chars of [A-Za-z0-9_-]: "r<n>-<36-char uuid>"
        return f"r{self._replies}-{event_key}"[:64]

    async def _post(
        self,
        content: str | None,
        *,
        buttons: Sequence[Any] | None,
        embed: Any,
        image: Any,
        quote: bool,
    ) -> Any:
        client = self._require_client()
        kwargs: dict[str, Any] = {}
        if buttons:
            kwargs["buttons"] = list(buttons)
        if embed is not None:
            kwargs["embed"] = embed
        if image is not None:
            kwargs["image"] = image
        if quote:
            reply_to = self._quote_id()
            if reply_to:
                kwargs["reply_to"] = reply_to
        key = self._key()
        if key:
            kwargs["idempotency_key"] = key
        return await client.messages.send(self.thread_id, content, **kwargs)

    async def reply(
        self,
        content: str | None = None,
        *,
        buttons: Sequence[Any] | None = None,
        embed: Any = None,
        image: Any = None,
    ) -> Any:
        """Send a message **quoting** the triggering message (``replyMessageId``)."""
        return await self._post(content, buttons=buttons, embed=embed, image=image, quote=True)

    async def send(
        self,
        content: str | None = None,
        *,
        buttons: Sequence[Any] | None = None,
        embed: Any = None,
        image: Any = None,
    ) -> Any:
        """Send a message to the same chat without quoting anything."""
        return await self._post(content, buttons=buttons, embed=embed, image=image, quote=False)


class CommandContext(_Responder):
    """Everything a command handler needs about one invocation.

    Attributes:
        app: The :class:`CommandApp` running the command.
        event: The ``message`` event (never an edited one unless ``run_on_edit``).
        client: The bound :class:`CommandClient` (``None`` if the app has none).
        command: The resolved :class:`Command` (a subcommand for ``!mod warn``).
        prefix: The prefix that invoked it (``""`` when the server parsed it and the app has none).
        invoked_with: The name as typed (case-folded), may be an alias.
        raw_args: Text after the command name (after any subcommand names), untouched.
        tokens: The tokenized arguments (strings).
        args: The converted arguments passed to the handler (filled before it runs).
        state: A free dict for middleware / hooks (per invocation, never shared).
    """

    __slots__ = (
        "args",
        "command",
        "event",
        "invoked_with",
        "prefix",
        "raw_args",
        "state",
        "tokens",
    )

    def __init__(
        self,
        *,
        app: CommandApp,
        event: MessageLikeEvent,
        client: CommandClient | None,
        command: Command,
        prefix: str,
        invoked_with: str,
        raw_args: str,
        tokens: tuple[str, ...],
    ) -> None:
        self.app = app
        self.event = event
        self.client = client
        self.thread_id = event.thread_id
        self.command = command
        self.prefix = prefix
        self.invoked_with = invoked_with
        self.raw_args = raw_args
        self.tokens = tokens
        self.args: tuple[Any, ...] = ()
        self.state: dict[str, Any] = {}
        self._replies = 0

    def _event_key(self) -> str | None:
        return self.event.event_id

    def _quote_id(self) -> str | None:
        return self.event.message.message_id

    @property
    def message_id(self) -> str:
        """Id of the triggering message."""
        return self.event.message.message_id

    @property
    def bot_id(self) -> str:
        """The bot the event was addressed to (verified event body)."""
        return self.event.bot_id

    @property
    def author(self) -> MessageAuthor:
        """The author as stated by the **server-signed event** (``uid``, ``nickname``, ``role``, ``level``).

        ``author.role`` is the community role (100 Agent, 101 leader, 102 curator) or ``None`` for
        non-members. It is the only trustworthy source of a role: never derive one from message text.
        """
        return self.event.message.author

    @property
    def command_name(self) -> str:
        """The canonical qualified command name (``"mod warn"``): a registered, low-cardinality value."""
        return self.command.qualified_name

    def __repr__(self) -> str:
        return f"CommandContext(command={self.command_name!r}, thread={self.thread_id!r})"


class InteractionContext(_Responder):
    """Everything a button handler needs about one press.

    A press carries **no role**: ``user`` has only ``uid`` and ``nickname``. Anything privileged must be
    authorized through an :class:`~AnarchyBots.commands.interactions.InteractionAuthorizer`.

    Attributes:
        route: The registered button pattern that matched (``"vote-*"``).
        button_id: The pressed button's id as received (untrusted input: validate before use).
        suffix: For a ``prefix*`` route, the part of ``button_id`` after the prefix, else ``""``.
        label: The pressed button's label as delivered.
        message_id: The bot message the button belongs to.
        user: Who pressed it (uid + nickname).
    """

    __slots__ = ("button_id", "event", "label", "route", "state", "suffix")

    def __init__(
        self,
        *,
        app: CommandApp,
        event: InteractionEvent,
        client: CommandClient | None,
        route: str,
        suffix: str,
    ) -> None:
        self.app = app
        self.event = event
        self.client = client
        self.thread_id = event.thread_id
        self.route = route
        self.button_id = event.button_id
        self.suffix = suffix
        self.label = event.label
        self.state: dict[str, Any] = {}
        self._replies = 0

    def _event_key(self) -> str | None:
        return self.event.event_id

    def _quote_id(self) -> str | None:
        return self.event.message_id

    @property
    def message_id(self) -> str:
        """Id of the bot message whose button was pressed."""
        return self.event.message_id

    @property
    def user(self) -> User:
        """The presser (``uid``, ``nickname``); **no role** is available."""
        return self.event.user

    @property
    def bot_id(self) -> str:
        return self.event.bot_id

    async def remove_buttons(self, ids: Sequence[str] | None = None) -> Any:
        """Remove all buttons (``ids=None``) or the listed ones from the pressed message.

        Removing buttons is allowed at any time upstream (only text editing has a 15-minute window).
        """
        client = self._require_client()
        remove: bool | list[str] = True if ids is None else list(ids)
        return await client.messages.edit(self.thread_id, self.message_id, remove_buttons=remove)

    def __repr__(self) -> str:
        return f"InteractionContext(route={self.route!r}, thread={self.thread_id!r})"
