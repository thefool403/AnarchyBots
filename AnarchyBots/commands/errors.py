"""Errors of the command framework.

All of them derive from :class:`~AnarchyBots.exceptions.AnarchyError`, so ``str(exc)`` is always
secret-redacted. None of them ever contains the text a user typed (only argument *names* and limits), so
they are safe to log and to echo back to the chat.
"""

from __future__ import annotations

from AnarchyBots.exceptions import AnarchyError, ConfigurationError

__all__ = [
    "CommandError",
    "CommandPermissionError",
    "CommandRegistrationError",
    "CooldownError",
    "InteractionDeniedError",
    "UsageError",
]


class CommandError(AnarchyError):
    """Base class of errors raised while *running* a command."""


class CommandRegistrationError(CommandError, ConfigurationError):
    """The command / group / button route cannot be registered (duplicate name, bad signature, ...).

    Raised at decoration time or by ``CommandApp.validate()`` so mistakes surface at start-up, never
    in front of a user.
    """


class UsageError(CommandError):
    """The user's input does not fit the command (missing / invalid / too many arguments).

    Attributes:
        usage: The generated usage line (``"!ban <user> [reason...]"``), if known.
        argument: Name of the offending argument, if any. The offending *value* is never stored.
    """

    def __init__(
        self,
        message: str = "",
        *,
        usage: str | None = None,
        argument: str | None = None,
        bot_id: str | None = None,
    ) -> None:
        super().__init__(message, bot_id=bot_id)
        self.usage = usage
        self.argument = argument


class CooldownError(CommandError):
    """The command is on cooldown.

    Attributes:
        retry_after: Seconds until it can run again.
        scope: ``"user"``, ``"chat"`` or ``"bot"``.
    """

    def __init__(self, message: str = "", *, retry_after: float, scope: str) -> None:
        super().__init__(message or f"On cooldown for another {retry_after:.1f}s")
        self.retry_after = retry_after
        self.scope = scope


class CommandPermissionError(CommandError):
    """The caller is not allowed to run the command (permission checks **fail closed**).

    Attributes:
        reason: A short, non-sensitive explanation (never chat content).
    """

    def __init__(self, message: str = "Not allowed", *, reason: str | None = None) -> None:
        super().__init__(message)
        self.reason = reason


class InteractionDeniedError(CommandPermissionError):
    """A button press was not authorized (or could not be: interactions carry no role)."""
