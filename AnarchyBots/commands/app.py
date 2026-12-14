"""The command application: routing, permissions, cooldowns, hooks, errors, help and buttons.

Invocation pipeline for one ``message`` event (documented in ``docs/commands.md``)::

    event ─▶ detect command (server-parsed ``event.command`` first, else text with the configured prefixes)
          ─▶ resolve command / subcommand (case-insensitive names and aliases)
          ─▶ command middleware (onion, registration order in / reverse out)
               ─▶ permissions  (app default → group → command; ALL must allow; fail closed)
               ─▶ argument conversion (typed; UsageError with generated usage)
               ─▶ cooldowns    (consumed only after permissions and arguments passed)
               ─▶ before_invoke hooks ─▶ handler ─▶ after_invoke hooks (always run once the handler started)
          ─▶ errors: command handler → global handlers → default reply (usage/cooldown/denied) or re-raise

Unexpected handler exceptions are **re-raised** after the error handlers had their chance, so the event
dispatcher reports them through its own error hooks (and applies its failure policy). Expected errors
(usage, cooldown, permission) are answered with a short message instead; those replies are best-effort.

Nothing here derives authority from chat text: roles come from the signed event's ``author.role`` only.
Handlers run inline on the dispatcher's lane for the chat, so a slow command delays later events of the
same chat (the dispatcher's ``handler_timeout`` bounds it).
"""

from __future__ import annotations

import asyncio
import inspect
import logging
import math
from typing import TYPE_CHECKING, Any, Final, Protocol, TypeVar

from AnarchyBots.commands.command import Command, Group
from AnarchyBots.commands.context import CommandClient, CommandContext, InteractionContext
from AnarchyBots.commands.converters import bind_arguments
from AnarchyBots.commands.cooldown import Cooldown, CooldownTracker, as_cooldowns
from AnarchyBots.commands.errors import (
    CommandPermissionError,
    CommandRegistrationError,
    CooldownError,
    InteractionDeniedError,
    UsageError,
)
from AnarchyBots.commands.help import (
    HelpEntry,
    HelpFormatter,
    TextHelpFormatter,
    describe_cooldown,
)
from AnarchyBots.commands.interactions import ButtonRoute, ButtonRouter
from AnarchyBots.commands.parser import (
    NAME_RE,
    Tokens,
    normalize_prefixes,
    parse_invocation,
    tokenize,
)
from AnarchyBots.commands.permissions import PermissionDecision, evaluate_policy
from AnarchyBots.events.types import (
    InteractionEvent,
    MessageEditedEvent,
    MessageEvent,
    MessageLikeEvent,
)
from AnarchyBots.middleware.core import MiddlewareStack
from AnarchyBots.utils.clock import Clock, SystemClock

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator, Sequence

    from AnarchyBots.events.types import Event
    from AnarchyBots.middleware.core import AsyncHandler, AsyncMiddleware

__all__ = ["DEFAULT_NOTICE_COOLDOWNS", "CommandApp", "CommandMessages", "DispatcherLike"]

_LOG: Final = logging.getLogger("AnarchyBots.commands")

DEFAULT_NOTICE_COOLDOWNS: Final = (Cooldown(1, 10.0, "user"), Cooldown(10, 60.0, "chat"))
"""How often the app may post an *automatic failure notice* (denied / usage error / cooldown / internal
error): at most one per user per 10 s and ten per chat per minute. Without it any chat member could make
the bot reply to every refused command (those paths run before cooldown accounting) and burn the bot's
``bot-send`` / ``bot-thread`` quota. The command itself is still refused every time; only the *reply* is
dropped."""
F = TypeVar("F", bound="Callable[..., Any]")


class DispatcherLike(Protocol):
    """The slice of ``EventDispatcher`` that :meth:`CommandApp.attach` needs."""

    def add_handler(self, handler: Any, *types: str, filter: Any = None) -> Any: ...  # noqa: A002

    def remove_handler(self, registration: Any) -> bool: ...


class CommandMessages:
    """User-facing texts (override to localise). ``{placeholders}`` are filled with ``str.format``."""

    __slots__ = (
        "cooldown",
        "denied",
        "interaction_denied",
        "internal_error",
        "unknown_subcommand",
        "usage",
    )

    def __init__(
        self,
        *,
        usage: str = "{error}\nUsage: {usage}",
        cooldown: str = "Please wait {seconds} s before using this again.",
        denied: str = "You are not allowed to use this command.",
        interaction_denied: str = "You are not allowed to use this button.",
        unknown_subcommand: str = "Unknown subcommand. Available: {choices}",
        internal_error: str | None = None,
    ) -> None:
        self.usage = usage
        self.cooldown = cooldown
        self.denied = denied
        self.interaction_denied = interaction_denied
        self.unknown_subcommand = unknown_subcommand
        self.internal_error = internal_error


async def _maybe_await(value: Any) -> Any:
    if inspect.isawaitable(value):
        return await value
    return value


class CommandApp:
    """Registers commands/buttons and runs them for events.

    Args:
        client: Anything with ``messages.send`` / ``messages.edit`` (``AsyncAnarchyClient``, a test
            double). May be provided later with :meth:`set_client`.
        prefixes: Prefixes used to parse text the server did **not** parse (each 1-3 of
            ``! $ % & * + - = ~ > ;``). Upstream's own ``event.command`` always wins when present.
        enable_slash_style: Also accept ``/`` and ``\\`` as *application-level* text prefixes. This is
            plain text parsing, not native slash-command registration, and only sees text the bot
            actually receives.
        run_on_edit: Run commands for ``message.edited`` too (default off: upstream warns an edited
            command would run twice).
        help_command: Register the built-in ``help`` command (a user command named ``help`` replaces it).
        permissions: A policy (or list) applied to **every** command, ANDed with group/command ones.
        interaction_authorizer: Default authorizer for ``privileged`` buttons.
        idempotent_replies: Derive Idempotency-Keys for ``ctx.reply`` from the event id so a redelivered
            event does not post twice.
        bot_id: If set, events addressed to another bot are ignored (defense in depth).
    """

    def __init__(
        self,
        client: CommandClient | None = None,
        *,
        prefixes: Sequence[str] = ("!",),
        enable_slash_style: bool = False,
        run_on_edit: bool = False,
        help_command: bool = True,
        help_formatter: HelpFormatter | None = None,
        messages: CommandMessages | None = None,
        permissions: Any = None,
        interaction_authorizer: Any = None,
        idempotent_replies: bool = True,
        reply_on_usage_error: bool = True,
        reply_on_cooldown: bool = True,
        reply_on_denied: bool = True,
        reply_on_interaction_denied: bool = False,
        clock: Clock | None = None,
        logger: logging.Logger | None = None,
        cooldown_max_keys: int = 10_000,
        bot_id: str | None = None,
        notice_cooldowns: Any = DEFAULT_NOTICE_COOLDOWNS,
    ) -> None:
        self.client: CommandClient | None = client
        self.prefixes = normalize_prefixes(prefixes, enable_slash_style=enable_slash_style)
        self.enable_slash_style = enable_slash_style
        self.run_on_edit = run_on_edit
        self.idempotent_replies = idempotent_replies
        self.reply_on_usage_error = reply_on_usage_error
        self.reply_on_cooldown = reply_on_cooldown
        self.reply_on_denied = reply_on_denied
        self.reply_on_interaction_denied = reply_on_interaction_denied
        self.messages = messages if messages is not None else CommandMessages()
        self.help_formatter: HelpFormatter = (
            help_formatter if help_formatter is not None else TextHelpFormatter()
        )
        self.interaction_authorizer = interaction_authorizer
        self.bot_id = bot_id
        self._log = logger if logger is not None else _LOG
        self._clock: Clock = clock if clock is not None else SystemClock()

        self._root = Group(None, _root=True, permissions=permissions)
        self._buttons = ButtonRouter()
        self._cooldowns = CooldownTracker(max_keys=cooldown_max_keys, clock=self._clock)
        # A separate, equally bounded table: a flood of notices must never evict real cooldowns.
        self._notice_limits = as_cooldowns(notice_cooldowns)
        self._notices = CooldownTracker(max_keys=cooldown_max_keys, clock=self._clock)
        self._before: list[Callable[[CommandContext], Any]] = []
        self._after: list[Callable[[CommandContext], Any]] = []
        self._error_handlers: list[Callable[[Any, BaseException], Any]] = []
        self._unknown_handlers: list[Callable[[MessageLikeEvent, str], Any]] = []
        self._denied_handlers: list[Callable[[InteractionContext, PermissionDecision], Any]] = []
        self._registrations: dict[int, Any] = {}

        self.middleware: MiddlewareStack[CommandContext, None] = MiddlewareStack()
        """Command middleware ``async def mw(ctx, call_next)`` (see :meth:`use`)."""
        self.interaction_middleware: MiddlewareStack[InteractionContext, None] = MiddlewareStack()
        """Button middleware ``async def mw(ctx, call_next)`` (see :meth:`use_interaction`)."""
        self._run_command: AsyncHandler[CommandContext, None] = self.middleware.bind(self._invoke)
        self._run_interaction: AsyncHandler[InteractionContext, None] = (
            self.interaction_middleware.bind(self._invoke_interaction)
        )

        if help_command:
            self._root.add_command(
                Command(
                    _help_command,
                    name="help",
                    description="Show the commands you can use, or details of one",
                    cooldown=Cooldown(1, 2.0, "user"),
                    builtin=True,
                )
            )

    # ------------------------------------------------------------------ configuration
    def set_client(self, client: CommandClient | None) -> None:
        """Bind (or replace) the client used by ``ctx.reply`` / ``ctx.send``."""
        self.client = client

    def use(self, middleware: AsyncMiddleware[CommandContext, None]) -> None:
        """Add command middleware: ``async def mw(ctx, call_next)`` (outermost = first added)."""
        self.middleware.add(middleware)

    def use_interaction(self, middleware: AsyncMiddleware[InteractionContext, None]) -> None:
        """Add button middleware: ``async def mw(ctx, call_next)``."""
        self.interaction_middleware.add(middleware)

    def before_invoke(self, fn: F) -> F:
        """``@app.before_invoke``: ``async def hook(ctx)`` runs before every command handler.

        An exception aborts the invocation (the handler does not run).
        """
        self._before.append(fn)
        return fn

    def after_invoke(self, fn: F) -> F:
        """``@app.after_invoke``: ``async def hook(ctx)`` runs after a handler (even if it failed).

        Hook exceptions are logged, never raised.
        """
        self._after.append(fn)
        return fn

    def error_handler(self, fn: F) -> F:
        """``@app.error_handler``: ``async def h(ctx, error) -> bool | None`` for command and button errors.

        Return ``True`` if you handled the error (nothing else happens); anything else lets the next
        handler / the default behaviour run. Handlers see every error, including usage, cooldown and
        permission errors.
        """
        self._error_handlers.append(fn)
        return fn

    def on_unknown_command(self, fn: F) -> F:
        """``@app.on_unknown_command``: ``async def h(event, name)`` for unrecognised command names.

        Silent by default (a bot that answers every unknown ``!word`` is a spam machine).
        """
        self._unknown_handlers.append(fn)
        return fn

    def on_interaction_denied(self, fn: F) -> F:
        """``@app.on_interaction_denied``: ``async def h(ctx, decision)`` after an unauthorized press."""
        self._denied_handlers.append(fn)
        return fn

    # ------------------------------------------------------------------ registration
    def command(
        self,
        name: str | None = None,
        *,
        aliases: Sequence[str] = (),
        description: str | None = None,
        usage: str | None = None,
        cooldown: Any = None,
        permissions: Any = None,
        hidden: bool = False,
    ) -> Callable[[Callable[..., Any]], Command]:
        """``@app.command("ping", aliases=["p"], cooldown=Cooldown(1, 5), permissions=require_staff())``."""
        return self._root.command(
            name,
            aliases=aliases,
            description=description,
            usage=usage,
            cooldown=cooldown,
            permissions=permissions,
            hidden=hidden,
        )

    def group(
        self,
        name: str | None = None,
        *,
        aliases: Sequence[str] = (),
        description: str | None = None,
        usage: str | None = None,
        cooldown: Any = None,
        permissions: Any = None,
        hidden: bool = False,
    ) -> Callable[[Callable[..., Any]], Group]:
        """``@app.group("mod")`` then ``@mod.command("warn")`` registers ``!mod warn``."""
        return self._root.group(
            name,
            aliases=aliases,
            description=description,
            usage=usage,
            cooldown=cooldown,
            permissions=permissions,
            hidden=hidden,
        )

    def add_command(self, command: Command) -> Command:
        """Register a pre-built :class:`Command` / :class:`Group`."""
        return self._root.add_command(command)

    def remove_command(self, name: str) -> Command | None:
        """Unregister a top-level command by name or alias."""
        return self._root.remove_command(name)

    @property
    def commands(self) -> tuple[Command, ...]:
        """The distinct top-level commands."""
        return self._root.commands

    def walk_commands(self) -> Iterator[Command]:
        """Every command and subcommand, depth first."""
        return self._root.walk()

    def get_command(self, path: str) -> Command | None:
        """Look up ``"ping"`` or ``"mod warn"`` (names and aliases, case-insensitive)."""
        node: Command = self._root
        for part in path.split():
            if not isinstance(node, Group):
                return None
            nxt = node.get(part)
            if nxt is None:
                return None
            node = nxt
        return None if node is self._root else node

    def button(
        self,
        pattern: str,
        *,
        privileged: bool = False,
        authorizer: Any = None,
    ) -> Callable[[F], F]:
        """``@app.button("again")`` / ``@app.button("vote-*")``: route button presses.

        ``async def handler(ctx: InteractionContext)``. Routes are public unless ``privileged=True``,
        which requires an authorizer (here or ``CommandApp(interaction_authorizer=...)``): a press
        carries no role, so there is nothing to check without one (see
        :mod:`AnarchyBots.commands.interactions`).
        """

        def decorator(fn: F) -> F:
            self._buttons.add(ButtonRoute(pattern, fn, privileged, authorizer))
            return fn

        return decorator

    def validate(self) -> None:
        """Raise :class:`CommandRegistrationError` for a misconfiguration (called by :meth:`attach`)."""
        for route in self._buttons.routes():
            if (
                route.privileged
                and route.authorizer is None
                and self.interaction_authorizer is None
            ):
                raise CommandRegistrationError(
                    f"button route {route.pattern!r} is privileged but no InteractionAuthorizer is "
                    "configured: button presses carry no role, so it would always be denied"
                )

    # ------------------------------------------------------------------ attaching
    def attach(self, dispatcher: DispatcherLike) -> Any:
        """Register this app on an ``EventDispatcher`` (``message``, ``interaction`` and, if
        ``run_on_edit``, ``message.edited``). Returns the registration (pass to :meth:`detach`)."""
        self.validate()
        if self.bot_id is None:
            adopted = getattr(dispatcher, "bot_id", None)
            if isinstance(adopted, str) and adopted:
                self.bot_id = adopted
        types = ["message", "interaction"]
        if self.run_on_edit:
            types.append("message.edited")
        registration = dispatcher.add_handler(self.handle_event, *types)
        self._registrations[id(dispatcher)] = registration
        return registration

    def detach(self, dispatcher: DispatcherLike) -> bool:
        """Undo :meth:`attach`; returns whether the app was attached."""
        registration = self._registrations.pop(id(dispatcher), None)
        if registration is None:
            return False
        return dispatcher.remove_handler(registration)

    # ------------------------------------------------------------------ entry points
    async def handle_event(self, event: Event) -> None:
        """Dispatcher handler: route a ``message`` / ``message.edited`` / ``interaction`` event."""
        if isinstance(event, InteractionEvent):
            await self.process_interaction(event)
        elif isinstance(event, (MessageEvent, MessageEditedEvent)):
            await self.process_message(event)

    async def process_message(self, event: MessageLikeEvent) -> bool:
        """Run the command in ``event`` if there is one. Returns ``True`` if a command was dispatched."""
        if isinstance(event, MessageEditedEvent) and not self.run_on_edit:
            return False
        if self.bot_id is not None and event.bot_id and event.bot_id != self.bot_id:
            self._log.warning("ignoring a command event addressed to a different bot")
            return False
        found = self._extract(event)
        if found is None:
            return False
        prefix, name, rest = found
        top = self._root.get(name)
        if top is None:
            await self._notify_unknown(event, name)
            return False
        try:
            tokens = tokenize(rest)
        except UsageError as exc:
            ctx = self._make_context(
                event=event, command=top, prefix=prefix, invoked_with=name, raw_args=rest, tokens=()
            )
            await self._fail(ctx, exc)
            return True
        command, consumed, unknown = self._descend(top, tokens)
        sub_tokens = Tokens(tokens.text, tokens.values[consumed:], tokens.starts[consumed:])
        ctx = self._make_context(
            event=event,
            command=command,
            prefix=prefix,
            invoked_with=name,
            raw_args=sub_tokens.rest_from(0),
            tokens=sub_tokens.values,
        )
        ctx.state["tokens"] = sub_tokens
        if unknown is not None:
            ctx.state["unknown_subcommand"] = unknown
        try:
            await self._run_command(ctx)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            await self._fail(ctx, exc)
        return True

    async def process_interaction(self, event: InteractionEvent) -> bool:
        """Route a button press. Returns ``True`` if a route matched."""
        if self.bot_id is not None and event.bot_id and event.bot_id != self.bot_id:
            self._log.warning("ignoring an interaction addressed to a different bot")
            return False
        resolved = self._buttons.resolve(event.button_id)
        if resolved is None:
            return False
        route, suffix = resolved
        ctx = InteractionContext(
            app=self, event=event, client=self.client, route=route.pattern, suffix=suffix
        )
        ctx.state["route"] = route
        try:
            await self._run_interaction(ctx)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            await self._fail(ctx, exc)
        return True

    # ------------------------------------------------------------------ detection / resolution
    def _extract(self, event: MessageLikeEvent) -> tuple[str, str, str] | None:
        """``(prefix, name, rest)`` for a command in ``event``; ``None`` if it is not one."""
        info = event.command
        content = event.message.content
        if info is not None:
            name = info.name.casefold()
            if NAME_RE.fullmatch(name) is None:
                return None
            index = content.casefold().find(name)
            prefix = (
                content[:index] if 0 < index <= 3 else (self.prefixes[0] if self.prefixes else "")
            )
            return prefix, name, info.text
        parsed = parse_invocation(content, self.prefixes)
        if parsed is None:
            return None
        return parsed.prefix, parsed.name, parsed.rest

    def _descend(self, top: Command, tokens: Tokens) -> tuple[Command, int, str | None]:
        """Walk into subcommands: ``(command, tokens consumed, unknown subcommand name)``."""
        command = top
        consumed = 0
        while isinstance(command, Group) and consumed < len(tokens):
            child = command.get(tokens.values[consumed])
            if child is None:
                return command, consumed, tokens.values[consumed]
            command = child
            consumed += 1
        return command, consumed, None

    def _make_context(
        self,
        *,
        event: MessageLikeEvent,
        command: Command,
        prefix: str,
        invoked_with: str,
        raw_args: str,
        tokens: tuple[str, ...],
    ) -> CommandContext:
        ctx = CommandContext(
            app=self,
            event=event,
            client=self.client,
            command=command,
            prefix=prefix,
            invoked_with=invoked_with,
            raw_args=raw_args,
            tokens=tokens,
        )
        ctx.state["tokens"] = Tokens(raw_args, tokens, ())
        return ctx

    async def _notify_unknown(self, event: MessageLikeEvent, name: str) -> None:
        for handler in tuple(self._unknown_handlers):
            try:
                await _maybe_await(handler(event, name))
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                self._log.warning("unknown-command handler raised %s", type(exc).__name__)

    # ------------------------------------------------------------------ the invocation pipeline
    async def _permitted(self, command: Command, ctx: Any) -> PermissionDecision:
        # effective_policies() walks up to the root container, which holds the app-wide default.
        for policy in command.effective_policies():
            decision = await evaluate_policy(policy, ctx, logger=self._log)
            if not decision.allowed:
                return decision
        return PermissionDecision.allow()

    async def _invoke(self, ctx: CommandContext) -> None:
        command = ctx.command
        decision = await self._permitted(command, ctx)
        if not decision.allowed:
            raise CommandPermissionError(self.messages.denied, reason=decision.reason)
        prefix = ctx.prefix or (self.prefixes[0] if self.prefixes else "")
        unknown = ctx.state.get("unknown_subcommand")
        if unknown is not None and isinstance(command, Group):
            choices = ", ".join(c.name for c in command.commands if not c.hidden) or "-"
            raise UsageError(
                self.messages.unknown_subcommand.format(choices=choices),
                usage=command.usage(prefix),
            )
        if isinstance(command, Group) and command.callback is None:
            await self._send_group_help(ctx, command, prefix)
            return
        tokens: Tokens = ctx.state["tokens"]
        try:
            args = await bind_arguments(command.params, tokens, ctx)
        except UsageError as exc:
            if exc.usage is None:
                exc.usage = command.usage(prefix)
            raise
        pairs = self._cooldown_keys(command, ctx)
        if pairs:
            self._cooldowns.acquire(pairs, command.qualified_name)
        ctx.args = tuple(args)
        for hook in tuple(self._before):
            await _maybe_await(hook(ctx))
        try:
            await command(ctx, *args)
        finally:
            await self._run_after(ctx)

    def _cooldown_keys(self, command: Command, ctx: CommandContext) -> list[tuple[Cooldown, str]]:
        pairs: list[tuple[Cooldown, str]] = []
        for cooldown in command.cooldowns:
            if cooldown.scope == "user":
                key = ctx.author.uid
            elif cooldown.scope == "chat":
                key = ctx.thread_id
            else:
                key = "bot"
            pairs.append((cooldown, key))
        return pairs

    async def _run_after(self, ctx: CommandContext) -> None:
        for hook in tuple(self._after):
            try:
                await _maybe_await(hook(ctx))
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                self._log.warning("after_invoke hook raised %s", type(exc).__name__)

    async def _invoke_interaction(self, ctx: InteractionContext) -> None:
        route: ButtonRoute = ctx.state["route"]
        if route.privileged:
            authorizer = (
                route.authorizer if route.authorizer is not None else self.interaction_authorizer
            )
            if authorizer is None:
                self._log.error(
                    "privileged button route %r has no authorizer; denying (fail closed)",
                    route.pattern,
                )
                decision = PermissionDecision.deny("no authorizer configured")
            else:
                decision = await evaluate_policy(authorizer, ctx, logger=self._log)
            if not decision.allowed:
                ctx.state["decision"] = decision
                raise InteractionDeniedError(
                    self.messages.interaction_denied, reason=decision.reason
                )
        await _maybe_await(route.handler(ctx))

    # ------------------------------------------------------------------ error handling
    async def _fail(self, ctx: Any, exc: Exception) -> None:
        """Run error handlers, then the default behaviour. Re-raises unexpected errors."""
        handlers: list[Callable[[Any, BaseException], Any]] = []
        command = getattr(ctx, "command", None)
        if command is not None and command.error_handler is not None:
            handlers.append(command.error_handler)
        handlers.extend(self._error_handlers)
        for handler in handlers:
            try:
                if await _maybe_await(handler(ctx, exc)) is True:
                    return
            except asyncio.CancelledError:
                raise
            except Exception as handler_exc:
                self._log.warning("error handler raised %s", type(handler_exc).__name__)
        await self._default_failure(ctx, exc)

    async def _default_failure(self, ctx: Any, exc: Exception) -> None:
        text: str | None = None
        if isinstance(exc, UsageError):
            if self.reply_on_usage_error:
                usage = exc.usage or ""
                text = self.messages.usage.format(error=str(exc), usage=usage).strip()
        elif isinstance(exc, CooldownError):
            if self.reply_on_cooldown:
                text = self.messages.cooldown.format(seconds=math.ceil(exc.retry_after * 10) / 10)
        elif isinstance(exc, InteractionDeniedError):
            # NB: not ``... or deny()``: a PermissionDecision is falsy exactly when it is a denial.
            decision = ctx.state.get("decision")
            if decision is None:
                decision = PermissionDecision.deny()
            await self._notify_denied(ctx, decision)
            if self.reply_on_interaction_denied:
                text = self.messages.interaction_denied
        elif isinstance(exc, CommandPermissionError):
            if self.reply_on_denied:
                text = self.messages.denied
        else:
            name = getattr(ctx, "command_name", None) or getattr(ctx, "route", "?")
            self._log.error("command %s failed with %s", name, type(exc).__name__)
            if self.messages.internal_error:
                await self._safe_reply(ctx, self.messages.internal_error)
            raise exc
        if text:
            await self._safe_reply(ctx, text)

    async def _notify_denied(self, ctx: InteractionContext, decision: PermissionDecision) -> None:
        for handler in tuple(self._denied_handlers):
            try:
                await _maybe_await(handler(ctx, decision))
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                self._log.warning("interaction-denied handler raised %s", type(exc).__name__)

    def _notice_allowed(self, ctx: Any) -> bool:
        """Whether an automatic failure notice may be posted now (see ``DEFAULT_NOTICE_COOLDOWNS``)."""
        if not self._notice_limits:
            return True
        who = getattr(ctx, "author", None) or getattr(ctx, "user", None)
        uid = getattr(who, "uid", None)
        user_key = uid if isinstance(uid, str) else "?"
        thread = getattr(ctx, "thread_id", None)
        chat_key = thread if isinstance(thread, str) else "?"
        pairs = [(c, chat_key if c.scope == "chat" else user_key) for c in self._notice_limits]
        try:
            self._notices.acquire(pairs, "notice")
        except CooldownError:
            return False
        return True

    async def _safe_reply(self, ctx: Any, text: str) -> None:
        if not self._notice_allowed(ctx):
            self._log.debug("failure notice suppressed (throttled)")
            return
        try:
            await ctx.reply(text[:2000])
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            self._log.warning("could not send a command reply (%s)", type(exc).__name__)

    # ------------------------------------------------------------------ help
    async def _entries(self, ctx: CommandContext, group: Group, prefix: str) -> list[HelpEntry]:
        entries: list[HelpEntry] = []
        for command in group.commands:
            if command.hidden:
                continue
            if not (await self._permitted(command, ctx)).allowed:
                continue
            entries.append(self._entry(command, prefix))
        return entries

    def _entry(self, command: Command, prefix: str) -> HelpEntry:
        subs = (
            tuple(c.name for c in command.commands if not c.hidden)
            if isinstance(command, Group)
            else ()
        )
        return HelpEntry(
            name=command.qualified_name,
            usage=command.usage(prefix),
            description=command.description,
            aliases=command.aliases,
            subcommands=subs,
            cooldown=describe_cooldown(command.cooldowns[0]) if command.cooldowns else None,
        )

    async def _send_help_message(self, ctx: CommandContext, message: Any) -> None:
        await ctx.reply(message.content, embed=message.embed)

    async def _send_group_help(self, ctx: CommandContext, group: Group, prefix: str) -> None:
        message = self.help_formatter.format_command(self._entry(group, prefix), prefix=prefix)
        await self._send_help_message(ctx, message)

    async def show_help(self, ctx: CommandContext, path: Sequence[str]) -> None:
        prefix = ctx.prefix or (self.prefixes[0] if self.prefixes else "")
        if not path:
            entries = await self._entries(ctx, self._root, prefix)
            await self._send_help_message(
                ctx, self.help_formatter.format_index(entries, prefix=prefix)
            )
            return
        target = self.get_command(" ".join(path))
        if target is None or not (await self._permitted(target, ctx)).allowed:
            await self._send_help_message(
                ctx, self.help_formatter.format_not_found(" ".join(path)[:32], prefix=prefix)
            )
            return
        entry = self._entry(target, prefix)
        if isinstance(target, Group):
            visible = [
                sub.name
                for sub in target.commands
                if not sub.hidden and (await self._permitted(sub, ctx)).allowed
            ]
            entry = HelpEntry(
                entry.name,
                entry.usage,
                entry.description,
                entry.aliases,
                tuple(visible),
                entry.cooldown,
            )
        await self._send_help_message(ctx, self.help_formatter.format_command(entry, prefix=prefix))


async def _help_command(ctx: CommandContext, *path: str) -> None:
    """Show the commands you can use, or details of one."""
    await ctx.app.show_help(ctx, path)
