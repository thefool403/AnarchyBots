"""Secure webhook receiving (framework independent core + optional Starlette/FastAPI/Flask glue).

Pipeline: **verify** the signed raw body (:class:`WebhookVerifier`) -> **de-duplicate** on the
verified ``eventId`` -> **durably enqueue** (:class:`WebhookReceiver`) -> answer 2xx at once; a
:class:`WebhookWorker` then runs the handlers out of band. Several bots share one endpoint through a
:class:`WebhookRouter`.

Nothing here claims exactly-once delivery: Anarchy retries failed deliveries and never retries a
timeout, so applications must be idempotent on ``eventId`` (see ``docs/webhooks.md``).

The framework modules (``AnarchyBots.webhook.starlette_app`` / ``.fastapi_router`` /
``.flask_blueprint``) are imported
explicitly and raise :class:`~AnarchyBots.exceptions.MissingDependencyError` (with the exact
``pip install`` command) when their framework is not installed. Changing a bot between polling and
webhook delivery is **not** possible through the API: use the portal/app.
"""

from __future__ import annotations

from AnarchyBots.webhook.receiver import WebhookAction, WebhookReceiver, WebhookResult
from AnarchyBots.webhook.router import (
    BotWebhookConfig,
    SecretResolver,
    WebhookRouter,
    is_valid_route,
)
from AnarchyBots.webhook.verify import (
    FAILURE_REASONS,
    MAX_SECRETS,
    VerifiedDelivery,
    WebhookSecret,
    WebhookVerifier,
)
from AnarchyBots.webhook.worker import WebhookWorker, WorkerStats

__all__ = [
    "FAILURE_REASONS",
    "MAX_SECRETS",
    "BotWebhookConfig",
    "SecretResolver",
    "VerifiedDelivery",
    "WebhookAction",
    "WebhookReceiver",
    "WebhookResult",
    "WebhookRouter",
    "WebhookSecret",
    "WebhookVerifier",
    "WebhookWorker",
    "WorkerStats",
    "is_valid_route",
]
