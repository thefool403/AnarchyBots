"""Starlette integration (ASGI). Requires ``pip install "AnarchyBots[webhook]"``.

>>> from AnarchyBots.webhook.starlette_app import create_webhook_app
>>> app = create_webhook_app(router)          # POST /webhooks/{route}
>>> # or mount the routes in your own app:
>>> app = Starlette(routes=[*webhook_routes(router, "/hooks/{route}"), ...])

The endpoint reads the **raw** body with a streaming size guard, hands it (and the headers) to the
:class:`~AnarchyBots.webhook.router.WebhookRouter`, and answers immediately: handlers run in a
:class:`~AnarchyBots.webhook.worker.WebhookWorker`, never in the request.
"""

from __future__ import annotations

import time
from typing import TYPE_CHECKING

from AnarchyBots.exceptions import WebhookVerificationError
from AnarchyBots.utils.optional import require
from AnarchyBots.webhook._body import declared_length, read_limited_async
from AnarchyBots.webhook.receiver import WebhookResult, rejection
from AnarchyBots.webhook.verify import DEFAULT_MAX_BODY_BYTES

require("starlette", extra="webhook")

from starlette.applications import Starlette  # noqa: E402
from starlette.requests import ClientDisconnect  # noqa: E402
from starlette.responses import JSONResponse, Response  # noqa: E402
from starlette.routing import Route  # noqa: E402

if TYPE_CHECKING:
    from collections.abc import Callable, Sequence

    from starlette.requests import Request

    from AnarchyBots.async_client import AsyncAnarchyClient
    from AnarchyBots.webhook.router import WebhookRouter
    from AnarchyBots.webhook.verify import WebhookSecret

__all__ = ["create_client_webhook_app", "create_webhook_app", "handle_request", "webhook_routes"]

DEFAULT_PATH = "/webhooks/{route}"


def _to_response(result: WebhookResult) -> Response:
    return Response(content=result.body, status_code=result.status, headers=dict(result.headers))


async def handle_request(
    router: WebhookRouter, request: Request, route: str | None = None
) -> Response:
    """Serve one delivery. ``route`` defaults to the ``{route}`` path parameter."""
    route_id = route if route is not None else str(request.path_params.get("route", ""))
    limit = router.body_limit_for(route_id)
    length = declared_length(request.headers)
    if length is not None and length > limit:
        return _to_response(rejection("body_too_large"))
    try:
        body = await read_limited_async(request.stream(), limit)
    except WebhookVerificationError:
        return _to_response(rejection("body_too_large"))
    except ClientDisconnect:
        return Response(status_code=400)
    result = await router.handle(
        route_id,
        body,
        request.headers,
        content_length=length,
        content_type=request.headers.get("content-type"),
    )
    return _to_response(result)


def webhook_routes(router: WebhookRouter, path: str = DEFAULT_PATH) -> list[Route]:
    """Starlette routes (``POST`` only) for ``router``; ``path`` must contain ``{route}``."""
    if "{route}" not in path:
        raise ValueError("path must contain a {route} parameter")

    async def endpoint(request: Request) -> Response:
        return await handle_request(router, request)

    return [Route(path, endpoint, methods=["POST"], name="anarchy_webhook")]


def create_webhook_app(
    router: WebhookRouter, *, path: str = DEFAULT_PATH, debug: bool = False
) -> Starlette:
    """A ready-to-run ASGI app serving ``router`` at ``path`` (``uvicorn module:app``)."""
    return Starlette(debug=debug, routes=webhook_routes(router, path))


def create_client_webhook_app(
    client: AsyncAnarchyClient,
    *,
    secrets: Sequence[WebhookSecret],
    path: str = "/hook",
    max_body_bytes: int = DEFAULT_MAX_BODY_BYTES,
    on_result: Callable[[str, str, WebhookResult, float], None] | None = None,
) -> Starlette:
    """An ASGI app for ONE bot: ``POST {path}`` feeds ``client.feed_webhook`` and ``GET /healthz``.

    This is the single-bot counterpart of :func:`create_webhook_app` (no router, no routes per bot):
    the raw body is read with a size guard, verified (HMAC), de-duplicated and durably queued by
    ``client.feed_webhook``, and the answer goes back immediately; your ``@client.on`` handlers run out
    of band. ``on_result(method, path, result, milliseconds)`` observes every delivery (the CLI console
    uses it); it must be fast and must not raise.
    """
    if not path.startswith("/") or "{" in path:
        raise ValueError("path must start with '/' and must not contain parameters")
    secret_list = list(secrets)

    async def hook(request: Request) -> Response:
        started = time.perf_counter()
        length = declared_length(request.headers)
        if length is not None and length > max_body_bytes:
            result = rejection("body_too_large")
        else:
            try:
                body = await read_limited_async(request.stream(), max_body_bytes)
            except WebhookVerificationError:
                result = rejection("body_too_large")
            except ClientDisconnect:
                return Response(status_code=400)
            else:
                result = await client.feed_webhook(body, request.headers, secrets=secret_list)
        if on_result is not None:
            on_result(
                request.method, request.url.path, result, (time.perf_counter() - started) * 1000
            )
        return _to_response(result)

    async def healthz(_request: Request) -> Response:
        return JSONResponse({"ok": True})

    return Starlette(
        routes=[Route(path, hook, methods=["POST"]), Route("/healthz", healthz, methods=["GET"])]
    )
