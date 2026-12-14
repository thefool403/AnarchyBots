"""Flask integration (WSGI, blocking). Requires ``pip install "AnarchyBots[flask]"``.

>>> app = Flask(__name__)
>>> app.register_blueprint(create_blueprint(router), url_prefix="/webhooks")   # POST /webhooks/<route>

Flask is synchronous, so this uses :meth:`WebhookRouter.handle_sync` (registered routes only; the
async secret resolver is not available here) and the stores' blocking ``*_sync`` methods. The body
is read with a bounded loop (never ``request.get_json()``: the signature covers the raw bytes).
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from AnarchyBots.exceptions import WebhookVerificationError
from AnarchyBots.utils.optional import require
from AnarchyBots.webhook._body import declared_length, read_limited
from AnarchyBots.webhook.receiver import WebhookResult, rejection

require("flask", extra="flask")

from flask import Blueprint, Response, request  # noqa: E402

if TYPE_CHECKING:
    from AnarchyBots.webhook.router import WebhookRouter

__all__ = ["create_blueprint", "handle_request"]


def _to_response(result: WebhookResult) -> Response:
    return Response(response=result.body, status=result.status, headers=dict(result.headers))


def handle_request(router: WebhookRouter, route: str) -> Response:
    """Serve one delivery for the current Flask request."""
    limit = router.body_limit_for(route)
    length = declared_length(request.headers)
    if length is not None and length > limit:
        return _to_response(rejection("body_too_large"))
    try:
        body = read_limited(request.stream, limit)
    except WebhookVerificationError:
        return _to_response(rejection("body_too_large"))
    result = router.handle_sync(
        route,
        body,
        list(request.headers.items()),  # every pair, so duplicated security headers are seen
        content_length=length,
        content_type=request.headers.get("Content-Type"),
    )
    return _to_response(result)


def create_blueprint(
    router: WebhookRouter, *, name: str = "anarchy_webhooks", rule: str = "/<route>"
) -> Blueprint:
    """A :class:`flask.Blueprint` with one ``POST`` view at ``rule`` (must contain ``<route>``)."""
    if "<route>" not in rule:
        raise ValueError("rule must contain a <route> converter")
    blueprint = Blueprint(name, __name__)

    @blueprint.post(rule)
    def anarchy_webhook(route: str) -> Response:
        return handle_request(router, route)

    return blueprint
