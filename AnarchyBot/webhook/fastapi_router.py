"""FastAPI integration. Requires ``pip install "anarchy-bot-sdk[fastapi]"``.

>>> app = FastAPI()
>>> app.include_router(create_api_router(router), prefix="/webhooks")   # POST /webhooks/{route}

The handler takes the Starlette ``Request`` and reads its **raw** body: never declare a Pydantic
body model for a webhook endpoint (FastAPI would parse JSON before the signature is verified and
the bytes the signature covers would be lost).
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from AnarchyBot.utils.optional import require

require("fastapi", extra="fastapi")

from fastapi import APIRouter  # noqa: E402
from starlette.requests import Request  # noqa: E402, TC002 - FastAPI inspects the annotation at runtime
from starlette.responses import Response  # noqa: E402, TC002

from AnarchyBot.webhook.starlette_app import handle_request  # noqa: E402

if TYPE_CHECKING:
    from AnarchyBot.webhook.router import WebhookRouter

__all__ = ["create_api_router"]


def create_api_router(router: WebhookRouter, *, path: str = "/{route}") -> APIRouter:
    """An :class:`fastapi.APIRouter` with one ``POST`` endpoint (hidden from the OpenAPI schema)."""
    if "{route}" not in path:
        raise ValueError("path must contain a {route} parameter")
    api = APIRouter()

    @api.post(path, include_in_schema=False, name="anarchy_webhook")
    async def anarchy_webhook(route: str, request: Request) -> Response:
        return await handle_request(router, request, route)

    return api
