"""Shared helpers for the webhook tests (synthetic ids and secrets only).

Imported as ``wh_support``: the conftests of the webhook test directories put this directory on
``sys.path`` (pytest runs with ``--import-mode=importlib``, which does not do it for us).
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from AnarchyBots.testing.factories import SAMPLE_BOT_ID, make_event
from AnarchyBots.testing.signing import sign_webhook

FIXTURES = Path(__file__).resolve().parents[2] / "fixtures"
WEBHOOK_FIXTURES = FIXTURES / "webhook"
NOW = 1_796_040_000
SECRET = "whsec_test_synthetic_0123456789abcdef0123456789abcdef"
OTHER_SECRET = "whsec_test_synthetic_OTHER_0123456789abcdef0123456789"
OTHER_BOT_ID = "9a8b7c6d-5e4f-4a3b-8c2d-1e0f9a8b7c6d"


@dataclass(frozen=True)
class Vector:
    """One signed delivery vector from ``tests/fixtures/webhook``."""

    name: str
    secrets: list[str]
    headers: dict[str, str]
    body: bytes
    now: int
    expected: dict[str, Any]
    expect_bot_id: str | None


def _load_vectors() -> list[Vector]:
    vectors: list[Vector] = []
    for path in sorted(WEBHOOK_FIXTURES.glob("*.json")):
        data = json.loads(path.read_text(encoding="utf-8"))
        vectors.append(
            Vector(
                name=data["name"],
                secrets=list(data["verify_secrets"]),
                headers=dict(data.get("headers", {})),
                body=(FIXTURES / data["body_file"]).read_bytes(),
                now=int(data["reference_now"]),
                expected=dict(data["expected"]),
                expect_bot_id=data.get("expect_bot_id"),
            )
        )
    return vectors


VECTORS = _load_vectors()


@dataclass
class Delivery:
    """A signed delivery ready to hand to a verifier/receiver."""

    body: bytes
    headers: dict[str, str]
    event_id: str
    bot_id: str
    extra: dict[str, Any] = field(default_factory=dict)


def build_delivery(
    *,
    event_type: str = "message",
    event_id: str = "7c8d9e0f-1a2b-4c3d-8e4f-000000000001",
    bot_id: str = SAMPLE_BOT_ID,
    secret: str = SECRET,
    timestamp: int = NOW,
    body: bytes | None = None,
    **overrides: Any,
) -> Delivery:
    """Sign a factory event (or the exact ``body``) with ``secret`` at ``timestamp``."""
    if body is None:
        event = make_event(event_type, bot_id=bot_id, event_id=event_id, **overrides)
        body = json.dumps(event, separators=(",", ":")).encode()
    headers = sign_webhook(body, secret, timestamp, event_id=event_id, attempt=1)
    return Delivery(body=body, headers=headers, event_id=event_id, bot_id=bot_id)


class ASGIClient:
    """A tiny synchronous client for an ASGI app, built on ``httpx.ASGITransport``.

    Starlette's own ``TestClient`` deprecates plain ``httpx`` (and this repo turns warnings into
    errors), so the framework integrations are tested through the ASGI transport instead. Every
    request runs in its own event loop: the code under test must not depend on a long-lived loop.
    """

    def __init__(self, app: Any, base_url: str = "https://hook.test") -> None:
        self.app = app
        self.base_url = base_url

    def request(self, method: str, url: str, **kwargs: Any) -> Any:
        import asyncio

        import httpx

        async def go() -> Any:
            transport = httpx.ASGITransport(app=self.app)
            async with httpx.AsyncClient(transport=transport, base_url=self.base_url) as client:
                return await client.request(method, url, **kwargs)

        return asyncio.run(go())

    def post(self, url: str, **kwargs: Any) -> Any:
        return self.request("POST", url, **kwargs)

    def get(self, url: str, **kwargs: Any) -> Any:
        return self.request("GET", url, **kwargs)
