"""``bot.webhooks``: inspect webhook delivery (diagnostics only).

Upstream: https://api.anarchyapps.org/developers/bots#eventos ("Test it"). There is **no** API to set or remove
the webhook URL: switching between webhook and polling is done in the app/portal (*Settings > Developers*, or ACM
for community bots). To *receive* webhook deliveries use :mod:`AnarchyBots.webhook`.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from AnarchyBots.resources import _ops
from AnarchyBots.resources.base import AsyncResource, SyncResource

if TYPE_CHECKING:
    from AnarchyBots.models import TestDelivery, WebhookFailures, WebhookHealth

__all__ = ["AsyncWebhooksResource", "WebhooksResource"]


class AsyncWebhooksResource(AsyncResource):
    """Asynchronous ``bot.webhooks``."""

    async def failures(self, limit: int | None = None) -> WebhookFailures:
        """``GET /webhook/failures``: deliveries that failed in the last 24 h, newest first.

        ``limit`` 1-50 (server default 20). Delivery data only - never the event content; dropped events and
        events during a pause are not failures and are not listed.
        """
        return await self._run(_ops.one(_ops.webhook_failures_op(self._ctx, limit=limit)))

    async def test(self) -> TestDelivery:
        """``POST /events/test``: send a ``ping`` (works even while the webhook is paused)."""
        return await self._run(_ops.one(_ops.events_test_op(self._ctx)))

    async def health(self, *, refresh: bool = False) -> WebhookHealth | None:
        """The webhook health block of ``GET /me`` (``paused``, ``failure_streak``, last failure), or ``None`` for
        a bot without a webhook. Cached from the last ``me()`` unless ``refresh`` (``GET /me`` has a per-bot
        limit: do not refresh in a loop)."""
        return await self._run(_ops.webhook_health_flow(self._ctx, refresh=refresh))


class WebhooksResource(SyncResource):
    """Synchronous ``bot.webhooks``."""

    def failures(self, limit: int | None = None) -> WebhookFailures:
        """``GET /webhook/failures``: deliveries that failed in the last 24 h, newest first."""
        return self._run(_ops.one(_ops.webhook_failures_op(self._ctx, limit=limit)))

    def test(self) -> TestDelivery:
        """``POST /events/test``: send a ``ping``."""
        return self._run(_ops.one(_ops.events_test_op(self._ctx)))

    def health(self, *, refresh: bool = False) -> WebhookHealth | None:
        """The webhook health block of ``GET /me`` (``None`` without a webhook)."""
        return self._run(_ops.webhook_health_flow(self._ctx, refresh=refresh))
