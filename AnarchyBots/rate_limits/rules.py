"""Upstream rate-limit rules and the route → rule registry.

The numbers below are copied from the "Limits" table of the official bot API reference
(<https://api.anarchyapps.org/developers/bots#limites>, retrieved 2026-12-01). Each rule has

* a **burst** (what can be done in a row, i.e. the token-bucket capacity),
* a **refill** (one token every ``refill_interval`` seconds) and
* a **cap per window** (at most ``window_cap`` requests in any ``window_seconds`` span).

Upstream charges the limits *before* any work, also on a refused or a replayed request, so every
outgoing attempt (including retries) must be charged by the client as well. The server stays
authoritative: these values only let the SDK avoid 429s, they never replace the server's decision.

.. warning::

   Do **not** spread traffic over several proxies/egress addresses to dodge a shared quota.
   ``bot-api-ip`` is a *per-address* rule and every other rule is per bot (or per bot and chat):
   changing the egress address does not create quota and the server enforces the limits regardless.
   See :class:`~AnarchyBots.rate_limits.ip.IPCoordinator`.
"""

from __future__ import annotations

import dataclasses
import math
from dataclasses import dataclass
from types import MappingProxyType
from typing import TYPE_CHECKING, Final, Literal

from AnarchyBots.exceptions import ConfigurationError

if TYPE_CHECKING:
    from collections.abc import Iterator, Mapping

    from AnarchyBots.config import RuleOverride

__all__ = [
    "ALL_ROUTES",
    "DEFAULT_RULES",
    "IP_RULE_NAME",
    "RateLimitRule",
    "RuleRegistry",
    "Scope",
    "normalize_endpoint",
]

Scope = Literal["ip", "bot", "bot_thread"]
"""Who a rule is charged to: the egress address, the bot, or the (bot, chat) pair."""

IP_RULE_NAME: Final = "bot-api-ip"
"""Name of the per-address rule that is charged before everything else."""

ALL_ROUTES: Final = "*"
"""Route marker used by ``bot-api-ip`` ("all, per address")."""

_API_PREFIX = "/bot-api/v1"


@dataclass(frozen=True, slots=True)
class RateLimitRule:
    """One upstream rate rule (token bucket + sliding window cap).

    Attributes:
        name: Stable rule name, as reported in ``X-RateLimit-Rule``.
        burst: Token-bucket capacity (requests that may be issued back to back).
        refill_interval: Seconds needed to regain one token (``1 / refill rate``).
        window_cap: Maximum number of requests in any ``window_seconds`` span.
        window_seconds: Length of the cap window in seconds.
        routes: Upstream routes (``"METHOD /path/:param"``) charged to this rule, or ``("*",)`` for
            all.
        scope: Whom the rule is charged to (see :data:`Scope`).
    """

    name: str
    burst: int
    refill_interval: float
    window_cap: int
    window_seconds: float
    routes: tuple[str, ...] = ()
    scope: Scope = "bot"

    def __post_init__(self) -> None:
        if not self.name or not self.name.strip():
            raise ConfigurationError("rate-limit rule needs a name")
        if self.burst < 1:
            raise ConfigurationError(f"rule {self.name!r}: burst must be >= 1")
        if not (math.isfinite(self.refill_interval) and self.refill_interval > 0):
            raise ConfigurationError(
                f"rule {self.name!r}: refill_interval must be a positive number"
            )
        if self.window_cap < 1:
            raise ConfigurationError(f"rule {self.name!r}: window_cap must be >= 1")
        if not (math.isfinite(self.window_seconds) and self.window_seconds > 0):
            raise ConfigurationError(
                f"rule {self.name!r}: window_seconds must be a positive number"
            )

    @property
    def refill_rate(self) -> float:
        """Tokens regained per second."""
        return 1.0 / self.refill_interval


def _rules(*rules: RateLimitRule) -> Mapping[str, RateLimitRule]:
    return MappingProxyType({r.name: r for r in rules})


DEFAULT_RULES: Final[Mapping[str, RateLimitRule]] = _rules(
    # all routes, per address, charged before everything: 60 burst, 10/s, 20000 per hour
    RateLimitRule(
        IP_RULE_NAME,
        burst=60,
        refill_interval=0.1,
        window_cap=20_000,
        window_seconds=3600.0,
        routes=(ALL_ROUTES,),
        scope="ip",
    ),
    RateLimitRule(
        "bot-read",
        burst=10,
        refill_interval=1.0,
        window_cap=1200,
        window_seconds=3600.0,
        routes=(
            "GET /me",
            "GET /threads/:threadId",
            "GET /threads/:threadId/messages/:messageId",
        ),
    ),
    RateLimitRule(
        "bot-events",
        burst=10,
        refill_interval=0.5,
        window_cap=7200,
        window_seconds=3600.0,
        routes=("GET /events", "GET /webhook/failures"),
    ),
    RateLimitRule(
        "bot-send",
        burst=5,
        refill_interval=1.0,
        window_cap=300,
        window_seconds=3600.0,
        routes=("POST /threads/:threadId/messages",),
    ),
    # per chat: 3 burst, 1 / 2 s, 60 per 10 minutes
    RateLimitRule(
        "bot-thread",
        burst=3,
        refill_interval=2.0,
        window_cap=60,
        window_seconds=600.0,
        routes=(
            "POST /threads/:threadId/messages",
            "PATCH /threads/:threadId/messages/:messageId",
            "DELETE /threads/:threadId/messages/:messageId",
        ),
        scope="bot_thread",
    ),
    RateLimitRule(
        "bot-edit",
        burst=5,
        refill_interval=2.0,
        window_cap=300,
        window_seconds=3600.0,
        routes=(
            "PATCH /threads/:threadId/messages/:messageId",
            "DELETE /threads/:threadId/messages/:messageId",
        ),
    ),
    RateLimitRule(
        "bot-test",
        burst=2,
        refill_interval=30.0,
        window_cap=20,
        window_seconds=3600.0,
        routes=("POST /events/test",),
    ),
    RateLimitRule(
        "bot-profile",
        burst=5,
        refill_interval=6.0,
        window_cap=300,
        window_seconds=3600.0,
        routes=("PATCH /me",),
    ),
    RateLimitRule(
        "bot-icon",
        burst=3,
        refill_interval=60.0,
        window_cap=10,
        window_seconds=3600.0,
        routes=("PUT /me/icon", "PUT /me/cover", "POST /me/gallery"),
    ),
    RateLimitRule(
        "bot-media",
        burst=5,
        refill_interval=6.0,
        window_cap=100,
        window_seconds=3600.0,
        routes=("POST /media",),
    ),
    RateLimitRule(
        "bot-live",
        burst=10,
        refill_interval=3.0,
        window_cap=300,
        window_seconds=3600.0,
        routes=(
            "GET /live-rooms",
            "POST /live-rooms/:threadId/join",
            "POST /live-rooms/:threadId/leave",
        ),
    ),
)
"""The 11 upstream rules, keyed by name (read-only)."""


def normalize_endpoint(endpoint: str) -> str:
    """Normalise ``"post   /bot-api/v1/threads/:threadId/messages/"`` to ``"POST
    /threads/:threadId/messages"``.

    The method is upper-cased, whitespace collapsed, the ``/bot-api/v1`` prefix and a trailing slash
    removed.
    """
    parts = endpoint.split(None, 1)
    if len(parts) != 2:
        return endpoint.strip()
    method, path = parts[0].upper(), parts[1].strip()
    if path.startswith(_API_PREFIX):
        path = path[len(_API_PREFIX) :] or "/"
    if len(path) > 1:
        path = path.rstrip("/")
    return f"{method} {path}"


def _apply_override(rule: RateLimitRule, override: RuleOverride) -> RateLimitRule:
    changes: dict[str, float | int] = {}
    if override.burst is not None:
        changes["burst"] = override.burst
    if override.refill_interval is not None:
        changes["refill_interval"] = override.refill_interval
    if override.window_cap is not None:
        changes["window_cap"] = override.window_cap
    return dataclasses.replace(rule, **changes) if changes else rule  # type: ignore[arg-type]


class RuleRegistry:
    """Central, configurable rule registry (rule name → rule, endpoint → rule names).

    Args:
        overrides: ``RateLimitConfig.rule_overrides``; only fields that are not ``None`` replace the
            upstream values. Unknown rule names raise
            :class:`~AnarchyBots.exceptions.ConfigurationError` (a typo must not silently disable a
            limit).
        rules: Alternative base rules (tests, future upstream changes). Defaults to
            :data:`DEFAULT_RULES`.
    """

    __slots__ = ("_by_endpoint", "_ip_rule", "_rules")

    def __init__(
        self,
        overrides: Mapping[str, RuleOverride] | None = None,
        *,
        rules: Mapping[str, RateLimitRule] | None = None,
    ) -> None:
        base = dict(DEFAULT_RULES if rules is None else rules)
        for name, override in (overrides or {}).items():
            if name not in base:
                raise ConfigurationError(
                    f"unknown rate-limit rule {name!r} in rule_overrides "
                    f"(known: {', '.join(sorted(base))})"
                )
            base[name] = _apply_override(base[name], override)
        if IP_RULE_NAME not in base:
            raise ConfigurationError(f"the {IP_RULE_NAME!r} rule is required")
        self._rules: dict[str, RateLimitRule] = base
        self._ip_rule = base[IP_RULE_NAME]
        by_endpoint: dict[str, list[str]] = {}
        for rule in base.values():
            if rule.scope == "ip":
                continue
            for route in rule.routes:
                by_endpoint.setdefault(normalize_endpoint(route), []).append(rule.name)
        self._by_endpoint: dict[str, tuple[str, ...]] = {
            k: tuple(v) for k, v in by_endpoint.items()
        }

    def get(self, name: str) -> RateLimitRule:
        """Return the rule called ``name`` (``KeyError`` if unknown)."""
        return self._rules[name]

    def find(self, name: str | None) -> RateLimitRule | None:
        """Return the rule called ``name`` or ``None`` (also for ``None``): used for
        ``X-RateLimit-Rule`` values."""
        return None if name is None else self._rules.get(name)

    def __contains__(self, name: object) -> bool:
        return name in self._rules

    def __iter__(self) -> Iterator[str]:
        return iter(self._rules)

    def __len__(self) -> int:
        return len(self._rules)

    @property
    def ip_rule(self) -> RateLimitRule:
        """The per-address ``bot-api-ip`` rule."""
        return self._ip_rule

    def names(self) -> tuple[str, ...]:
        """All rule names, in documentation order."""
        return tuple(self._rules)

    def rules_for(self, endpoint: str, *, include_ip: bool = False) -> tuple[str, ...]:
        """Names of the rules charged by ``endpoint`` (``"POST /threads/:threadId/messages"``).

        Unknown endpoints (new upstream routes) are charged to no endpoint rule; ``bot-api-ip`` is
        added only when ``include_ip`` is true because it applies to every route.
        """
        names = self._by_endpoint.get(normalize_endpoint(endpoint), ())
        return (IP_RULE_NAME, *names) if include_ip else names

    def scope_of(self, name: str) -> Scope:
        """Whom the rule ``name`` is charged to (``"ip"``, ``"bot"`` or ``"bot_thread"``)."""
        return self._rules[name].scope

    def known_endpoints(self) -> tuple[str, ...]:
        """All normalised endpoints with at least one specific rule."""
        return tuple(self._by_endpoint)
