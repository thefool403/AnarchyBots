"""Adversarial tests for webhook receiving (master prompt sections 17 and 28).

Each test names the attack it models. They run entirely in memory with synthetic secrets.
"""

# ruff: noqa: TC001
from __future__ import annotations

import asyncio
import hmac
import json
import logging
import random
import time

import pytest
from wh_support import NOW, OTHER_BOT_ID, OTHER_SECRET, SECRET, build_delivery

from AnarchyBots.exceptions import ConfigurationError, WebhookVerificationError
from AnarchyBots.storage import MemoryStorage
from AnarchyBots.testing import FakeClock
from AnarchyBots.testing.factories import SAMPLE_BOT_ID
from AnarchyBots.testing.signing import compute_signature
from AnarchyBots.webhook import (
    MAX_SECRETS,
    WebhookReceiver,
    WebhookRouter,
    WebhookVerifier,
)

pytestmark = pytest.mark.security


# --------------------------------------------------------------------------- comparison hygiene
def test_signature_lengths_are_checked_before_any_constant_time_compare(
    verifier: WebhookVerifier, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A short/long signature must be *rejected*, never fed to compare_digest (which would
    leak or throw depending on the implementation)."""
    operands: list[tuple[int, int]] = []
    real = hmac.compare_digest

    def spy(a, b):  # type: ignore[no-untyped-def]
        operands.append((len(a), len(b)))
        return real(a, b)

    monkeypatch.setattr("AnarchyBots.webhook.verify.hmac.compare_digest", spy)
    for length in range(140):
        delivery = build_delivery()
        delivery.headers["X-Anarchy-Bot-Signature"] = "v1=" + "a" * length
        with pytest.raises(WebhookVerificationError):
            verifier.verify(delivery.body, delivery.headers)
    assert all(a == b for a, b in operands)  # only ever equal-length digests were compared
    assert len(operands) == 1  # exactly one length (64) reached the comparison


def test_comparison_is_constant_time_primitive_for_every_secret(
    clock: FakeClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls = 0
    real = hmac.compare_digest

    def spy(a, b):  # type: ignore[no-untyped-def]
        nonlocal calls
        calls += 1
        return real(a, b)

    monkeypatch.setattr("AnarchyBots.webhook.verify.hmac.compare_digest", spy)
    verifier = WebhookVerifier([SECRET, OTHER_SECRET, "third"], clock=clock)
    delivery = build_delivery(secret=OTHER_SECRET)
    verifier.verify(delivery.body, delivery.headers)
    assert calls == 3  # no early exit when the second secret matches


def test_secret_count_is_capped_so_a_buggy_resolver_cannot_amplify_cpu(clock: FakeClock) -> None:
    WebhookVerifier([f"secret-{i}" for i in range(MAX_SECRETS)], clock=clock)
    with pytest.raises(ConfigurationError, match="At most"):
        WebhookVerifier([f"secret-{i}" for i in range(MAX_SECRETS + 1)], clock=clock)


# --------------------------------------------------------------------------- replay
async def test_replaying_a_captured_delivery_never_runs_the_event_twice(
    receiver: WebhookReceiver, storage: MemoryStorage
) -> None:
    captured = build_delivery()
    outcomes = [await receiver.handle(captured.body, captured.headers) for _ in range(50)]
    assert [r.action for r in outcomes] == ["accepted"] + ["duplicate"] * 49
    assert await storage.queue.size(SAMPLE_BOT_ID) == 1


async def test_replay_after_the_tolerance_window_is_rejected_even_if_the_mark_expired(
    receiver: WebhookReceiver, storage: MemoryStorage, clock: FakeClock
) -> None:
    captured = build_delivery()
    assert (await receiver.handle(captured.body, captured.headers)).action == "accepted"
    clock.advance(301)
    await storage.dedup.clear(SAMPLE_BOT_ID)  # worst case: the dedup mark is gone
    replay = await receiver.handle(captured.body, captured.headers)
    assert (replay.status, replay.reason) == (401, "stale_timestamp")
    assert await storage.queue.size(SAMPLE_BOT_ID) == 1


async def test_changing_the_timestamp_of_a_captured_delivery_invalidates_it(
    receiver: WebhookReceiver, clock: FakeClock
) -> None:
    captured = build_delivery()
    clock.advance(400)  # the original is stale now; an attacker "refreshes" the timestamp
    forged = dict(captured.headers)
    forged["X-Anarchy-Bot-Timestamp"] = str(int(clock.time()))
    result = await receiver.handle(captured.body, forged)
    assert (result.status, result.reason) == (401, "bad_signature")


# --------------------------------------------------------------------------- unsigned data is never trusted
async def test_the_header_event_id_never_decides_deduplication(
    receiver: WebhookReceiver, storage: MemoryStorage
) -> None:
    first = build_delivery(event_id="legit-event-1")
    await receiver.handle(first.body, first.headers)
    # attacker (or a buggy proxy) re-labels a NEW event with the header id of an old one
    second = build_delivery(event_id="legit-event-2")
    second.headers["X-Anarchy-Bot-Event-Id"] = "legit-event-1"
    result = await receiver.handle(second.body, second.headers)
    assert result.action == "accepted"
    assert result.event_id == "legit-event-2"
    assert await storage.queue.size(SAMPLE_BOT_ID) == 2


async def test_the_attempt_header_is_ignored_for_decisions(receiver: WebhookReceiver) -> None:
    delivery = build_delivery()
    for attempt in ("1", "99", "-5", "garbage", ""):
        delivery.headers["X-Anarchy-Bot-Attempt"] = attempt
        assert (await receiver.handle(delivery.body, delivery.headers)).ok


async def test_pre_marking_an_event_id_is_impossible_without_the_secret(
    receiver: WebhookReceiver, storage: MemoryStorage
) -> None:
    """Dedup poisoning: guess a future eventId and 'consume' it with an unsigned request."""
    victim = build_delivery(event_id="future-event-xyz")
    for _ in range(100):
        forged = build_delivery(event_id="future-event-xyz", secret="attackers-guess")
        assert (await receiver.handle(forged.body, forged.headers)).status == 401
    assert (await receiver.handle(victim.body, victim.headers)).action == "accepted"
    assert await storage.queue.size(SAMPLE_BOT_ID) == 1


# --------------------------------------------------------------------------- cross-bot confusion
async def test_the_secret_of_one_bot_cannot_inject_events_for_another(
    storage: MemoryStorage, clock: FakeClock
) -> None:
    router = WebhookRouter(dedup=storage.dedup, queue=storage.queue, clock=clock)
    router.register("route-victim-0001", bot_id=OTHER_BOT_ID, secrets=[OTHER_SECRET])
    router.register("route-attacker-02", bot_id=SAMPLE_BOT_ID, secrets=[SECRET])
    # the attacker owns SECRET; they sign an event *claiming* to be for the victim bot
    forged = build_delivery(bot_id=OTHER_BOT_ID, secret=SECRET)
    for route in ("route-victim-0001", "route-attacker-02"):
        result = await router.handle(route, forged.body, forged.headers)
        assert result.status == 401  # bad signature on the victim route, bot_mismatch on theirs
    assert await storage.queue.size(OTHER_BOT_ID) == 0
    assert await storage.queue.size(SAMPLE_BOT_ID) == 0


# --------------------------------------------------------------------------- parse-after-verify and bombs
async def test_unauthenticated_bodies_are_never_json_parsed(
    receiver: WebhookReceiver, monkeypatch: pytest.MonkeyPatch
) -> None:
    def forbidden(*args, **kwargs):  # type: ignore[no-untyped-def]
        raise AssertionError("an unauthenticated body was parsed")

    monkeypatch.setattr("AnarchyBots.webhook.verify.loads_limited", forbidden)
    monkeypatch.setattr("AnarchyBots.webhook.verify.parse_event", forbidden)
    bomb = b"[" * 100_000
    for headers in (
        {},
        {"X-Anarchy-Bot-Timestamp": str(NOW)},
        build_delivery(body=bomb).headers | {"X-Anarchy-Bot-Signature": "v1=" + "0" * 64},
    ):
        assert (await receiver.handle(bomb, headers)).status == 401


@pytest.mark.parametrize(
    "bomb",
    [
        b'{"type":"ping","eventId":"e","botId":"'
        + SAMPLE_BOT_ID.encode()
        + b'","x":'
        + b"[" * 100_000
        + b"]" * 100_000
        + b"}",
        b'{"type":"ping","eventId":"e","botId":"b","x":'
        + b'{"a":' * 50_000
        + b"1"
        + b"}" * 50_000
        + b"}",
        b'{"type":"ping","eventId":"e","botId":"b","n":' + b"9" * 200_000 + b"}",
        b'{"type":"ping","eventId":"e","botId":"b","n":1e999999}',
        b'{"type":"ping","eventId":"e","botId":"b",'
        + b",".join(b'"k%d":1' % i for i in range(20_000))
        + b"}",
    ],
    ids=["deep-array", "deep-object", "huge-int", "huge-exponent", "many-keys"],
)
async def test_authentic_json_bombs_are_contained_quickly(
    receiver: WebhookReceiver, storage: MemoryStorage, bomb: bytes
) -> None:
    delivery = build_delivery(body=bomb, event_id="e")
    started = time.perf_counter()
    result = await receiver.handle(delivery.body, delivery.headers)
    assert time.perf_counter() - started < 2.0
    assert result.status in {400, 401, 413}  # rejected (or too large); never a 500/exception
    assert result.action == "rejected"
    assert await storage.queue.size(SAMPLE_BOT_ID) == 0


@pytest.mark.parametrize(
    "body", [b"[]", b"1", b'"x"', b"null", b"true", b'{"type":null}', b"\xff\xfe\xfd"]
)
async def test_wrong_top_level_json_types_are_400_when_authentic(
    receiver: WebhookReceiver, body: bytes
) -> None:
    delivery = build_delivery(body=body, event_id="e")
    assert (await receiver.handle(delivery.body, delivery.headers)).status == 400


async def test_duplicate_json_keys_cannot_split_signed_and_processed_views(
    receiver: WebhookReceiver, storage: MemoryStorage
) -> None:
    """The bytes that were signed are the bytes that were verified AND queued - one view only."""
    body = (
        b'{"type":"ping","eventId":"first","eventId":"second","botId":"'
        + SAMPLE_BOT_ID.encode()
        + b'"}'
    )
    delivery = build_delivery(body=body, event_id="x")
    result = await receiver.handle(delivery.body, delivery.headers)
    assert result.ok
    (item,) = await storage.queue.get(SAMPLE_BOT_ID, limit=5)
    assert bytes(item.payload) == body
    assert result.event_id == json.loads(body)["eventId"]  # the same winner Python's parser picks


# --------------------------------------------------------------------------- header attacks
@pytest.mark.parametrize(
    "value",
    [
        "1796040000\r\nX-Evil: 1",
        "1796040000\n",
        "17960400\x0000",
        "1796040000 ",
        "\t1796040000",
        "0x6AD0F8C0",
    ],
)
async def test_crlf_and_whitespace_in_the_timestamp_are_rejected(
    receiver: WebhookReceiver, value: str
) -> None:
    delivery = build_delivery()
    delivery.headers["X-Anarchy-Bot-Timestamp"] = value
    result = await receiver.handle(delivery.body, delivery.headers)
    assert (result.status, result.reason) == (401, "bad_timestamp")


@pytest.mark.parametrize(
    "suffix", [",v1=" + "0" * 64, " v1=" + "0" * 64, "\r\nv1=" + "0" * 64, ";v1=x"]
)
async def test_multiple_signature_values_in_one_header_are_rejected(
    receiver: WebhookReceiver, suffix: str
) -> None:
    delivery = build_delivery()
    delivery.headers["X-Anarchy-Bot-Signature"] += suffix  # genuine signature + extras
    result = await receiver.handle(delivery.body, delivery.headers)
    assert (result.status, result.reason) == (401, "bad_signature_format")


async def test_a_second_signature_header_cannot_override_the_first(
    receiver: WebhookReceiver,
) -> None:
    genuine = build_delivery()
    for pairs in (
        [*genuine.headers.items(), ("X-Anarchy-Bot-Signature", "v1=" + "0" * 64)],
        [("X-Anarchy-Bot-Signature", "v1=" + "0" * 64), *genuine.headers.items()],
    ):
        result = await receiver.handle(genuine.body, pairs)
        assert (result.status, result.reason) == (401, "duplicate_header")


# --------------------------------------------------------------------------- information leakage
async def test_nothing_secret_is_logged_or_raised_for_any_failure_mode(
    receiver: WebhookReceiver, caplog: pytest.LogCaptureFixture
) -> None:
    good = build_delivery()
    signature = good.headers["X-Anarchy-Bot-Signature"][3:]
    attempts = [
        (good.body, {**good.headers, "X-Anarchy-Bot-Signature": "v1=" + "0" * 64}),
        (good.body, {**good.headers, "X-Anarchy-Bot-Timestamp": "nope"}),
        (b"x" * 400_000, good.headers),
        (build_delivery(body=b"not json").body, build_delivery(body=b"not json").headers),
        (build_delivery(bot_id=OTHER_BOT_ID).body, build_delivery(bot_id=OTHER_BOT_ID).headers),
        (good.body, {}),
    ]
    with caplog.at_level(logging.DEBUG):
        for body, headers in attempts:
            await receiver.handle(body, headers)
        await receiver.handle(good.body, good.headers)
    everything = caplog.text + repr(receiver) + repr(receiver.verifier)
    for needle in (SECRET, signature, "!play lofi", "anb_test"):
        assert needle not in everything


async def test_rejection_responses_carry_no_diagnostic_detail(receiver: WebhookReceiver) -> None:
    bodies = set()
    for mutate in (
        lambda h: h.pop("X-Anarchy-Bot-Signature"),
        lambda h: h.__setitem__("X-Anarchy-Bot-Signature", "v1=zz"),
        lambda h: h.__setitem__("X-Anarchy-Bot-Timestamp", "1"),
        lambda h: h.__setitem__("X-Anarchy-Bot-Signature", "v1=" + "0" * 64),
    ):
        delivery = build_delivery()
        mutate(delivery.headers)
        result = await receiver.handle(delivery.body, delivery.headers)
        assert result.status == 401
        bodies.add((result.status, result.body, tuple(sorted(result.headers.items()))))
    assert len(bodies) == 1


# --------------------------------------------------------------------------- resource exhaustion
async def test_negative_route_cache_is_bounded(storage: MemoryStorage, clock: FakeClock) -> None:
    async def resolver(route: str):  # type: ignore[no-untyped-def]
        return None

    router = WebhookRouter(dedup=storage.dedup, queue=storage.queue, clock=clock, resolver=resolver)
    for index in range(3000):
        await router.handle(f"probe-route-{index:06d}", b"{}", {})
    assert len(router._negative) <= 1024


async def test_unknown_route_floods_never_touch_the_stores(
    storage: MemoryStorage, clock: FakeClock
) -> None:
    router = WebhookRouter(dedup=storage.dedup, queue=storage.queue, clock=clock)
    delivery = build_delivery()
    for index in range(200):
        assert (
            await router.handle(f"guess-{index:08d}", delivery.body, delivery.headers)
        ).status == 404
    assert await storage.queue.size(SAMPLE_BOT_ID) == 0


async def test_oversized_declared_bodies_are_refused_before_reading(
    receiver: WebhookReceiver,
) -> None:
    result = await receiver.handle(b"", {}, content_length=2**40)
    assert result.status == 413


# --------------------------------------------------------------------------- chaos: nothing acknowledged is lost
async def test_chaos_no_acknowledged_event_is_ever_lost_or_duplicated(
    storage: MemoryStorage, clock: FakeClock
) -> None:
    """A flaky queue + duplicate/concurrent deliveries + client retries: every event ends up in the
    queue exactly once, and a 2xx is only ever returned for an event that is stored."""
    rng = random.Random(1234)

    class ChaosQueue:
        def __init__(self) -> None:
            self.puts = 0

        async def put(self, bot_id: str, payload: bytes | str) -> str:
            self.puts += 1
            await asyncio.sleep(rng.random() * 0.002)
            if rng.random() < 0.35:
                raise RuntimeError("transient queue failure")
            return await storage.queue.put(bot_id, payload)

    chaos = ChaosQueue()
    receiver = WebhookReceiver(
        WebhookVerifier([SECRET], clock=clock),
        bot_id=SAMPLE_BOT_ID,
        dedup=storage.dedup,
        queue=chaos,  # type: ignore[arg-type]
        clock=clock,
    )
    deliveries = [build_delivery(event_id=f"chaos-{i:04d}") for i in range(120)]
    acknowledged: set[str] = set()

    async def upstream(delivery) -> None:  # type: ignore[no-untyped-def]
        # Anarchy: up to 3 tries on 5xx; we model a generous client that retries until success,
        # sometimes sending the same delivery twice at once.
        for _ in range(40):
            copies = 2 if rng.random() < 0.3 else 1
            results = await asyncio.gather(
                *(receiver.handle(delivery.body, delivery.headers) for _ in range(copies))
            )
            if any(r.ok for r in results):
                acknowledged.add(delivery.event_id)
                return

    await asyncio.gather(*(upstream(d) for d in deliveries))
    stored = [
        json.loads(bytes(item.payload))["eventId"]
        for item in await storage.queue.get(SAMPLE_BOT_ID, limit=1000, visibility_timeout=60)
    ]
    assert len(stored) == len(set(stored)) == 120  # exactly once each
    assert acknowledged == {d.event_id for d in deliveries}
    assert receiver._inflight == {}
    assert receiver.pending_commits == 0
    assert chaos.puts > 120  # the chaos really happened


def test_unknown_signature_scheme_versions_are_not_accepted(verifier: WebhookVerifier) -> None:
    """Only ``v1``; a downgrade/upgrade attempt to another scheme tag fails closed."""
    delivery = build_delivery()
    signature = compute_signature(SECRET, NOW, delivery.body)
    for scheme in ("v0", "v2", "V1", "sha256", ""):
        delivery.headers["X-Anarchy-Bot-Signature"] = f"{scheme}={signature}"
        with pytest.raises(WebhookVerificationError) as info:
            verifier.verify(delivery.body, delivery.headers)
        assert info.value.reason == "bad_signature_format"
