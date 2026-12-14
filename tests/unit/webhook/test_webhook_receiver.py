"""The receive pipeline: verify -> dedup -> durable enqueue -> acknowledge."""

# ruff: noqa: TC001, PT018
from __future__ import annotations

import asyncio
import json
import logging
import threading
from concurrent.futures import ThreadPoolExecutor

import pytest
from wh_support import NOW, OTHER_BOT_ID, OTHER_SECRET, SECRET, Delivery, build_delivery

from AnarchyBots.exceptions import ConfigurationError
from AnarchyBots.storage import MemoryStorage
from AnarchyBots.testing import FakeClock
from AnarchyBots.testing.factories import SAMPLE_BOT_ID
from AnarchyBots.webhook import WebhookReceiver, WebhookResult, WebhookVerifier


class FlakyQueue:
    """Wraps a real queue; ``put`` can fail, stall on an event, or sleep."""

    def __init__(self, inner, *, failures: int = 0) -> None:  # type: ignore[no-untyped-def]
        self.inner = inner
        self.failures = failures
        self.put_calls = 0
        self.gate: asyncio.Event | None = None
        self.started = asyncio.Event()
        self.delay = 0.0

    async def put(self, bot_id: str, payload: bytes | str) -> str:
        self.put_calls += 1
        self.started.set()
        if self.gate is not None:
            await self.gate.wait()
        if self.delay:
            await asyncio.sleep(self.delay)
        if self.failures > 0:
            self.failures -= 1
            raise RuntimeError("queue down")
        return await self.inner.put(bot_id, payload)

    def put_sync(self, bot_id: str, payload: bytes | str) -> str:
        self.put_calls += 1
        if self.failures > 0:
            self.failures -= 1
            raise RuntimeError("queue down")
        return self.inner.put_sync(bot_id, payload)

    def __getattr__(self, name: str):  # type: ignore[no-untyped-def]
        return getattr(self.inner, name)


class FlakyDedup:
    """Wraps a dedup store; ``seen`` and/or ``forget`` can fail."""

    def __init__(self, inner, *, seen_fails: bool = False, forget_fails: int = 0) -> None:  # type: ignore[no-untyped-def]
        self.inner = inner
        self.seen_fails = seen_fails
        self.forget_fails = forget_fails
        self.seen_calls = 0

    async def seen(self, bot_id: str, event_id: str, *, ttl: float | None = None) -> bool:
        self.seen_calls += 1
        if self.seen_fails:
            raise RuntimeError("dedup down")
        return await self.inner.seen(bot_id, event_id, ttl=ttl)

    async def forget(self, bot_id: str, event_id: str) -> None:
        if self.forget_fails > 0:
            self.forget_fails -= 1
            raise RuntimeError("forget down")
        await self.inner.forget(bot_id, event_id)

    def seen_sync(self, bot_id: str, event_id: str, *, ttl: float | None = None) -> bool:
        self.seen_calls += 1
        if self.seen_fails:
            raise RuntimeError("dedup down")
        return self.inner.seen_sync(bot_id, event_id, ttl=ttl)

    def forget_sync(self, bot_id: str, event_id: str) -> None:
        if self.forget_fails > 0:
            self.forget_fails -= 1
            raise RuntimeError("forget down")
        self.inner.forget_sync(bot_id, event_id)


def make_receiver(
    storage: MemoryStorage, clock: FakeClock, *, queue=None, dedup=None, **kwargs
) -> WebhookReceiver:  # type: ignore[no-untyped-def]
    return WebhookReceiver(
        WebhookVerifier([SECRET], clock=clock),
        bot_id=SAMPLE_BOT_ID,
        dedup=dedup or storage.dedup,
        queue=queue or storage.queue,
        clock=clock,
        **kwargs,
    )


async def queued(storage: MemoryStorage, bot_id: str = SAMPLE_BOT_ID) -> list[bytes]:
    items = await storage.queue.get(bot_id, limit=100, visibility_timeout=0.001)
    return [bytes(i.payload) if not isinstance(i.payload, bytes) else i.payload for i in items]


# --------------------------------------------------------------------------- basics
async def test_accepted_delivery_is_durably_queued_verbatim(
    receiver: WebhookReceiver, storage: MemoryStorage
) -> None:
    delivery = build_delivery()
    result = await receiver.handle(delivery.body, delivery.headers)
    assert (result.status, result.action, result.ok) == (200, "accepted", True)
    assert result.event_id == delivery.event_id
    assert json.loads(result.body) == {"ok": True}
    assert await queued(storage) == [delivery.body]  # the exact verified bytes


async def test_duplicate_delivery_is_acknowledged_but_not_requeued(
    receiver: WebhookReceiver, storage: MemoryStorage
) -> None:
    delivery = build_delivery()
    first = await receiver.handle(delivery.body, delivery.headers)
    second = await receiver.handle(delivery.body, delivery.headers)
    assert first.action == "accepted"
    assert (second.status, second.action, second.ok) == (200, "duplicate", True)
    assert await storage.queue.size(SAMPLE_BOT_ID) == 1


async def test_retry_with_other_unsigned_headers_is_still_a_duplicate(
    receiver: WebhookReceiver, storage: MemoryStorage
) -> None:
    delivery = build_delivery()
    await receiver.handle(delivery.body, delivery.headers)
    retry = dict(delivery.headers)
    retry["X-Anarchy-Bot-Attempt"] = "2"
    retry["X-Anarchy-Bot-Event-Id"] = "something-else"
    result = await receiver.handle(delivery.body, retry)
    assert result.action == "duplicate"
    assert await storage.queue.size(SAMPLE_BOT_ID) == 1


async def test_ping_and_unknown_events_are_accepted(
    receiver: WebhookReceiver, storage: MemoryStorage
) -> None:
    ping = build_delivery(event_type="ping", event_id="ping-1")
    future = build_delivery(event_type="room.hologram", event_id="future-1")
    assert (await receiver.handle(ping.body, ping.headers)).action == "accepted"
    assert (await receiver.handle(future.body, future.headers)).action == "accepted"
    assert await storage.queue.size(SAMPLE_BOT_ID) == 2


async def test_different_events_are_all_queued(
    receiver: WebhookReceiver, storage: MemoryStorage
) -> None:
    for index in range(5):
        delivery = build_delivery(event_id=f"event-{index}")
        assert (await receiver.handle(delivery.body, delivery.headers)).action == "accepted"
    assert await storage.queue.size(SAMPLE_BOT_ID) == 5


# --------------------------------------------------------------------------- rejections
@pytest.mark.parametrize(
    ("mutate", "status"),
    [
        (lambda d: d.headers.__setitem__("X-Anarchy-Bot-Signature", "v1=" + "0" * 64), 401),
        (lambda d: d.headers.pop("X-Anarchy-Bot-Signature"), 401),
        (lambda d: d.headers.pop("X-Anarchy-Bot-Timestamp"), 401),
        (lambda d: d.headers.__setitem__("X-Anarchy-Bot-Timestamp", "1"), 401),
    ],
)
async def test_authenticity_failures_are_401_with_one_generic_body(
    receiver: WebhookReceiver,
    storage: MemoryStorage,
    mutate,
    status: int,  # type: ignore[no-untyped-def]
) -> None:
    delivery = build_delivery()
    mutate(delivery)
    result = await receiver.handle(delivery.body, delivery.headers)
    assert (result.status, result.action) == (status, "rejected")
    assert result.body == b'{"error":"unauthorized"}'
    assert await storage.queue.size(SAMPLE_BOT_ID) == 0


async def test_all_401_bodies_are_byte_identical_whatever_the_reason(
    receiver: WebhookReceiver,
) -> None:
    bodies = set()
    for tweak in ("sig", "ts", "missing", "stale", "mismatch"):
        delivery = build_delivery(bot_id=OTHER_BOT_ID if tweak == "mismatch" else SAMPLE_BOT_ID)
        if tweak == "sig":
            delivery.headers["X-Anarchy-Bot-Signature"] = "v1=" + "a" * 64
        elif tweak == "ts":
            delivery.headers["X-Anarchy-Bot-Timestamp"] = "abc"
        elif tweak == "missing":
            delivery.headers.clear()
        elif tweak == "stale":
            delivery = build_delivery(timestamp=NOW - 1000)
        result = await receiver.handle(delivery.body, delivery.headers)
        assert result.status == 401
        bodies.add(result.body)
    assert len(bodies) == 1


async def test_bot_mismatch_is_rejected_with_the_internal_reason(receiver: WebhookReceiver) -> None:
    delivery = build_delivery(bot_id=OTHER_BOT_ID)
    result = await receiver.handle(delivery.body, delivery.headers)
    assert (result.status, result.reason) == (401, "bot_mismatch")


async def test_oversized_body_is_413(storage: MemoryStorage, clock: FakeClock) -> None:
    receiver = make_receiver(storage, clock, max_body_bytes=1500)
    body = json.dumps(
        {"type": "ping", "eventId": "e", "botId": SAMPLE_BOT_ID, "p": "x" * 2000}
    ).encode()
    delivery = build_delivery(body=body, event_id="e")
    result = await receiver.handle(delivery.body, delivery.headers)
    assert (result.status, result.reason) == (413, "body_too_large")


async def test_declared_content_length_rejects_without_looking_at_the_body(
    receiver: WebhookReceiver,
) -> None:
    result = await receiver.handle(b"", {}, content_length=10_000_000)
    assert (result.status, result.reason) == (413, "body_too_large")


async def test_authentic_garbage_is_400(receiver: WebhookReceiver, storage: MemoryStorage) -> None:
    delivery = build_delivery(body=b"definitely not json", event_id="x")
    result = await receiver.handle(delivery.body, delivery.headers)
    assert (result.status, result.reason) == (400, "bad_body")
    assert await storage.queue.size(SAMPLE_BOT_ID) == 0


async def test_content_type_is_only_enforced_when_asked(
    storage: MemoryStorage, clock: FakeClock
) -> None:
    delivery = build_delivery()
    lenient = make_receiver(storage, clock)
    assert (await lenient.handle(delivery.body, delivery.headers, content_type="text/plain")).ok
    other = MemoryStorage(clock=clock)
    strict = make_receiver(other, clock, require_json_content_type=True)
    assert (
        await strict.handle(delivery.body, delivery.headers, content_type="text/plain")
    ).status == 415
    assert (await strict.handle(delivery.body, delivery.headers)).status == 415
    assert (
        await strict.handle(
            delivery.body, delivery.headers, content_type="Application/JSON; charset=utf-8"
        )
    ).ok


async def test_rejected_deliveries_never_touch_the_dedup_store_or_queue(
    storage: MemoryStorage, clock: FakeClock
) -> None:
    dedup = FlakyDedup(storage.dedup)
    queue = FlakyQueue(storage.queue)
    receiver = make_receiver(storage, clock, dedup=dedup, queue=queue)
    for _ in range(50):
        delivery = build_delivery()
        delivery.headers["X-Anarchy-Bot-Signature"] = "v1=" + "f" * 64
        assert (await receiver.handle(delivery.body, delivery.headers)).status == 401
    assert dedup.seen_calls == 0
    assert queue.put_calls == 0


# --------------------------------------------------------------------------- failure semantics
async def test_failed_enqueue_is_503_and_the_retry_is_accepted(
    storage: MemoryStorage, clock: FakeClock
) -> None:
    queue = FlakyQueue(storage.queue, failures=1)
    receiver = make_receiver(storage, clock, queue=queue)
    delivery = build_delivery()
    first = await receiver.handle(delivery.body, delivery.headers)
    assert (first.status, first.action, first.reason) == (503, "failed", "enqueue_failed")
    assert not first.ok
    assert await storage.queue.size(SAMPLE_BOT_ID) == 0
    retry = await receiver.handle(delivery.body, delivery.headers)  # NOT swallowed as a duplicate
    assert (retry.status, retry.action) == (200, "accepted")
    assert await storage.queue.size(SAMPLE_BOT_ID) == 1


async def test_failed_dedup_lookup_is_503_and_nothing_is_queued(
    storage: MemoryStorage, clock: FakeClock
) -> None:
    receiver = make_receiver(storage, clock, dedup=FlakyDedup(storage.dedup, seen_fails=True))
    delivery = build_delivery()
    result = await receiver.handle(delivery.body, delivery.headers)
    assert (result.status, result.reason) == (503, "dedup_unavailable")
    assert await storage.queue.size(SAMPLE_BOT_ID) == 0


async def test_failed_unmark_is_remembered_so_the_retry_still_succeeds(
    storage: MemoryStorage, clock: FakeClock, caplog: pytest.LogCaptureFixture
) -> None:
    dedup = FlakyDedup(storage.dedup, forget_fails=1)
    queue = FlakyQueue(storage.queue, failures=1)
    receiver = make_receiver(storage, clock, dedup=dedup, queue=queue)
    delivery = build_delivery()
    with caplog.at_level(logging.ERROR, logger="AnarchyBots"):
        first = await receiver.handle(delivery.body, delivery.headers)
    assert first.status == 503
    # the mark is still in the store (forget failed), yet the retry must be queued
    retry = await receiver.handle(delivery.body, delivery.headers)
    assert (retry.status, retry.action) == (200, "accepted")
    assert await storage.queue.size(SAMPLE_BOT_ID) == 1
    again = await receiver.handle(delivery.body, delivery.headers)
    assert again.action == "duplicate"
    assert any("unmark_failed" in r.getMessage() for r in caplog.records)


async def test_unexpected_hook_errors_never_break_the_pipeline(
    storage: MemoryStorage, clock: FakeClock, caplog: pytest.LogCaptureFixture
) -> None:
    seen: list[WebhookResult] = []

    def hook(result: WebhookResult) -> None:
        seen.append(result)
        raise RuntimeError("metrics backend exploded")

    receiver = make_receiver(storage, clock, on_result=hook)
    delivery = build_delivery()
    with caplog.at_level(logging.ERROR, logger="AnarchyBots"):
        result = await receiver.handle(delivery.body, delivery.headers)
    assert result.ok
    assert [r.action for r in seen] == ["accepted"]
    assert "on_result hook failed" in caplog.text


# --------------------------------------------------------------------------- concurrency
async def test_concurrent_duplicate_deliveries_yield_exactly_one_enqueue(
    storage: MemoryStorage, clock: FakeClock
) -> None:
    queue = FlakyQueue(storage.queue)
    queue.delay = 0.01  # a slow queue widens the race window
    receiver = make_receiver(storage, clock, queue=queue)
    delivery = build_delivery()
    results = await asyncio.gather(
        *(receiver.handle(delivery.body, delivery.headers) for _ in range(30))
    )
    assert queue.put_calls == 1
    assert await storage.queue.size(SAMPLE_BOT_ID) == 1
    assert all(r.status == 200 for r in results)
    assert sorted(r.action for r in results) == ["accepted"] + ["duplicate"] * 29


async def test_concurrent_duplicates_when_the_queue_fails_all_get_503_then_retry_works(
    storage: MemoryStorage, clock: FakeClock
) -> None:
    queue = FlakyQueue(storage.queue, failures=1)
    queue.delay = 0.005
    receiver = make_receiver(storage, clock, queue=queue)
    delivery = build_delivery()
    results = await asyncio.gather(
        *(receiver.handle(delivery.body, delivery.headers) for _ in range(10))
    )
    assert {r.status for r in results} == {
        503
    }  # nobody was told "ok" for an event that is not stored
    assert await storage.queue.size(SAMPLE_BOT_ID) == 0
    assert (await receiver.handle(delivery.body, delivery.headers)).action == "accepted"
    assert await storage.queue.size(SAMPLE_BOT_ID) == 1


async def test_many_distinct_events_in_parallel_are_all_queued(
    storage: MemoryStorage, clock: FakeClock
) -> None:
    receiver = make_receiver(storage, clock)
    deliveries = [build_delivery(event_id=f"evt-{i}") for i in range(100)]
    results = await asyncio.gather(*(receiver.handle(d.body, d.headers) for d in deliveries))
    assert {r.action for r in results} == {"accepted"}
    assert await storage.queue.size(SAMPLE_BOT_ID) == 100


async def test_cancelled_request_cannot_leave_an_event_marked_but_not_queued(
    storage: MemoryStorage, clock: FakeClock
) -> None:
    queue = FlakyQueue(storage.queue)
    queue.gate = asyncio.Event()
    receiver = make_receiver(storage, clock, queue=queue)
    delivery = build_delivery()
    request = asyncio.create_task(receiver.handle(delivery.body, delivery.headers))
    await asyncio.wait_for(queue.started.wait(), 1)
    request.cancel()  # the client disconnects while the enqueue is in flight
    with pytest.raises(asyncio.CancelledError):
        await request
    assert receiver.pending_commits == 1  # the commit survives the cancellation
    queue.gate.set()
    await receiver.aclose(timeout=2)
    assert receiver.pending_commits == 0
    assert await storage.queue.size(SAMPLE_BOT_ID) == 1  # stored, and the mark is consistent
    other = make_receiver(storage, clock, queue=FlakyQueue(storage.queue))
    assert (await other.handle(delivery.body, delivery.headers)).action == "duplicate"


async def test_cancellation_with_a_failing_queue_unmarks_the_event(
    storage: MemoryStorage, clock: FakeClock
) -> None:
    queue = FlakyQueue(storage.queue, failures=1)
    queue.gate = asyncio.Event()
    receiver = make_receiver(storage, clock, queue=queue)
    delivery = build_delivery()
    request = asyncio.create_task(receiver.handle(delivery.body, delivery.headers))
    await asyncio.wait_for(queue.started.wait(), 1)
    request.cancel()
    with pytest.raises(asyncio.CancelledError):
        await request
    queue.gate.set()
    await receiver.aclose(timeout=2)
    assert await storage.queue.size(SAMPLE_BOT_ID) == 0
    fresh = make_receiver(storage, clock)
    assert (await fresh.handle(delivery.body, delivery.headers)).action == "accepted"


async def test_a_cancelled_waiter_does_not_cancel_the_leader(
    storage: MemoryStorage, clock: FakeClock
) -> None:
    queue = FlakyQueue(storage.queue)
    queue.gate = asyncio.Event()
    receiver = make_receiver(storage, clock, queue=queue)
    delivery = build_delivery()
    leader = asyncio.create_task(receiver.handle(delivery.body, delivery.headers))
    await asyncio.wait_for(queue.started.wait(), 1)
    waiter = asyncio.create_task(receiver.handle(delivery.body, delivery.headers))
    await asyncio.sleep(0)
    waiter.cancel()
    with pytest.raises(asyncio.CancelledError):
        await waiter
    queue.gate.set()
    assert (await leader).action == "accepted"
    assert await storage.queue.size(SAMPLE_BOT_ID) == 1


async def test_no_in_flight_bookkeeping_is_left_behind(
    receiver: WebhookReceiver,
) -> None:
    for index in range(20):
        delivery = build_delivery(event_id=f"e-{index}")
        await receiver.handle(delivery.body, delivery.headers)
    assert receiver._inflight == {}
    assert receiver.pending_commits == 0


# --------------------------------------------------------------------------- isolation
async def test_two_bots_share_stores_without_crosstalk(
    storage: MemoryStorage, clock: FakeClock
) -> None:
    a = make_receiver(storage, clock)
    b = WebhookReceiver(
        WebhookVerifier([OTHER_SECRET], clock=clock),
        bot_id=OTHER_BOT_ID,
        dedup=storage.dedup,
        queue=storage.queue,
        clock=clock,
    )
    same_event_id = "7c8d9e0f-1a2b-4c3d-8e4f-0000000000ff"
    for_a = build_delivery(event_id=same_event_id)
    for_b = build_delivery(event_id=same_event_id, bot_id=OTHER_BOT_ID, secret=OTHER_SECRET)
    assert (await a.handle(for_a.body, for_a.headers)).action == "accepted"
    assert (
        await b.handle(for_b.body, for_b.headers)
    ).action == "accepted"  # same eventId, other bot
    assert await storage.queue.size(SAMPLE_BOT_ID) == 1
    assert await storage.queue.size(OTHER_BOT_ID) == 1
    # credentials do not cross: bot A's secret does not open bot B's receiver
    assert (await b.handle(for_a.body, for_a.headers)).status == 401
    assert (await a.handle(for_b.body, for_b.headers)).status == 401


# --------------------------------------------------------------------------- replay protection
async def test_replay_inside_the_window_is_a_harmless_duplicate_and_outside_is_stale(
    receiver: WebhookReceiver, storage: MemoryStorage, clock: FakeClock
) -> None:
    delivery = build_delivery()
    assert (await receiver.handle(delivery.body, delivery.headers)).action == "accepted"
    clock.advance(200)
    assert (await receiver.handle(delivery.body, delivery.headers)).action == "duplicate"
    clock.advance(200)  # 400 s old now
    replay = await receiver.handle(delivery.body, delivery.headers)
    assert (replay.status, replay.reason) == (401, "stale_timestamp")
    assert await storage.queue.size(SAMPLE_BOT_ID) == 1


# --------------------------------------------------------------------------- lifecycle & config
async def test_closed_receiver_answers_503_and_waits_for_commits(
    storage: MemoryStorage, clock: FakeClock
) -> None:
    receiver = make_receiver(storage, clock)
    await receiver.aclose()
    delivery = build_delivery()
    result = await receiver.handle(delivery.body, delivery.headers)
    assert (result.status, result.reason) == (503, "closed")


def test_construction_is_validated(storage: MemoryStorage, clock: FakeClock) -> None:
    verifier = WebhookVerifier([SECRET], clock=clock)
    common = {"dedup": storage.dedup, "queue": storage.queue}
    with pytest.raises(ConfigurationError):
        WebhookReceiver(verifier, bot_id="", **common)
    with pytest.raises(ConfigurationError, match="replay"):
        WebhookReceiver(verifier, bot_id=SAMPLE_BOT_ID, dedup_ttl=599, **common)
    with pytest.raises(ConfigurationError):
        WebhookReceiver(verifier, bot_id=SAMPLE_BOT_ID, max_body_bytes=0, **common)
    receiver = WebhookReceiver(verifier, bot_id=SAMPLE_BOT_ID, **common)
    assert receiver.verifier is verifier
    assert "bot_id" in repr(receiver)
    assert SECRET not in repr(receiver)


# --------------------------------------------------------------------------- blocking flavour
def test_handle_sync_accepts_then_deduplicates(
    receiver: WebhookReceiver, storage: MemoryStorage
) -> None:
    delivery = build_delivery()
    assert receiver.handle_sync(delivery.body, delivery.headers).action == "accepted"
    assert receiver.handle_sync(delivery.body, delivery.headers).action == "duplicate"
    assert storage.queue.size_sync(SAMPLE_BOT_ID) == 1


def test_handle_sync_rejects_like_the_async_flavour(receiver: WebhookReceiver) -> None:
    delivery = build_delivery()
    delivery.headers["X-Anarchy-Bot-Signature"] = "v1=" + "1" * 64
    assert receiver.handle_sync(delivery.body, delivery.headers).status == 401
    assert receiver.handle_sync(b"x" * 300_000, {}).status == 413


def test_handle_sync_failure_and_retry(storage: MemoryStorage, clock: FakeClock) -> None:
    queue = FlakyQueue(storage.queue, failures=1)
    receiver = make_receiver(storage, clock, queue=queue)
    delivery = build_delivery()
    assert receiver.handle_sync(delivery.body, delivery.headers).status == 503
    assert receiver.handle_sync(delivery.body, delivery.headers).action == "accepted"
    assert storage.queue.size_sync(SAMPLE_BOT_ID) == 1


def test_handle_sync_failed_unmark_and_failed_dedup(
    storage: MemoryStorage, clock: FakeClock
) -> None:
    dedup = FlakyDedup(storage.dedup, forget_fails=1)
    queue = FlakyQueue(storage.queue, failures=1)
    receiver = make_receiver(storage, clock, dedup=dedup, queue=queue)
    delivery = build_delivery()
    assert receiver.handle_sync(delivery.body, delivery.headers).status == 503
    assert receiver.handle_sync(delivery.body, delivery.headers).action == "accepted"
    broken = make_receiver(
        MemoryStorage(clock=clock), clock, dedup=FlakyDedup(storage.dedup, seen_fails=True)
    )
    assert broken.handle_sync(delivery.body, delivery.headers).reason == "dedup_unavailable"


def test_handle_sync_concurrent_duplicates_yield_one_enqueue(
    storage: MemoryStorage, clock: FakeClock
) -> None:
    gate = threading.Event()

    class SlowQueue(FlakyQueue):
        def put_sync(self, bot_id: str, payload: bytes | str) -> str:
            gate.wait(2)
            return super().put_sync(bot_id, payload)

    queue = SlowQueue(storage.queue)
    receiver = make_receiver(storage, clock, queue=queue)
    delivery = build_delivery()
    with ThreadPoolExecutor(max_workers=16) as pool:
        futures = [
            pool.submit(receiver.handle_sync, delivery.body, delivery.headers) for _ in range(16)
        ]
        threading.Timer(0.05, gate.set).start()
        results = [f.result(timeout=30) for f in futures]
    assert queue.put_calls == 1
    assert sorted(r.action for r in results) == ["accepted"] + ["duplicate"] * 15
    assert storage.queue.size_sync(SAMPLE_BOT_ID) == 1


def test_handle_sync_waiters_see_the_leaders_failure(
    storage: MemoryStorage, clock: FakeClock
) -> None:
    gate = threading.Event()

    class SlowFailingQueue(FlakyQueue):
        def put_sync(self, bot_id: str, payload: bytes | str) -> str:
            gate.wait(2)
            raise RuntimeError("queue down")

    receiver = make_receiver(storage, clock, queue=SlowFailingQueue(storage.queue))
    delivery = build_delivery()
    with ThreadPoolExecutor(max_workers=8) as pool:
        futures = [
            pool.submit(receiver.handle_sync, delivery.body, delivery.headers) for _ in range(8)
        ]
        threading.Timer(0.05, gate.set).start()
        results = [f.result(timeout=30) for f in futures]
    assert {r.status for r in results} == {503}


def test_close_makes_handle_sync_answer_503(receiver: WebhookReceiver) -> None:
    receiver.close()
    delivery = build_delivery()
    assert receiver.handle_sync(delivery.body, delivery.headers).reason == "closed"


def test_unmarked_memory_is_bounded(receiver: WebhookReceiver) -> None:
    for index in range(5000):
        receiver._remember_unmarked(f"id-{index}")
    assert len(receiver._unmarked) == 1024
    assert receiver._take_unmarked("id-4999")
    assert not receiver._take_unmarked("id-0")


def test_result_helper_types() -> None:
    ok = WebhookResult(status=204, action="accepted")
    bad = WebhookResult(status=503, action="failed")
    assert ok.ok and not bad.ok
    assert Delivery is not None


# --------------------------------------------------------------------------- TLS-terminating proxy
@pytest.mark.parametrize(
    ("forwarded", "status"),
    [
        ([("X-Forwarded-Proto", "https")], 200),
        ([("x-forwarded-proto", "HTTPS")], 200),
        ([("X-Forwarded-Proto", " https ")], 200),
        ([("X-Forwarded-Proto", "http")], 400),
        ([("X-Forwarded-Proto", "https,http")], 400),
        ([("X-Forwarded-Proto", "https"), ("X-Forwarded-Proto", "https")], 400),
        ([], 400),
    ],
)
async def test_https_proxy_header_is_enforced_strictly_when_required(
    storage: MemoryStorage,
    clock: FakeClock,
    forwarded,
    status: int,  # type: ignore[no-untyped-def]
) -> None:
    receiver = make_receiver(storage, clock, require_https_proxy_header=True)
    delivery = build_delivery()
    pairs = [*delivery.headers.items(), *forwarded]
    result = await receiver.handle(delivery.body, pairs)
    assert result.status == status
    if status == 400:
        assert result.reason == "insecure_transport"
        assert await storage.queue.size(SAMPLE_BOT_ID) == 0


async def test_https_proxy_header_is_not_required_by_default(receiver: WebhookReceiver) -> None:
    delivery = build_delivery()
    assert (await receiver.handle(delivery.body, delivery.headers)).ok


async def test_from_config_builds_a_working_receiver(
    storage: MemoryStorage, clock: FakeClock
) -> None:
    from pydantic import SecretStr

    from AnarchyBots.config import WebhookConfig

    config = WebhookConfig(secrets=(SecretStr(SECRET),), require_https_proxy_header=True)
    receiver = WebhookReceiver.from_config(
        config, bot_id=SAMPLE_BOT_ID, dedup=storage.dedup, queue=storage.queue, clock=clock
    )
    delivery = build_delivery()
    assert (await receiver.handle(delivery.body, delivery.headers)).reason == "insecure_transport"
    secure = [*delivery.headers.items(), ("X-Forwarded-Proto", "https")]
    assert (await receiver.handle(delivery.body, secure)).action == "accepted"
    lax = WebhookReceiver.from_config(
        config,
        bot_id=SAMPLE_BOT_ID,
        dedup=storage.dedup,
        queue=storage.queue,
        clock=clock,
        require_https_proxy_header=False,
    )
    assert (await lax.handle(delivery.body, delivery.headers)).action == "duplicate"
