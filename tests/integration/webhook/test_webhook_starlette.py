"""Starlette (ASGI) integration, exercised through the real framework and its test client."""

from __future__ import annotations

import asyncio
import json
from typing import Any

import pytest
from wh_support import NOW, OTHER_BOT_ID, OTHER_SECRET, SECRET, VECTORS, ASGIClient, build_delivery

from AnarchyBots.config import EventConfig
from AnarchyBots.events import Event, EventDispatcher
from AnarchyBots.storage import MemoryStorage
from AnarchyBots.testing import FakeClock
from AnarchyBots.testing.factories import SAMPLE_BOT_ID
from AnarchyBots.webhook import WebhookRouter, WebhookWorker
from AnarchyBots.webhook.starlette_app import create_webhook_app, webhook_routes

pytestmark = pytest.mark.integration

ROUTE_A = "route-for-bot-a-0001"
ROUTE_B = "route-for-bot-b-0002"


@pytest.fixture
def client(router: WebhookRouter) -> ASGIClient:
    return ASGIClient(create_webhook_app(router))


def post(client: ASGIClient, route: str, delivery, **kwargs: Any):  # type: ignore[no-untyped-def]
    return client.post(
        f"/webhooks/{route}", content=delivery.body, headers=delivery.headers, **kwargs
    )


def test_a_signed_event_is_accepted_and_queued(client: ASGIClient, storage: MemoryStorage) -> None:
    delivery = build_delivery()
    response = post(client, ROUTE_A, delivery)
    assert response.status_code == 200
    assert response.json() == {"ok": True}
    assert response.headers["content-type"] == "application/json"
    assert response.headers["cache-control"] == "no-store"
    (item,) = storage.queue.get_sync(SAMPLE_BOT_ID, limit=5)
    assert bytes(item.payload) == delivery.body


def test_a_redelivery_is_acknowledged_without_a_second_enqueue(
    client: ASGIClient, storage: MemoryStorage
) -> None:
    delivery = build_delivery()
    assert post(client, ROUTE_A, delivery).status_code == 200
    assert post(client, ROUTE_A, delivery).status_code == 200
    assert storage.queue.size_sync(SAMPLE_BOT_ID) == 1


def test_bad_signature_is_401_with_a_generic_body(
    client: ASGIClient, storage: MemoryStorage
) -> None:
    delivery = build_delivery()
    delivery.headers["X-Anarchy-Bot-Signature"] = "v1=" + "0" * 64
    response = post(client, ROUTE_A, delivery)
    assert response.status_code == 401
    assert response.json() == {"error": "unauthorized"}
    assert storage.queue.size_sync(SAMPLE_BOT_ID) == 0


def test_unknown_route_is_404_and_get_is_405(client: ASGIClient) -> None:
    delivery = build_delivery()
    assert post(client, "no-such-route-0000", delivery).status_code == 404
    assert client.get(f"/webhooks/{ROUTE_A}").status_code == 405
    assert client.get("/elsewhere").status_code == 404


def test_each_route_serves_only_its_own_bot(client: ASGIClient, storage: MemoryStorage) -> None:
    delivery_b = build_delivery(bot_id=OTHER_BOT_ID, secret=OTHER_SECRET, event_id="b-1")
    assert post(client, ROUTE_A, delivery_b).status_code == 401
    assert post(client, ROUTE_B, delivery_b).status_code == 200
    assert storage.queue.size_sync(OTHER_BOT_ID) == 1
    assert storage.queue.size_sync(SAMPLE_BOT_ID) == 0


@pytest.mark.parametrize(
    "name",
    [
        "valid",
        "valid_pretty_body",
        "valid_unicode_body",
        "valid_ping",
        "valid_unknown_event_type",
        "valid_retry_attempt_2",
    ],
)
def test_the_signed_fixture_vectors_survive_a_real_http_round_trip(name: str) -> None:
    """Exact raw bytes (whitespace, unicode, unknown types) reach the verifier untouched."""
    vector = next(v for v in VECTORS if v.name == name)
    storage = MemoryStorage(clock=FakeClock(wall_start=float(vector.now)))
    router = WebhookRouter(
        dedup=storage.dedup, queue=storage.queue, clock=FakeClock(wall_start=float(vector.now))
    )
    router.register(ROUTE_A, bot_id=SAMPLE_BOT_ID, secrets=vector.secrets)
    response = ASGIClient(create_webhook_app(router)).post(
        f"/webhooks/{ROUTE_A}", content=vector.body, headers=vector.headers
    )
    assert response.status_code == 200
    (item,) = storage.queue.get_sync(SAMPLE_BOT_ID, limit=5)
    assert bytes(item.payload) == vector.body


def test_every_bad_vector_is_refused_over_http() -> None:
    for vector in VECTORS:
        if vector.expected["valid"]:
            continue
        clock = FakeClock(wall_start=float(vector.now))
        storage = MemoryStorage(clock=clock)
        router = WebhookRouter(dedup=storage.dedup, queue=storage.queue, clock=clock)
        router.register(
            ROUTE_A, bot_id=vector.expect_bot_id or SAMPLE_BOT_ID, secrets=vector.secrets
        )
        response = ASGIClient(create_webhook_app(router)).post(
            f"/webhooks/{ROUTE_A}", content=vector.body, headers=vector.headers
        )
        assert response.status_code in {400, 401}, vector.name
        assert storage.queue.size_sync(vector.expect_bot_id or SAMPLE_BOT_ID) == 0, vector.name


# --------------------------------------------------------------------------- size guards
def test_declared_content_length_over_the_limit_is_413(client: ASGIClient) -> None:
    response = client.post(
        f"/webhooks/{ROUTE_A}",
        content=b"{}",
        headers={"Content-Length": "999999999"} | build_delivery().headers,
    )
    assert response.status_code in {400, 413}  # the HTTP stack may refuse the lie itself


def test_a_streamed_body_over_the_limit_is_413_without_content_length(
    client: ASGIClient, storage: MemoryStorage
) -> None:
    async def chunks():  # type: ignore[no-untyped-def]
        for _ in range(2000):  # 2000 x 1 KiB = 2 MiB, chunked transfer (no Content-Length)
            yield b"x" * 1024

    delivery = build_delivery()
    response = client.post(f"/webhooks/{ROUTE_A}", content=chunks(), headers=delivery.headers)
    assert response.status_code == 413
    assert storage.queue.size_sync(SAMPLE_BOT_ID) == 0


def _run_raw_asgi(
    app,
    path: str,
    headers: list[tuple[bytes, bytes]],
    chunks: list[bytes],
    *,
    disconnect: bool = False,
):  # type: ignore[no-untyped-def]
    """Call the ASGI app directly so Content-Length can LIE (httpx would refuse to)."""
    sent: list[dict[str, Any]] = []
    served = 0

    async def receive() -> dict[str, Any]:
        nonlocal served
        if served < len(chunks):
            served += 1
            more = disconnect or served < len(chunks)
            return {"type": "http.request", "body": chunks[served - 1], "more_body": more}
        return {"type": "http.disconnect"}

    async def send(message: dict[str, Any]) -> None:
        sent.append(message)

    scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": "POST",
        "path": path,
        "raw_path": path.encode(),
        "query_string": b"",
        "headers": headers,
        "client": ("127.0.0.1", 1),
        "server": ("test", 80),
        "scheme": "https",
        "root_path": "",
    }
    asyncio.run(app(scope, receive, send))
    start = next(m for m in sent if m["type"] == "http.response.start")
    return start["status"], served


def test_a_lying_content_length_cannot_smuggle_a_big_body(
    router: WebhookRouter, storage: MemoryStorage
) -> None:
    app = create_webhook_app(router)
    chunks = [b"y" * 65_536 for _ in range(40)]  # 2.5 MiB sent, 10 bytes declared
    status, served = _run_raw_asgi(
        app, f"/webhooks/{ROUTE_A}", [(b"content-length", b"10")], chunks
    )
    assert status == 413
    assert served < len(chunks)  # reading stopped early: the rest was never pulled in
    assert storage.queue.size_sync(SAMPLE_BOT_ID) == 0


def test_a_client_that_disconnects_mid_body_gets_a_clean_400(router: WebhookRouter) -> None:
    app = create_webhook_app(router)
    status, _ = _run_raw_asgi(
        app, f"/webhooks/{ROUTE_A}", [(b"content-length", b"500")], [b"partial"], disconnect=True
    )
    assert status == 400


# --------------------------------------------------------------------------- failure and ordering
def test_a_failing_queue_is_503_then_the_retry_succeeds(
    router: WebhookRouter, storage: MemoryStorage
) -> None:
    class FailingOnce:
        def __init__(self) -> None:
            self.failed = False

        async def put(self, bot_id: str, payload: bytes | str) -> str:
            if not self.failed:
                self.failed = True
                raise RuntimeError("down")
            return await storage.queue.put(bot_id, payload)

    flaky = WebhookRouter(
        dedup=storage.dedup, queue=FailingOnce(), clock=FakeClock(wall_start=float(NOW))
    )  # type: ignore[arg-type]
    flaky.register(ROUTE_A, bot_id=SAMPLE_BOT_ID, secrets=[SECRET])
    client = ASGIClient(create_webhook_app(flaky))
    delivery = build_delivery()
    assert post(client, ROUTE_A, delivery).status_code == 503
    assert storage.queue.size_sync(SAMPLE_BOT_ID) == 0
    assert post(client, ROUTE_A, delivery).status_code == 200
    assert storage.queue.size_sync(SAMPLE_BOT_ID) == 1


def test_handlers_run_after_the_http_answer_not_inside_it(
    client: ASGIClient, storage: MemoryStorage
) -> None:
    """The response arrives while the (slow) handler has not even started; the worker runs it later."""
    handled: list[str] = []
    delivery = build_delivery()
    response = post(client, ROUTE_A, delivery)
    assert response.status_code == 200
    assert handled == []

    async def consume() -> None:
        dispatcher = EventDispatcher(EventConfig(), bot_id=SAMPLE_BOT_ID)

        @dispatcher.on("message")
        async def slow(event: Event) -> None:
            await asyncio.sleep(0.01)
            handled.append(event.event_id)

        worker = WebhookWorker(storage.queue, SAMPLE_BOT_ID, dispatcher)
        await worker.run_once()
        assert await worker.drain(2)
        await dispatcher.aclose()

    asyncio.run(consume())
    assert handled == [delivery.event_id]
    assert storage.queue.size_sync(SAMPLE_BOT_ID) == 0


def test_concurrent_duplicate_requests_enqueue_once(
    router: WebhookRouter, storage: MemoryStorage
) -> None:
    import httpx

    app = create_webhook_app(router)
    delivery = build_delivery()

    async def run() -> list[int]:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="https://hook.test"
        ) as http:
            responses = await asyncio.gather(
                *(
                    http.post(
                        f"/webhooks/{ROUTE_A}", content=delivery.body, headers=delivery.headers
                    )
                    for _ in range(25)
                )
            )
        return [r.status_code for r in responses]

    assert set(asyncio.run(run())) == {200}
    assert storage.queue.size_sync(SAMPLE_BOT_ID) == 1


def test_one_hundred_bots_over_http_do_not_cross(storage: MemoryStorage, clock: FakeClock) -> None:
    router = WebhookRouter(dedup=storage.dedup, queue=storage.queue, clock=clock)
    for index in range(100):
        router.register(
            f"hundred-route-{index:04d}", bot_id=f"bot-{index:04d}", secrets=[f"secret-{index:04d}"]
        )
    client = ASGIClient(create_webhook_app(router))
    for index in range(100):
        delivery = build_delivery(
            bot_id=f"bot-{index:04d}", secret=f"secret-{index:04d}", event_id="shared-id"
        )
        assert post(client, f"hundred-route-{index:04d}", delivery).status_code == 200
        neighbour = (index + 1) % 100
        assert post(client, f"hundred-route-{neighbour:04d}", delivery).status_code in {401, 200}
    for index in range(100):
        assert storage.queue.size_sync(f"bot-{index:04d}") == 1


# --------------------------------------------------------------------------- API surface
def test_custom_path_and_validation(router: WebhookRouter) -> None:
    from starlette.applications import Starlette

    app = Starlette(routes=webhook_routes(router, "/hooks/{route}"))
    delivery = build_delivery()
    assert (
        ASGIClient(app)
        .post(f"/hooks/{ROUTE_A}", content=delivery.body, headers=delivery.headers)
        .status_code
        == 200
    )
    with pytest.raises(ValueError, match="route"):
        webhook_routes(router, "/hooks")


def test_the_resolver_backed_router_works_through_http(
    storage: MemoryStorage, clock: FakeClock
) -> None:
    from AnarchyBots.webhook import BotWebhookConfig

    async def resolver(route: str) -> BotWebhookConfig | None:
        return BotWebhookConfig(SAMPLE_BOT_ID, (SECRET,)) if route == "tenant-route-00001" else None

    router = WebhookRouter(dedup=storage.dedup, queue=storage.queue, clock=clock, resolver=resolver)
    client = ASGIClient(create_webhook_app(router))
    delivery = build_delivery()
    assert post(client, "tenant-route-00001", delivery).status_code == 200
    assert post(client, "tenant-route-99999", delivery).status_code == 404
    assert json.loads(post(client, "tenant-route-00001", delivery).content) == {"ok": True}
