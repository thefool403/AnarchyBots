"""FastAPI and Flask integrations plus the missing-optional-dependency behaviour."""

from __future__ import annotations

import importlib
import sys
from concurrent.futures import ThreadPoolExecutor

import pytest
from wh_support import (
    NOW,
    OTHER_BOT_ID,
    OTHER_SECRET,
    SECRET,
    VECTORS,
    ASGIClient,
    build_delivery,
)

from AnarchyBots.exceptions import MissingDependencyError
from AnarchyBots.storage import MemoryStorage
from AnarchyBots.testing import FakeClock
from AnarchyBots.testing.factories import SAMPLE_BOT_ID
from AnarchyBots.webhook import WebhookRouter

pytestmark = pytest.mark.integration

ROUTE_A = "route-for-bot-a-0001"
ROUTE_B = "route-for-bot-b-0002"


# =========================================================================== FastAPI
@pytest.fixture
def fastapi_client(router: WebhookRouter) -> ASGIClient:
    from fastapi import FastAPI

    from AnarchyBots.webhook.fastapi_router import create_api_router

    app = FastAPI()
    app.include_router(create_api_router(router), prefix="/hooks")
    return ASGIClient(app)


def test_fastapi_accepts_and_queues_the_raw_body(
    fastapi_client: ASGIClient, storage: MemoryStorage
) -> None:
    delivery = build_delivery()
    response = fastapi_client.post(
        f"/hooks/{ROUTE_A}", content=delivery.body, headers=delivery.headers
    )
    assert response.status_code == 200
    (item,) = storage.queue.get_sync(SAMPLE_BOT_ID, limit=5)
    assert bytes(item.payload) == delivery.body


@pytest.mark.parametrize(
    "name", ["valid_pretty_body", "valid_unicode_body", "valid_unknown_event_type"]
)
def test_fastapi_does_not_reserialise_the_body(name: str) -> None:
    """The signature covers the raw bytes: a re-serialised body would never verify."""
    from fastapi import FastAPI

    from AnarchyBots.webhook.fastapi_router import create_api_router

    vector = next(v for v in VECTORS if v.name == name)
    clock = FakeClock(wall_start=float(vector.now))
    storage = MemoryStorage(clock=clock)
    router = WebhookRouter(dedup=storage.dedup, queue=storage.queue, clock=clock)
    router.register(ROUTE_A, bot_id=SAMPLE_BOT_ID, secrets=vector.secrets)
    app = FastAPI()
    app.include_router(create_api_router(router))
    response = ASGIClient(app).post(f"/{ROUTE_A}", content=vector.body, headers=vector.headers)
    assert response.status_code == 200


def test_fastapi_rejects_bad_requests(fastapi_client: ASGIClient) -> None:
    delivery = build_delivery()
    delivery.headers["X-Anarchy-Bot-Signature"] = "v1=" + "0" * 64
    assert (
        fastapi_client.post(
            f"/hooks/{ROUTE_A}", content=delivery.body, headers=delivery.headers
        ).status_code
        == 401
    )
    good = build_delivery()
    assert (
        fastapi_client.post(
            "/hooks/not-a-real-route", content=good.body, headers=good.headers
        ).status_code
        == 404
    )
    assert fastapi_client.get(f"/hooks/{ROUTE_A}").status_code == 405


def test_fastapi_hides_the_endpoint_from_the_public_schema(fastapi_client: ASGIClient) -> None:
    schema = fastapi_client.get("/openapi.json").json()
    assert not any("hooks" in path for path in schema["paths"])


def test_fastapi_router_path_is_validated(router: WebhookRouter) -> None:
    from AnarchyBots.webhook.fastapi_router import create_api_router

    with pytest.raises(ValueError, match="route"):
        create_api_router(router, path="/static")


# =========================================================================== Flask
@pytest.fixture
def flask_app(router: WebhookRouter):  # type: ignore[no-untyped-def]
    from flask import Flask

    from AnarchyBots.webhook.flask_blueprint import create_blueprint

    app = Flask(__name__)
    app.register_blueprint(create_blueprint(router), url_prefix="/hooks")
    return app


def test_flask_accepts_deduplicates_and_isolates_bots(flask_app, storage: MemoryStorage) -> None:  # type: ignore[no-untyped-def]
    client = flask_app.test_client()
    delivery = build_delivery()
    first = client.post(f"/hooks/{ROUTE_A}", data=delivery.body, headers=delivery.headers)
    again = client.post(f"/hooks/{ROUTE_A}", data=delivery.body, headers=delivery.headers)
    assert (first.status_code, again.status_code) == (200, 200)
    assert first.get_json() == {"ok": True}
    assert storage.queue.size_sync(SAMPLE_BOT_ID) == 1
    other = build_delivery(bot_id=OTHER_BOT_ID, secret=OTHER_SECRET, event_id="b-1")
    assert (
        client.post(f"/hooks/{ROUTE_A}", data=other.body, headers=other.headers).status_code == 401
    )
    assert (
        client.post(f"/hooks/{ROUTE_B}", data=other.body, headers=other.headers).status_code == 200
    )
    assert storage.queue.size_sync(OTHER_BOT_ID) == 1


def test_flask_rejections(flask_app, storage: MemoryStorage) -> None:  # type: ignore[no-untyped-def]
    client = flask_app.test_client()
    delivery = build_delivery()
    tampered = dict(delivery.headers)
    tampered["X-Anarchy-Bot-Signature"] = "v1=" + "0" * 64
    assert client.post(f"/hooks/{ROUTE_A}", data=delivery.body, headers=tampered).status_code == 401
    assert (
        client.post(
            "/hooks/unknown-route-0000", data=delivery.body, headers=delivery.headers
        ).status_code
        == 404
    )
    assert client.get(f"/hooks/{ROUTE_A}").status_code == 405
    assert storage.queue.size_sync(SAMPLE_BOT_ID) == 0


def test_flask_comma_joined_signature_values_are_rejected(flask_app) -> None:  # type: ignore[no-untyped-def]
    """WSGI servers join repeated headers with a comma: that must not verify."""
    delivery = build_delivery()
    headers = dict(delivery.headers)
    headers["X-Anarchy-Bot-Signature"] = f"{headers['X-Anarchy-Bot-Signature']}, v1={'0' * 64}"
    assert (
        flask_app.test_client()
        .post(f"/hooks/{ROUTE_A}", data=delivery.body, headers=headers)
        .status_code
        == 401
    )


def test_flask_body_limits(flask_app, router: WebhookRouter, storage: MemoryStorage) -> None:  # type: ignore[no-untyped-def]
    client = flask_app.test_client()
    delivery = build_delivery()
    huge = b"x" * 400_000
    assert client.post(f"/hooks/{ROUTE_A}", data=huge, headers=delivery.headers).status_code == 413

    # the test client rewrites Content-Length, so build the request by hand to make the header lie
    from AnarchyBots.webhook.flask_blueprint import handle_request

    with flask_app.test_request_context(
        f"/hooks/{ROUTE_A}",
        method="POST",
        data=b"{}",
        headers=delivery.headers,
        environ_overrides={"CONTENT_LENGTH": "999999999"},
    ):
        assert handle_request(router, ROUTE_A).status_code == 413
    assert storage.queue.size_sync(SAMPLE_BOT_ID) == 0


@pytest.mark.parametrize("name", ["valid_pretty_body", "valid_unicode_body"])
def test_flask_keeps_raw_bytes_intact(name: str) -> None:
    from flask import Flask

    from AnarchyBots.webhook.flask_blueprint import create_blueprint

    vector = next(v for v in VECTORS if v.name == name)
    clock = FakeClock(wall_start=float(vector.now))
    storage = MemoryStorage(clock=clock)
    router = WebhookRouter(dedup=storage.dedup, queue=storage.queue, clock=clock)
    router.register(ROUTE_A, bot_id=SAMPLE_BOT_ID, secrets=vector.secrets)
    app = Flask(__name__)
    app.register_blueprint(create_blueprint(router, rule="/<route>"))
    assert (
        app.test_client().post(f"/{ROUTE_A}", data=vector.body, headers=vector.headers).status_code
        == 200
    )


def test_flask_threaded_duplicate_deliveries_enqueue_once(
    flask_app, storage: MemoryStorage
) -> None:  # type: ignore[no-untyped-def]
    delivery = build_delivery()

    def one(_: int) -> int:
        client = flask_app.test_client()
        return client.post(
            f"/hooks/{ROUTE_A}", data=delivery.body, headers=delivery.headers
        ).status_code

    with ThreadPoolExecutor(max_workers=12) as pool:
        statuses = list(pool.map(one, range(48)))
    assert set(statuses) == {200}
    assert storage.queue.size_sync(SAMPLE_BOT_ID) == 1


def test_flask_blueprint_rule_is_validated(router: WebhookRouter) -> None:
    from AnarchyBots.webhook.flask_blueprint import create_blueprint

    with pytest.raises(ValueError, match="route"):
        create_blueprint(router, rule="/static")


def test_flask_does_not_use_the_async_resolver(storage: MemoryStorage) -> None:
    """Documented limit: resolver-backed routes need the async path; Flask sees them as 404."""
    from flask import Flask

    from AnarchyBots.webhook import BotWebhookConfig
    from AnarchyBots.webhook.flask_blueprint import create_blueprint

    calls: list[str] = []

    async def resolver(route: str) -> BotWebhookConfig | None:
        calls.append(route)
        return BotWebhookConfig(SAMPLE_BOT_ID, (SECRET,))

    clock = FakeClock(wall_start=float(NOW))
    router = WebhookRouter(dedup=storage.dedup, queue=storage.queue, clock=clock, resolver=resolver)
    app = Flask(__name__)
    app.register_blueprint(create_blueprint(router))
    delivery = build_delivery()
    assert (
        app.test_client()
        .post("/tenant-route-00001", data=delivery.body, headers=delivery.headers)
        .status_code
        == 404
    )
    assert calls == []


# =========================================================================== missing dependencies
@pytest.mark.parametrize(
    ("module", "blocked", "extra"),
    [
        ("AnarchyBots.webhook.starlette_app", "starlette", "webhook"),
        ("AnarchyBots.webhook.fastapi_router", "fastapi", "fastapi"),
        ("AnarchyBots.webhook.flask_blueprint", "flask", "flask"),
    ],
)
def test_missing_framework_gives_an_actionable_error(
    monkeypatch: pytest.MonkeyPatch, module: str, blocked: str, extra: str
) -> None:
    monkeypatch.delitem(sys.modules, module, raising=False)
    monkeypatch.setitem(sys.modules, blocked, None)  # makes ``import <blocked>`` raise ImportError
    with pytest.raises(MissingDependencyError) as info:
        importlib.import_module(module)
    message = str(info.value)
    assert f'pip install "AnarchyBots[{extra}]"' in message or f"[{extra}]" in message
    assert blocked in message


def test_the_core_webhook_package_needs_no_framework(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in ("starlette", "fastapi", "flask"):
        monkeypatch.setitem(sys.modules, name, None)
    for name in [m for m in sys.modules if m.startswith("AnarchyBots.webhook")]:
        monkeypatch.delitem(sys.modules, name)
    module = importlib.import_module("AnarchyBots.webhook")
    assert module.WebhookVerifier is not None
    assert module.WebhookRouter is not None


def test_flask_unframed_bodies_are_bounded_while_streaming(
    flask_app, router: WebhookRouter, storage: MemoryStorage
) -> None:  # type: ignore[no-untyped-def]
    """No Content-Length at all (chunked/terminated input): the read itself enforces the limit."""
    from AnarchyBots.webhook.flask_blueprint import handle_request

    delivery = build_delivery()
    with flask_app.test_request_context(
        f"/hooks/{ROUTE_A}",
        method="POST",
        data=b"z" * 400_000,
        headers=delivery.headers,
        environ_overrides={"CONTENT_LENGTH": "", "wsgi.input_terminated": True},
    ):
        assert handle_request(router, ROUTE_A).status_code == 413
    assert storage.queue.size_sync(SAMPLE_BOT_ID) == 0
