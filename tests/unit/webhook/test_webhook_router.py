"""Multi-bot routing: registry, async resolver, rotation, and the no-oracle unknown-route path."""

# ruff: noqa: TC001
from __future__ import annotations

import asyncio

import pytest
from wh_support import NOW, OTHER_BOT_ID, OTHER_SECRET, SECRET, build_delivery

from AnarchyBots.exceptions import ConfigurationError
from AnarchyBots.storage import MemoryStorage
from AnarchyBots.testing import FakeClock
from AnarchyBots.testing.factories import SAMPLE_BOT_ID
from AnarchyBots.webhook import (
    BotWebhookConfig,
    WebhookResult,
    WebhookRouter,
    WebhookVerifier,
    is_valid_route,
)

ROUTE_A = "route-for-bot-a-0001"
ROUTE_B = "route-for-bot-b-0002"


@pytest.fixture
def router(storage: MemoryStorage, clock: FakeClock) -> WebhookRouter:
    router = WebhookRouter(dedup=storage.dedup, queue=storage.queue, clock=clock)
    router.register(ROUTE_A, bot_id=SAMPLE_BOT_ID, secrets=[SECRET])
    router.register(ROUTE_B, bot_id=OTHER_BOT_ID, secrets=[OTHER_SECRET])
    return router


def for_a(**kw):  # type: ignore[no-untyped-def]
    return build_delivery(**kw)


def for_b(**kw):  # type: ignore[no-untyped-def]
    return build_delivery(bot_id=OTHER_BOT_ID, secret=OTHER_SECRET, **kw)


# --------------------------------------------------------------------------- registry
async def test_each_route_reaches_its_own_bot(
    router: WebhookRouter, storage: MemoryStorage
) -> None:
    a, b = for_a(), for_b(event_id="evt-b")
    assert (await router.handle(ROUTE_A, a.body, a.headers)).action == "accepted"
    assert (await router.handle(ROUTE_B, b.body, b.headers)).action == "accepted"
    assert await storage.queue.size(SAMPLE_BOT_ID) == 1
    assert await storage.queue.size(OTHER_BOT_ID) == 1


async def test_a_route_is_not_an_identity(router: WebhookRouter, storage: MemoryStorage) -> None:
    """Bot B's genuinely signed delivery posted to bot A's route must not be accepted."""
    b = for_b(event_id="evt-b")
    result = await router.handle(ROUTE_A, b.body, b.headers)
    assert result.status == 401
    assert await storage.queue.size(SAMPLE_BOT_ID) == 0
    assert await storage.queue.size(OTHER_BOT_ID) == 0


async def test_a_leaked_secret_cannot_forge_another_bots_events(
    storage: MemoryStorage, clock: FakeClock
) -> None:
    router = WebhookRouter(dedup=storage.dedup, queue=storage.queue, clock=clock)
    router.register(ROUTE_A, bot_id=SAMPLE_BOT_ID, secrets=[SECRET])
    forged = build_delivery(
        bot_id=OTHER_BOT_ID, secret=SECRET
    )  # right secret, wrong bot in the body
    result = await router.handle(ROUTE_A, forged.body, forged.headers)
    assert (result.status, result.reason) == (401, "bot_mismatch")
    assert await storage.queue.size(OTHER_BOT_ID) == 0


async def test_two_routes_of_one_bot_share_dedup(
    router: WebhookRouter, storage: MemoryStorage
) -> None:
    router.register("second-route-same-bot", bot_id=SAMPLE_BOT_ID, secrets=[SECRET])
    a = for_a()
    assert (await router.handle(ROUTE_A, a.body, a.headers)).action == "accepted"
    assert (await router.handle("second-route-same-bot", a.body, a.headers)).action == "duplicate"


def test_route_validation(router: WebhookRouter) -> None:
    assert is_valid_route("abcdefgh")
    assert is_valid_route("A-b_c.d~e" + "x" * 30)
    for bad in (
        "short",
        "has space!!",
        "a/b/c/d/e/f/g",
        "x" * 129,
        "",
        "bad\nroute123",
        "ünïcödé-route",
    ):
        assert not is_valid_route(bad)
        with pytest.raises(ConfigurationError):
            router.register(bad, bot_id=SAMPLE_BOT_ID, secrets=[SECRET])


def test_duplicate_registration_and_limits(storage: MemoryStorage, clock: FakeClock) -> None:
    router = WebhookRouter(dedup=storage.dedup, queue=storage.queue, clock=clock, max_routes=2)
    router.register(ROUTE_A, bot_id=SAMPLE_BOT_ID, secrets=[SECRET])
    with pytest.raises(ConfigurationError, match="already"):
        router.register(ROUTE_A, bot_id=SAMPLE_BOT_ID, secrets=[SECRET])
    router.register(ROUTE_B, bot_id=OTHER_BOT_ID, secrets=[OTHER_SECRET])
    with pytest.raises(ConfigurationError, match="max_routes"):
        router.register("third-route-xx", bot_id="c", secrets=["s"])
    assert router.route_count == 2
    with pytest.raises(ConfigurationError):
        WebhookRouter(dedup=storage.dedup, queue=storage.queue, max_routes=0)
    with pytest.raises(ConfigurationError):
        WebhookRouter(dedup=storage.dedup, queue=storage.queue, cache_ttl=0)


async def test_routes_can_be_removed_and_added_while_serving(
    router: WebhookRouter, storage: MemoryStorage
) -> None:
    a = for_a()
    assert (await router.handle(ROUTE_A, a.body, a.headers)).ok
    assert await router.aremove(ROUTE_A) is True
    assert await router.aremove(ROUTE_A) is False
    assert (await router.handle(ROUTE_A, a.body, a.headers)).status == 404
    router.register(ROUTE_A, bot_id=SAMPLE_BOT_ID, secrets=[SECRET])
    assert (
        await router.handle(ROUTE_A, a.body, a.headers)
    ).action == "duplicate"  # dedup state survived
    assert router.get(ROUTE_A) is not None
    assert router.remove("nope-nope-nope") is None


async def test_prebuilt_receivers_can_be_mounted(
    router: WebhookRouter, storage: MemoryStorage, clock: FakeClock
) -> None:
    from AnarchyBots.webhook import WebhookReceiver, WebhookVerifier

    custom = WebhookReceiver(
        WebhookVerifier(["custom-secret"], clock=clock),
        bot_id=SAMPLE_BOT_ID,
        dedup=storage.dedup,
        queue=storage.queue,
        clock=clock,
        max_body_bytes=2048,
    )
    router.add_receiver("custom-route-1", custom)
    assert router.body_limit_for("custom-route-1") == 2048
    assert router.body_limit_for(ROUTE_A) == router.max_body_bytes
    assert router.body_limit_for("unknown-route-1") == router.max_body_bytes
    with pytest.raises(ConfigurationError):
        router.add_receiver("custom-route-1", custom)
    with pytest.raises(ConfigurationError):
        router.add_receiver("x", custom)


# --------------------------------------------------------------------------- unknown routes
async def test_unknown_route_is_404_and_still_does_the_signature_work(
    router: WebhookRouter, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls = 0
    decoy = router._decoy
    real = WebhookVerifier.verify_signature

    def spy(self, body, headers):  # type: ignore[no-untyped-def]
        nonlocal calls
        calls += self is decoy
        return real(self, body, headers)

    monkeypatch.setattr(WebhookVerifier, "verify_signature", spy)
    delivery = for_a()
    result = await router.handle("unknown-route-zzz", delivery.body, delivery.headers)
    assert (result.status, result.action, result.reason) == (404, "rejected", "unknown_route")
    assert result.body == b'{"error":"not_found"}'
    assert calls == 1
    # garbage that cannot even be parsed also gets the 404, never an exception
    assert (await router.handle("bad route!", b"", {})).status == 404


async def test_unknown_route_hook_failures_are_contained(
    storage: MemoryStorage, clock: FakeClock
) -> None:
    seen: list[WebhookResult] = []

    def hook(result: WebhookResult) -> None:
        seen.append(result)
        raise RuntimeError("boom")

    router = WebhookRouter(dedup=storage.dedup, queue=storage.queue, clock=clock, on_result=hook)
    assert (await router.handle("unknown-route-zzz", b"{}", {})).status == 404
    assert [r.reason for r in seen] == ["unknown_route"]


# --------------------------------------------------------------------------- resolver
class Resolver:
    """An async secret resolver standing in for a database."""

    def __init__(self) -> None:
        self.calls: list[str] = []
        self.configs: dict[str, BotWebhookConfig | None] = {}
        self.delay = 0.0
        self.fail = False

    async def __call__(self, route: str) -> BotWebhookConfig | None:
        self.calls.append(route)
        if self.delay:
            await asyncio.sleep(self.delay)
        if self.fail:
            raise ConnectionError("database down")
        return self.configs.get(route)


@pytest.fixture
def resolver() -> Resolver:
    r = Resolver()
    r.configs["tenant-route-00001"] = BotWebhookConfig(SAMPLE_BOT_ID, (SECRET,))
    return r


@pytest.fixture
def saas_router(storage: MemoryStorage, clock: FakeClock, resolver: Resolver) -> WebhookRouter:
    return WebhookRouter(
        dedup=storage.dedup, queue=storage.queue, clock=clock, resolver=resolver, cache_ttl=60
    )


async def test_resolver_provides_secrets_lazily_and_caches(
    saas_router: WebhookRouter, resolver: Resolver
) -> None:
    first, second = for_a(event_id="r-1"), for_a(event_id="r-2")
    assert (await saas_router.handle("tenant-route-00001", first.body, first.headers)).ok
    assert (await saas_router.handle("tenant-route-00001", second.body, second.headers)).ok
    assert resolver.calls == ["tenant-route-00001"]  # the second delivery hit the cache


async def test_cache_expiry_refreshes_secrets_and_keeps_dedup_state(
    saas_router: WebhookRouter, resolver: Resolver, clock: FakeClock
) -> None:
    delivery = for_a(event_id="r-1")
    assert (
        await saas_router.handle("tenant-route-00001", delivery.body, delivery.headers)
    ).action == "accepted"
    # the tenant rotates its secret in the database
    resolver.configs["tenant-route-00001"] = BotWebhookConfig(SAMPLE_BOT_ID, (OTHER_SECRET, SECRET))
    clock.advance(61)
    after = for_a(event_id="r-2", secret=OTHER_SECRET, timestamp=NOW + 61)
    assert (
        await saas_router.handle("tenant-route-00001", after.body, after.headers)
    ).action == "accepted"
    assert len(resolver.calls) == 2
    # the receiver (and so its dedup/in-flight state) was kept, only the secrets were swapped
    replay = for_a(event_id="r-1", timestamp=NOW + 61)
    assert (
        await saas_router.handle("tenant-route-00001", replay.body, replay.headers)
    ).action == "duplicate"


async def test_resolver_may_move_a_route_to_another_bot(
    saas_router: WebhookRouter, resolver: Resolver, clock: FakeClock, storage: MemoryStorage
) -> None:
    a = for_a(event_id="m-1")
    await saas_router.handle("tenant-route-00001", a.body, a.headers)
    resolver.configs["tenant-route-00001"] = BotWebhookConfig(OTHER_BOT_ID, (OTHER_SECRET,))
    clock.advance(61)
    b = for_b(event_id="m-2", timestamp=NOW + 61)
    assert (await saas_router.handle("tenant-route-00001", b.body, b.headers)).action == "accepted"
    assert await storage.queue.size(OTHER_BOT_ID) == 1


async def test_concurrent_lookups_of_one_route_are_coalesced(
    saas_router: WebhookRouter, resolver: Resolver
) -> None:
    resolver.delay = 0.02
    deliveries = [for_a(event_id=f"c-{i}") for i in range(20)]
    results = await asyncio.gather(
        *(saas_router.handle("tenant-route-00001", d.body, d.headers) for d in deliveries)
    )
    assert all(r.ok for r in results)
    assert resolver.calls == [
        "tenant-route-00001"
    ]  # one database hit for 20 simultaneous deliveries


async def test_unknown_resolver_routes_are_negatively_cached(
    saas_router: WebhookRouter, resolver: Resolver, clock: FakeClock
) -> None:
    delivery = for_a()
    for _ in range(10):
        assert (
            await saas_router.handle("garbage-route-0001", delivery.body, delivery.headers)
        ).status == 404
    assert resolver.calls == ["garbage-route-0001"]  # one lookup, then the negative cache answers
    clock.advance(6)
    await saas_router.handle("garbage-route-0001", delivery.body, delivery.headers)
    assert len(resolver.calls) == 2


async def test_malformed_routes_never_reach_the_resolver(
    saas_router: WebhookRouter, resolver: Resolver
) -> None:
    for route in ("x", "../../etc/passwd", "a b c d e f g h", "x" * 500):
        assert (await saas_router.handle(route, b"{}", {})).status == 404
    assert resolver.calls == []


async def test_resolver_failure_is_503_so_upstream_retries(
    saas_router: WebhookRouter, resolver: Resolver
) -> None:
    resolver.fail = True
    delivery = for_a()
    result = await saas_router.handle("tenant-route-00001", delivery.body, delivery.headers)
    assert (result.status, result.action, result.reason) == (503, "failed", "resolver_failed")
    resolver.fail = False  # the database is back: no poisoned cache entry
    assert (await saas_router.handle("tenant-route-00001", delivery.body, delivery.headers)).ok


async def test_resolver_cache_is_bounded(storage: MemoryStorage, clock: FakeClock) -> None:
    resolver = Resolver()
    router = WebhookRouter(
        dedup=storage.dedup, queue=storage.queue, clock=clock, resolver=resolver, max_routes=10
    )
    for index in range(50):
        route = f"tenant-route-{index:05d}"
        resolver.configs[route] = BotWebhookConfig(f"bot-{index}", (f"secret-{index}",))
        await router.handle(route, b"{}", {})
    assert len(router._cache) <= 10


async def test_static_routes_win_over_the_resolver(
    storage: MemoryStorage, clock: FakeClock, resolver: Resolver
) -> None:
    router = WebhookRouter(dedup=storage.dedup, queue=storage.queue, clock=clock, resolver=resolver)
    router.register("tenant-route-00001", bot_id=SAMPLE_BOT_ID, secrets=[SECRET])
    delivery = for_a()
    assert (await router.handle("tenant-route-00001", delivery.body, delivery.headers)).ok
    assert resolver.calls == []


def test_bot_config_validation_and_repr() -> None:
    with pytest.raises(ConfigurationError):
        BotWebhookConfig("", (SECRET,))
    with pytest.raises(ConfigurationError):
        BotWebhookConfig(SAMPLE_BOT_ID, ())
    assert SECRET not in repr(BotWebhookConfig(SAMPLE_BOT_ID, (SECRET,)))


# --------------------------------------------------------------------------- blocking flavour
def test_handle_sync_serves_registered_routes_only(
    router: WebhookRouter, storage: MemoryStorage
) -> None:
    a = for_a()
    assert router.handle_sync(ROUTE_A, a.body, a.headers).action == "accepted"
    assert router.handle_sync(ROUTE_A, a.body, a.headers).action == "duplicate"
    assert router.handle_sync("unknown-route-zzz", a.body, a.headers).status == 404
    assert storage.queue.size_sync(SAMPLE_BOT_ID) == 1


async def test_aclose_drains_every_receiver(router: WebhookRouter) -> None:
    await router.aclose(timeout=1)
    delivery = for_a()
    assert (await router.handle(ROUTE_A, delivery.body, delivery.headers)).reason == "closed"
    assert "routes=2" in repr(router)
    assert SECRET not in repr(router)


# --------------------------------------------------------------------------- many bots
async def test_one_hundred_bots_never_see_each_others_events(
    storage: MemoryStorage, clock: FakeClock
) -> None:
    router = WebhookRouter(dedup=storage.dedup, queue=storage.queue, clock=clock)
    count = 100
    for index in range(count):
        router.register(
            f"route-bot-{index:04d}", bot_id=f"bot-{index:04d}", secrets=[f"secret-{index:04d}"]
        )
    deliveries = [
        build_delivery(
            bot_id=f"bot-{index:04d}",
            secret=f"secret-{index:04d}",
            event_id="same-event-id-for-everyone",
        )
        for index in range(count)
    ]
    results = await asyncio.gather(
        *(router.handle(f"route-bot-{i:04d}", d.body, d.headers) for i, d in enumerate(deliveries))
    )
    assert {r.action for r in results} == {"accepted"}  # identical eventIds, still all accepted
    for index in range(count):
        assert await storage.queue.size(f"bot-{index:04d}") == 1
    # every wrong pairing is rejected
    wrong = await router.handle("route-bot-0001", deliveries[2].body, deliveries[2].headers)
    assert wrong.status == 401
    assert await storage.queue.size("bot-0001") == 1


async def test_router_passes_the_https_proxy_requirement_to_its_receivers(
    storage: MemoryStorage, clock: FakeClock
) -> None:
    router = WebhookRouter(
        dedup=storage.dedup, queue=storage.queue, clock=clock, require_https_proxy_header=True
    )
    router.register(ROUTE_A, bot_id=SAMPLE_BOT_ID, secrets=[SECRET])
    delivery = for_a()
    assert (
        await router.handle(ROUTE_A, delivery.body, delivery.headers)
    ).reason == "insecure_transport"
    secure = [*delivery.headers.items(), ("X-Forwarded-Proto", "https")]
    assert (await router.handle(ROUTE_A, delivery.body, secure)).action == "accepted"


async def test_cancelling_a_request_during_resolution_does_not_poison_the_router(
    storage: MemoryStorage, clock: FakeClock, resolver: Resolver
) -> None:
    resolver.delay = 0.05
    router = WebhookRouter(dedup=storage.dedup, queue=storage.queue, clock=clock, resolver=resolver)
    delivery = for_a()
    request = asyncio.create_task(
        router.handle("tenant-route-00001", delivery.body, delivery.headers)
    )
    await asyncio.sleep(0.01)
    request.cancel()
    with pytest.raises(asyncio.CancelledError):
        await request
    resolver.delay = 0
    assert (await router.handle("tenant-route-00001", delivery.body, delivery.headers)).ok
