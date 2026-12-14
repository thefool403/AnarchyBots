"""Permissions: who may run a command. **Fail closed.**

A permission policy answers one question about a :class:`~AnarchyBots.commands.context.CommandContext`
(or, for buttons, an ``InteractionContext``) and may be async, so it can consult your own database.

Security rules baked in (see ``docs/commands.md``):

* A role is read **only** from ``ctx.author.role`` - a field of the server-signed event body. It is never
  taken from message text, mentions, command arguments or button ids, so a user typing "I am staff" or
  ``!admin role=101`` gains nothing.
* ``role is None`` (not a community member) is never staff. Unknown role numbers are not staff.
* Anything that is not a clear *allow* denies: a falsy/odd return value, an exception in the policy
  (logged), a timeout. There is no "default allow on error" path.
* Policies on a group apply to every subcommand; the checks are ANDed from the app default down to the
  leaf command.
"""

from __future__ import annotations

import asyncio
import inspect
import logging
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Final, Protocol, runtime_checkable

from AnarchyBots.commands.errors import CommandRegistrationError
from AnarchyBots.constants import STAFF_ROLES

if TYPE_CHECKING:
    from collections.abc import Iterable

__all__ = [
    "AllOf",
    "AllowAll",
    "AllowUsers",
    "AnyOf",
    "DenyAll",
    "PermissionDecision",
    "PermissionPolicy",
    "RequireRoles",
    "RequireStaff",
    "all_of",
    "allow_users",
    "any_of",
    "evaluate_policy",
    "require_roles",
    "require_staff",
]

_LOG: Final = logging.getLogger("AnarchyBots.commands")


@dataclass(frozen=True, slots=True)
class PermissionDecision:
    """An explicit allow/deny with a short, non-sensitive ``reason``."""

    allowed: bool
    reason: str | None = None

    @classmethod
    def allow(cls) -> PermissionDecision:
        return cls(True)

    @classmethod
    def deny(cls, reason: str | None = None) -> PermissionDecision:
        return cls(False, reason)

    def __bool__(self) -> bool:
        return self.allowed


@runtime_checkable
class PermissionPolicy(Protocol):
    """``async def check(ctx) -> bool | PermissionDecision`` (sync is fine too)."""

    def check(self, ctx: Any) -> Any: ...


async def evaluate_policy(
    policy: object, ctx: Any, *, logger: logging.Logger | None = None
) -> PermissionDecision:
    """Run a policy (object with ``check`` / ``authorize``, or a plain callable) and fail closed.

    Only an explicit ``True`` or ``PermissionDecision(allowed=True)`` allows. ``asyncio.CancelledError``
    propagates; any other exception denies and is logged with its type (never the chat content).
    """
    log = logger if logger is not None else _LOG
    fn = (
        getattr(policy, "check", None)
        or getattr(policy, "authorize", None)
        or (policy if callable(policy) else None)
    )
    if fn is None:
        log.error("permission policy %r is not callable; denying", type(policy).__name__)
        return PermissionDecision.deny("misconfigured policy")
    try:
        result = fn(ctx)
        if inspect.isawaitable(result):
            result = await result
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        log.warning(
            "permission policy %s raised %s; denying (fail closed)",
            _name(policy),
            type(exc).__name__,
        )
        return PermissionDecision.deny("policy error")
    if isinstance(result, PermissionDecision):
        return result
    if result is True:
        return PermissionDecision.allow()
    return PermissionDecision.deny()


def _name(policy: object) -> str:
    return getattr(policy, "__qualname__", None) or type(policy).__name__


# ---------------------------------------------------------------------------------------------
class AllowAll:
    """Allow everyone (the explicit way to say 'public')."""

    def check(self, ctx: Any) -> PermissionDecision:
        return PermissionDecision.allow()


class DenyAll:
    """Deny everyone (disables a command without removing it)."""

    def check(self, ctx: Any) -> PermissionDecision:
        return PermissionDecision.deny("disabled")


def _validate_roles(roles: Iterable[int]) -> frozenset[int]:
    out: set[int] = set()
    for role in roles:
        if isinstance(role, bool) or not isinstance(role, int):  # pyright: ignore[reportUnnecessaryIsInstance]
            raise CommandRegistrationError(
                "roles must be integers (100 Agent, 101 leader, 102 curator)"
            )
        out.add(role)
    if not out:
        raise CommandRegistrationError("at least one role is required")
    return frozenset(out)


class RequireRoles:
    """Allow when ``ctx.author.role`` (from the signed event) is one of ``roles``."""

    def __init__(self, roles: Iterable[int]) -> None:
        self.roles = _validate_roles(roles)

    def check(self, ctx: Any) -> PermissionDecision:
        role = getattr(getattr(ctx, "author", None), "role", None)
        if isinstance(role, int) and not isinstance(role, bool) and role in self.roles:
            return PermissionDecision.allow()
        return PermissionDecision.deny("insufficient role")


class RequireStaff(RequireRoles):
    """Allow community staff: Agent (100), leader (101) and curator (102)."""

    def __init__(self) -> None:
        super().__init__(STAFF_ROLES)


class AllowUsers:
    """Allow an explicit allowlist of account ids (``author.uid`` of the signed event)."""

    def __init__(self, uids: Iterable[str]) -> None:
        self.uids = frozenset(str(u) for u in uids)
        if not self.uids:
            raise CommandRegistrationError("at least one uid is required")

    def check(self, ctx: Any) -> PermissionDecision:
        author = getattr(ctx, "author", None) or getattr(ctx, "user", None)
        uid = getattr(author, "uid", None)
        if isinstance(uid, str) and uid in self.uids:
            return PermissionDecision.allow()
        return PermissionDecision.deny("user not allowed")


class AllOf:
    """Allow only if **every** policy allows (evaluated in order, stops at the first denial)."""

    def __init__(self, policies: Iterable[object]) -> None:
        self.policies = tuple(policies)

    async def check(self, ctx: Any) -> PermissionDecision:
        for policy in self.policies:
            decision = await evaluate_policy(policy, ctx)
            if not decision.allowed:
                return decision
        return PermissionDecision.allow() if self.policies else PermissionDecision.deny("no policy")


class AnyOf:
    """Allow if **at least one** policy allows (an empty list denies)."""

    def __init__(self, policies: Iterable[object]) -> None:
        self.policies = tuple(policies)

    async def check(self, ctx: Any) -> PermissionDecision:
        last = PermissionDecision.deny("no policy")
        for policy in self.policies:
            decision = await evaluate_policy(policy, ctx)
            if decision.allowed:
                return decision
            last = decision
        return last


def require_roles(*roles: int) -> RequireRoles:
    """``permissions=require_roles(101, 102)``."""
    return RequireRoles(roles)


def require_staff() -> RequireStaff:
    """``permissions=require_staff()``: Agent, leader or curator."""
    return RequireStaff()


def allow_users(*uids: str) -> AllowUsers:
    """``permissions=allow_users("<uid>", ...)``: an explicit allowlist."""
    return AllowUsers(uids)


def all_of(*policies: object) -> AllOf:
    """Every policy must allow."""
    return AllOf(policies)


def any_of(*policies: object) -> AnyOf:
    """At least one policy must allow."""
    return AnyOf(policies)
