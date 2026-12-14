"""Per-bot webhook secret resolution for a multi-tenant (SaaS) deployment.

A ``WebhookRouter`` can serve bots that are NOT registered up front: when a delivery arrives for an unknown
route it asks an async *resolver* ``route -> BotWebhookConfig | None``. Put your lookup here (database, vault,
secret manager). Rules the router enforces for you, and that your resolver must respect:

* The route is only a *lookup key* (use an unguessable random token, e.g. ``secrets.token_urlsafe(24)``). It is
  NEVER trusted as identity: the router verifies the HMAC with the secrets you return and then checks that the
  VERIFIED body's ``botId`` equals the ``bot_id`` you returned - a delivery signed for another bot is rejected
  even if it reached the wrong route.
* Return secrets NEWEST FIRST; return the old one too while rotating (both verify) and drop it later.
* ``None`` = unknown route: the router answers like it does for a bad signature (no oracle for guessing routes).
* Never log or return secrets in errors; keep resolver latency small (results are cached for ``cache_ttl``).
"""

from __future__ import annotations

from dataclasses import dataclass, field

from AnarchyBots.webhook import BotWebhookConfig


@dataclass(frozen=True)
class Tenant:
    """One customer's bot. ``secrets`` newest first (two entries while a secret is being rotated)."""

    bot_id: str
    secrets: tuple[str, ...]


@dataclass
class TenantDirectory:
    """An in-memory stand-in for your database. Replace ``resolve`` with a real lookup."""

    by_route: dict[str, Tenant] = field(default_factory=dict[str, Tenant])

    def add(self, route: str, bot_id: str, *secrets: str) -> None:
        self.by_route[route] = Tenant(bot_id, tuple(secrets))

    def rotate(self, route: str, new_secret: str) -> None:
        """Start a rotation: the new secret first, the previous one still accepted until you drop it."""
        tenant = self.by_route[route]
        self.by_route[route] = Tenant(tenant.bot_id, (new_secret, *tenant.secrets[:1]))

    def finish_rotation(self, route: str) -> None:
        tenant = self.by_route[route]
        self.by_route[route] = Tenant(tenant.bot_id, tenant.secrets[:1])

    async def resolve(self, route: str) -> BotWebhookConfig | None:
        """The ``SecretResolver`` callable handed to ``WebhookRouter(resolver=...)``."""
        tenant = self.by_route.get(route)  # a real implementation awaits a database / vault here
        if tenant is None:
            return None
        return BotWebhookConfig(tenant.bot_id, tenant.secrets)
