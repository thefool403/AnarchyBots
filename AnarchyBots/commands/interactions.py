"""Button interaction routing and (out-of-band) authorization.

Why a separate authorizer
-------------------------
An ``interaction`` event carries the presser's ``uid`` and ``nickname`` but **no community role**
(upstream *Security*: "A button press does not carry the role of who pressed it"). So a button handler
cannot tell staff from a stranger by itself, and the *button id is not a credential*: anyone can press
any button of a message in a public chat, and ids are chosen by your own code but arrive as untrusted
input. Therefore:

* Routes are **public by default** (a poll vote, "Another round"). Treat everything in the press as input.
* A route registered with ``privileged=True`` runs only if an :class:`InteractionAuthorizer` allows the
  press, and if none is configured, or it raises, or it does not clearly allow, the press is **denied**
  (fail closed). ``CommandApp.validate()`` / ``attach()`` refuse to start with a privileged route that
  has no authorizer.
* Authorizers rely on data *your application stored itself* (who created a poll: a
  :class:`MessageOwnerRegistry` filled when you send the message, an explicit uid allowlist, a database
  lookup) - never on text, labels or ids supplied in the press.

Button ids are limited upstream to 1-32 of ``A-Za-z0-9_-``; there is no ``:`` available, so encode
parameters with ``-`` or ``_`` (``vote-42``) and use a prefix route (``vote-*``) to receive the rest in
``ctx.suffix``.
"""

from __future__ import annotations

import re
from collections import OrderedDict
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Final, Protocol, runtime_checkable

from AnarchyBots.commands.errors import CommandRegistrationError
from AnarchyBots.commands.permissions import AllowUsers, PermissionDecision
from AnarchyBots.constants import BUTTON_ID_RE
from AnarchyBots.utils.clock import Clock, SystemClock

if TYPE_CHECKING:
    from collections.abc import Callable

__all__ = [
    "AllowListAuthorizer",
    "ButtonRoute",
    "ButtonRouter",
    "InteractionAuthorizer",
    "MessageOwnerRegistry",
    "OwnerAuthorizer",
    "is_valid_button_id",
]

MAX_ROUTES: Final = 512
_ROUTE_RE: Final = re.compile(r"[A-Za-z0-9_-]{1,31}\*|[A-Za-z0-9_-]{1,32}")


def is_valid_button_id(button_id: object) -> bool:
    """``True`` for a syntactically valid upstream button id (1-32 of ``A-Za-z0-9_-``)."""
    return isinstance(button_id, str) and BUTTON_ID_RE.fullmatch(button_id) is not None


@runtime_checkable
class InteractionAuthorizer(Protocol):
    """``async def authorize(ctx: InteractionContext) -> bool | PermissionDecision``."""

    def authorize(self, ctx: Any) -> Any: ...


@dataclass(frozen=True, slots=True, eq=False)
class ButtonRoute:
    """One registered button route.

    ``pattern`` is an exact id (``"again"``) or a prefix pattern ending in ``*`` (``"vote-*"``).
    """

    pattern: str
    handler: Callable[..., Any]
    privileged: bool = False
    authorizer: Any = None

    @property
    def wildcard(self) -> bool:
        return self.pattern.endswith("*")

    @property
    def prefix(self) -> str:
        return self.pattern[:-1] if self.wildcard else self.pattern

    def match(self, button_id: str) -> str | None:
        """The suffix after the prefix (``""`` for exact routes) or ``None`` if it does not match."""
        if self.wildcard:
            return button_id[len(self.prefix) :] if button_id.startswith(self.prefix) else None
        return "" if button_id == self.pattern else None


class ButtonRouter:
    """Exact ids first, then the longest matching prefix."""

    def __init__(self) -> None:
        self._exact: dict[str, ButtonRoute] = {}
        self._prefix: dict[str, ButtonRoute] = {}

    def __len__(self) -> int:
        return len(self._exact) + len(self._prefix)

    def routes(self) -> tuple[ButtonRoute, ...]:
        return (*self._exact.values(), *self._prefix.values())

    def add(self, route: ButtonRoute) -> ButtonRoute:
        if _ROUTE_RE.fullmatch(route.pattern) is None:
            raise CommandRegistrationError(
                f"invalid button route {route.pattern!r}: use an id of up to 32 letters, digits, "
                "'_' or '-', optionally ending in '*' for a prefix route"
            )
        table = self._prefix if route.wildcard else self._exact
        if route.pattern in table:
            raise CommandRegistrationError(f"button route {route.pattern!r} is already registered")
        if len(self) >= MAX_ROUTES:
            raise CommandRegistrationError(f"at most {MAX_ROUTES} button routes are supported")
        table[route.pattern] = route
        return route

    def resolve(self, button_id: str) -> tuple[ButtonRoute, str] | None:
        """Find the route for a pressed id; invalid ids never match (fail closed)."""
        if not is_valid_button_id(button_id):
            return None
        exact = self._exact.get(button_id)
        if exact is not None:
            return exact, ""
        best: ButtonRoute | None = None
        for route in self._prefix.values():
            if button_id.startswith(route.prefix) and (
                best is None or len(route.prefix) > len(best.prefix)
            ):
                best = route
        if best is None:
            return None
        return best, button_id[len(best.prefix) :]


class MessageOwnerRegistry:
    """Remember which account a bot message "belongs" to (bounded, expiring).

    Fill it **when you send** the message (``registry.bind(message.message_id, owner_uid)``); an
    :class:`OwnerAuthorizer` then allows only that account to press privileged buttons on it. Memory is
    bounded by ``max_entries`` (oldest evicted) and entries expire after ``ttl`` seconds. For multi-process
    deployments implement :class:`InteractionAuthorizer` against your own database instead.
    """

    def __init__(
        self, *, max_entries: int = 10_000, ttl: float = 86_400.0, clock: Clock | None = None
    ) -> None:
        if max_entries < 1 or ttl <= 0:
            raise ValueError("max_entries must be >= 1 and ttl > 0")
        self._max = max_entries
        self._ttl = ttl
        self._clock: Clock = clock if clock is not None else SystemClock()
        self._owners: OrderedDict[str, tuple[str, float]] = OrderedDict()

    def __len__(self) -> int:
        return len(self._owners)

    def bind(self, message_id: str, owner_uid: str) -> None:
        """Record that ``message_id`` belongs to ``owner_uid`` (a server-provided account id)."""
        self._owners[str(message_id)] = (str(owner_uid), self._clock.monotonic() + self._ttl)
        self._owners.move_to_end(str(message_id))
        while len(self._owners) > self._max:
            self._owners.popitem(last=False)

    def owner_of(self, message_id: str) -> str | None:
        """The owner uid, or ``None`` if unknown/expired."""
        entry = self._owners.get(str(message_id))
        if entry is None:
            return None
        owner, expires = entry
        if self._clock.monotonic() >= expires:
            del self._owners[str(message_id)]
            return None
        return owner

    def forget(self, message_id: str) -> None:
        self._owners.pop(str(message_id), None)


class OwnerAuthorizer:
    """Allow a press only from the account the message was bound to in ``registry``."""

    def __init__(self, registry: MessageOwnerRegistry) -> None:
        self.registry = registry

    def authorize(self, ctx: Any) -> PermissionDecision:
        owner = self.registry.owner_of(ctx.message_id)
        presser = getattr(getattr(ctx, "user", None), "uid", None)
        if owner is not None and isinstance(presser, str) and presser == owner:
            return PermissionDecision.allow()
        return PermissionDecision.deny("not the owner")


class AllowListAuthorizer(AllowUsers):
    """Allow presses only from an explicit allowlist of account ids that **you** trust.

    The ``uid`` comes from the signed event, so it cannot be spoofed by the presser; the allowlist is
    your own configuration. (It is :class:`~AnarchyBots.commands.permissions.AllowUsers` under the name
    that reads right at a ``@app.button(..., authorizer=...)`` call site.)
    """

    def authorize(self, ctx: Any) -> PermissionDecision:
        return self.check(ctx)
