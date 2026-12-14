"""Optional command framework (WP-012): commands, groups, typed arguments, cooldowns, permissions, buttons.

Quick start::

    from AnarchyBot.commands import CommandApp, Cooldown, require_staff

    app = CommandApp(client)                      # client: anything with messages.send/edit

    @app.command("ping", cooldown=Cooldown(1, 5))
    async def ping(ctx):
        await ctx.reply("Pong!")

    @app.command("warn", permissions=require_staff())
    async def warn(ctx, target: str, reason: RestText = "no reason"):
        ...

    app.attach(dispatcher)                        # an EventDispatcher; handles message + interaction

Security model (fail closed, see ``docs/commands.md``): roles come only from the signed event's
``author.role``; button presses carry no role, so privileged buttons need an ``InteractionAuthorizer``.
This is **application-side** parsing and routing, not native Anarchy slash-command registration.
"""

from __future__ import annotations

from AnarchyBot.commands.app import (
    DEFAULT_NOTICE_COOLDOWNS,
    CommandApp,
    CommandMessages,
    DispatcherLike,
)
from AnarchyBot.commands.command import Command, Group
from AnarchyBot.commands.context import (
    CommandClient,
    CommandContext,
    InteractionContext,
    MessagesAPI,
)
from AnarchyBot.commands.converters import Converter, Param, Rest, RestText
from AnarchyBot.commands.cooldown import Cooldown, CooldownScope, CooldownTracker
from AnarchyBot.commands.errors import (
    CommandError,
    CommandPermissionError,
    CommandRegistrationError,
    CooldownError,
    InteractionDeniedError,
    UsageError,
)
from AnarchyBot.commands.help import (
    EmbedHelpFormatter,
    HelpEntry,
    HelpFormatter,
    HelpMessage,
    TextHelpFormatter,
)
from AnarchyBot.commands.interactions import (
    AllowListAuthorizer,
    ButtonRoute,
    ButtonRouter,
    InteractionAuthorizer,
    MessageOwnerRegistry,
    OwnerAuthorizer,
    is_valid_button_id,
)
from AnarchyBot.commands.parser import (
    ParsedInvocation,
    Tokens,
    normalize_prefixes,
    parse_invocation,
    quote_token,
    tokenize,
)
from AnarchyBot.commands.permissions import (
    AllOf,
    AllowAll,
    AllowUsers,
    AnyOf,
    DenyAll,
    PermissionDecision,
    PermissionPolicy,
    RequireRoles,
    RequireStaff,
    all_of,
    allow_users,
    any_of,
    evaluate_policy,
    require_roles,
    require_staff,
)

__all__ = [
    "DEFAULT_NOTICE_COOLDOWNS",
    "AllOf",
    "AllowAll",
    "AllowListAuthorizer",
    "AllowUsers",
    "AnyOf",
    "ButtonRoute",
    "ButtonRouter",
    "Command",
    "CommandApp",
    "CommandClient",
    "CommandContext",
    "CommandError",
    "CommandMessages",
    "CommandPermissionError",
    "CommandRegistrationError",
    "Converter",
    "Cooldown",
    "CooldownError",
    "CooldownScope",
    "CooldownTracker",
    "DenyAll",
    "DispatcherLike",
    "EmbedHelpFormatter",
    "Group",
    "HelpEntry",
    "HelpFormatter",
    "HelpMessage",
    "InteractionAuthorizer",
    "InteractionContext",
    "InteractionDeniedError",
    "MessageOwnerRegistry",
    "MessagesAPI",
    "OwnerAuthorizer",
    "Param",
    "ParsedInvocation",
    "PermissionDecision",
    "PermissionPolicy",
    "RequireRoles",
    "RequireStaff",
    "Rest",
    "RestText",
    "TextHelpFormatter",
    "Tokens",
    "UsageError",
    "all_of",
    "allow_users",
    "any_of",
    "evaluate_policy",
    "is_valid_button_id",
    "normalize_prefixes",
    "parse_invocation",
    "quote_token",
    "require_roles",
    "require_staff",
    "tokenize",
]
