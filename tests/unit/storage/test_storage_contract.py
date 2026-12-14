"""Behavioural contract every backend (memory, SQLite, Redis/fakeredis) must satisfy.

Each test runs once per backend through the parametrised ``env`` fixture, in both the async and
the blocking flavour where it matters.
"""

from __future__ import annotations

import asyncio
import json

import pytest

from AnarchyBots.exceptions import ValidationError
from AnarchyBots.storage import (
    CursorStore,
    DedupStore,
    EventQueue,
    QueueFullError,
    RuntimeStateStore,
    StorageClosedError,
    new_owner_token,
)


# --------------------------------------------------------------------------- protocols
def test_stores_satisfy_runtime_protocols(env) -> None:
    st = env.storage
    assert isinstance(st.cursors, CursorStore)
    assert isinstance(st.dedup, DedupStore)
    assert isinstance(st.state, RuntimeStateStore)
    assert isinstance(st.queue, EventQueue)


# --------------------------------------------------------------------------- cursors
async def test_cursor_roundtrip_async(env, bot_a) -> None:
    cur = env.storage.cursors
    assert await cur.get(bot_a) is None
    await cur.set(bot_a, "17")
    assert await cur.get(bot_a) == "17"
    await cur.set(bot_a, "18")
    assert await cur.get(bot_a) == "18"
    await cur.delete(bot_a)
    assert await cur.get(bot_a) is None
    await cur.delete(bot_a)  # deleting twice is a no-op


def test_cursor_roundtrip_sync(env, bot_a) -> None:
    cur = env.storage.cursors
    assert cur.get_sync(bot_a) is None
    cur.set_sync(bot_a, "0")
    assert cur.get_sync(bot_a) == "0"
    cur.delete_sync(bot_a)
    assert cur.get_sync(bot_a) is None


async def test_cursor_sync_and_async_see_same_state(env, bot_a) -> None:
    env.storage.cursors.set_sync(bot_a, "5")
    assert await env.storage.cursors.get(bot_a) == "5"
    await env.storage.cursors.set(bot_a, "6")
    assert env.storage.cursors.get_sync(bot_a) == "6"


async def test_cursor_survives_a_new_instance_when_backend_is_durable(env, bot_a) -> None:
    await env.storage.cursors.set(bot_a, "42")
    other = env.reopen()
    expected = None if env.kind == "memory" else "42"
    assert await other.cursors.get(bot_a) == expected


@pytest.mark.parametrize("bad", ["", " ", "a b", "x" * 129, "tab\t", "unié"])
async def test_cursor_rejects_invalid_values(env, bot_a, bad) -> None:
    with pytest.raises(ValidationError):
        await env.storage.cursors.set(bot_a, bad)


@pytest.mark.parametrize("bad", ["", "a:b", "a/b", "a b", "../x", "x" * 129, "{x}", "a*"])
async def test_invalid_bot_id_is_rejected_everywhere(env, bad) -> None:
    st = env.storage
    with pytest.raises(ValidationError):
        await st.cursors.get(bad)
    with pytest.raises(ValidationError):
        await st.dedup.seen(bad, "evt")
    with pytest.raises(ValidationError):
        await st.state.get(bad, "k")
    with pytest.raises(ValidationError):
        await st.queue.put(bad, b"x")


# --------------------------------------------------------------------------- dedup
async def test_dedup_first_false_then_true(env, bot_a) -> None:
    dd = env.storage.dedup
    assert await dd.seen(bot_a, "evt-1") is False
    assert await dd.seen(bot_a, "evt-1") is True
    assert await dd.seen(bot_a, "evt-2") is False


def test_dedup_sync(env, bot_a) -> None:
    dd = env.storage.dedup
    assert dd.seen_sync(bot_a, "evt-1") is False
    assert dd.seen_sync(bot_a, "evt-1") is True


async def test_dedup_forget_allows_redelivery(env, bot_a) -> None:
    dd = env.storage.dedup
    await dd.seen(bot_a, "evt-1")
    await dd.forget(bot_a, "evt-1")
    assert await dd.seen(bot_a, "evt-1") is False
    await dd.forget(bot_a, "never-seen")  # no error


async def test_dedup_clear_drops_only_that_bot(env, bot_a, bot_b) -> None:
    dd = env.storage.dedup
    for i in range(5):
        await dd.seen(bot_a, f"e{i}")
        await dd.seen(bot_b, f"e{i}")
    await dd.clear(bot_a)
    assert await dd.seen(bot_a, "e0") is False
    assert await dd.seen(bot_b, "e0") is True


async def test_dedup_expires_after_ttl(env, bot_a) -> None:
    dd = env.storage.dedup
    assert await dd.seen(bot_a, "evt", ttl=0.03) is False
    assert await dd.seen(bot_a, "evt", ttl=0.03) is True
    env.advance(0.04)
    assert await dd.seen(bot_a, "evt", ttl=0.03) is False


async def test_dedup_concurrent_same_id_exactly_one_winner(env, bot_a) -> None:
    results = await asyncio.gather(*(env.storage.dedup.seen(bot_a, "race") for _ in range(25)))
    assert results.count(False) == 1
    assert results.count(True) == 24


@pytest.mark.parametrize("bad_ttl", [0, -1, float("nan"), float("inf"), True, "5"])
async def test_dedup_rejects_bad_ttl(env, bot_a, bad_ttl) -> None:
    with pytest.raises(ValidationError):
        await env.storage.dedup.seen(bot_a, "e", ttl=bad_ttl)


# --------------------------------------------------------------------------- state
async def test_state_kv(env, bot_a) -> None:
    st = env.storage.state
    assert await st.get(bot_a, "mode") is None
    await st.set(bot_a, "mode", "polling")
    assert await st.get(bot_a, "mode") == "polling"
    await st.set(bot_a, "mode", "webhook")
    assert await st.get(bot_a, "mode") == "webhook"
    await st.delete(bot_a, "mode")
    assert await st.get(bot_a, "mode") is None
    await st.delete(bot_a, "mode")


def test_state_kv_sync(env, bot_a) -> None:
    st = env.storage.state
    st.set_sync(bot_a, "k", "v")
    assert st.get_sync(bot_a, "k") == "v"
    st.delete_sync(bot_a, "k")
    assert st.get_sync(bot_a, "k") is None


async def test_state_ttl(env, bot_a) -> None:
    st = env.storage.state
    await st.set(bot_a, "flag", "1", ttl=0.03)
    assert await st.get(bot_a, "flag") == "1"
    env.advance(0.04)
    assert await st.get(bot_a, "flag") is None


@pytest.mark.parametrize("key", ["", "a b", "a/b", "x" * 129, "_lead"])
async def test_state_rejects_bad_keys(env, bot_a, key) -> None:
    with pytest.raises(ValidationError):
        await env.storage.state.set(bot_a, key, "v")


async def test_state_rejects_oversized_or_nul_values(env, bot_a) -> None:
    with pytest.raises(ValidationError):
        await env.storage.state.set(bot_a, "k", "x" * 5000)
    with pytest.raises(ValidationError):
        await env.storage.state.set(bot_a, "k", "a\x00b")


# --------------------------------------------------------------------------- leases
async def test_lease_exclusive_between_owners(env, bot_a) -> None:
    st = env.storage.state
    one, two = new_owner_token(), new_owner_token()
    assert await st.acquire_lease(bot_a, "poller", owner=one, ttl=30) is True
    assert await st.acquire_lease(bot_a, "poller", owner=two, ttl=30) is False
    assert await st.lease_owner(bot_a, "poller") == one
    # the holder may re-acquire (refresh)
    assert await st.acquire_lease(bot_a, "poller", owner=one, ttl=30) is True


async def test_lease_renew_and_release_only_by_owner(env, bot_a) -> None:
    st = env.storage.state
    one, two = new_owner_token(), new_owner_token()
    await st.acquire_lease(bot_a, "poller", owner=one, ttl=30)
    assert await st.renew_lease(bot_a, "poller", owner=two, ttl=30) is False
    assert await st.release_lease(bot_a, "poller", owner=two) is False
    assert await st.renew_lease(bot_a, "poller", owner=one, ttl=30) is True
    assert await st.release_lease(bot_a, "poller", owner=one) is True
    assert await st.lease_owner(bot_a, "poller") is None
    assert await st.release_lease(bot_a, "poller", owner=one) is False
    assert await st.acquire_lease(bot_a, "poller", owner=two, ttl=30) is True


async def test_lease_expires_and_can_be_taken_over(env, bot_a) -> None:
    st = env.storage.state
    one, two = new_owner_token(), new_owner_token()
    assert await st.acquire_lease(bot_a, "poller", owner=one, ttl=0.03) is True
    env.advance(0.04)
    assert await st.lease_owner(bot_a, "poller") is None
    assert await st.renew_lease(bot_a, "poller", owner=one, ttl=0.03) is False  # lost
    assert await st.acquire_lease(bot_a, "poller", owner=two, ttl=30) is True


def test_lease_sync_twins(env, bot_a) -> None:
    st = env.storage.state
    one, two = new_owner_token(), new_owner_token()
    assert st.acquire_lease_sync(bot_a, "l", owner=one, ttl=30) is True
    assert st.acquire_lease_sync(bot_a, "l", owner=two, ttl=30) is False
    assert st.lease_owner_sync(bot_a, "l") == one
    assert st.renew_lease_sync(bot_a, "l", owner=one, ttl=30) is True
    assert st.release_lease_sync(bot_a, "l", owner=one) is True


async def test_lease_race_exactly_one_winner(env, bot_a) -> None:
    owners = [new_owner_token() for _ in range(20)]
    wins = await asyncio.gather(
        *(env.storage.state.acquire_lease(bot_a, "poller", owner=o, ttl=30) for o in owners)
    )
    assert wins.count(True) == 1


async def test_lease_names_are_independent(env, bot_a) -> None:
    st = env.storage.state
    one, two = new_owner_token(), new_owner_token()
    assert await st.acquire_lease(bot_a, "poller", owner=one, ttl=30)
    assert await st.acquire_lease(bot_a, "worker", owner=two, ttl=30)


# --------------------------------------------------------------------------- queue
def event_json(n: int) -> bytes:
    return json.dumps({"type": "message", "eventId": f"evt-{n}"}).encode()


async def test_queue_fifo_ack(env, bot_a) -> None:
    q = env.storage.queue
    receipts = [await q.put(bot_a, event_json(i)) for i in range(5)]
    assert len(set(receipts)) == 5
    assert await q.size(bot_a) == 5
    batch = await q.get(bot_a, limit=3)
    assert [json.loads(i.payload)["eventId"] for i in batch] == ["evt-0", "evt-1", "evt-2"]
    assert all(i.attempts == 1 and i.bot_id == bot_a for i in batch)
    assert await q.ack(bot_a, [i.receipt for i in batch]) == 3
    assert await q.size(bot_a) == 2
    rest = await q.get(bot_a, limit=10)
    assert [json.loads(i.payload)["eventId"] for i in rest] == ["evt-3", "evt-4"]
    assert await q.ack(bot_a, [i.receipt for i in rest]) == 2
    assert await q.size(bot_a) == 0
    assert await q.get(bot_a) == []


async def test_queue_accepts_str_payload(env, bot_a) -> None:
    q = env.storage.queue
    await q.put(bot_a, '{"k": "é"}')
    (item,) = await q.get(bot_a)
    assert item.payload.decode() == '{"k": "é"}'


async def test_queue_hides_leased_items_until_visibility_timeout(env, bot_a) -> None:
    q = env.storage.queue
    await q.put(bot_a, event_json(1))
    (first,) = await q.get(bot_a, visibility_timeout=10)
    assert await q.get(bot_a) == []  # in flight
    assert await q.size(bot_a) == 1  # still stored
    env.clock.advance(11)
    (again,) = await q.get(bot_a, visibility_timeout=10)
    assert again.receipt == first.receipt
    assert again.attempts == 2  # at-least-once: handed out twice


async def test_queue_nack_releases_immediately(env, bot_a) -> None:
    q = env.storage.queue
    await q.put(bot_a, event_json(1))
    (item,) = await q.get(bot_a, visibility_timeout=300)
    assert await q.nack(bot_a, [item.receipt]) == 1
    (again,) = await q.get(bot_a)
    assert again.receipt == item.receipt
    assert again.attempts == 2


async def test_queue_ack_of_unknown_or_foreign_receipt_is_ignored(env, bot_a, bot_b) -> None:
    q = env.storage.queue
    receipt = await q.put(bot_a, event_json(1))
    assert await q.ack(bot_b, [receipt]) == 0  # another bot cannot ack it
    assert await q.nack(bot_b, [receipt]) == 0
    assert await q.ack(bot_a, ["99999999"]) == 0
    assert await q.size(bot_a) == 1
    assert await q.ack(bot_a, []) == 0


async def test_queue_full_raises_and_drops_nothing(env, bot_a) -> None:
    small = env.reopen(queue_max_items=3)
    for i in range(3):
        await small.queue.put(bot_a, event_json(i))
    with pytest.raises(QueueFullError):
        await small.queue.put(bot_a, event_json(99))
    items = await small.queue.get(bot_a, limit=10)
    assert [json.loads(i.payload)["eventId"] for i in items] == ["evt-0", "evt-1", "evt-2"]
    # freeing a slot makes room again
    await small.queue.ack(bot_a, [items[0].receipt])
    await small.queue.put(bot_a, event_json(100))


async def test_queue_bound_is_per_bot(env, bot_a, bot_b) -> None:
    small = env.reopen(queue_max_items=1)
    await small.queue.put(bot_a, event_json(1))
    await small.queue.put(bot_b, event_json(2))
    with pytest.raises(QueueFullError):
        await small.queue.put(bot_a, event_json(3))


async def test_queue_retention_expires_old_items(env, bot_a) -> None:
    q = env.reopen(queue_retention=100).queue
    await q.put(bot_a, event_json(1))
    env.clock.advance(60)
    await q.put(bot_a, event_json(2))
    env.clock.advance(60)  # first is now 120 s old, second 60 s
    assert await q.size(bot_a) == 1
    (item,) = await q.get(bot_a)
    assert json.loads(item.payload)["eventId"] == "evt-2"


@pytest.mark.parametrize("payload", [b"", "", 123, None, b"x" * 300_000])
async def test_queue_rejects_bad_payloads(env, bot_a, payload) -> None:
    with pytest.raises(ValidationError):
        await env.storage.queue.put(bot_a, payload)  # type: ignore[arg-type]


@pytest.mark.parametrize("limit", [0, -1, 1001, True, "3"])
async def test_queue_rejects_bad_limits(env, bot_a, limit) -> None:
    with pytest.raises(ValidationError):
        await env.storage.queue.get(bot_a, limit=limit)  # type: ignore[arg-type]


async def test_queue_rejects_malformed_receipts(env, bot_a) -> None:
    with pytest.raises(ValidationError):
        await env.storage.queue.ack(bot_a, ["../x"])
    with pytest.raises(ValidationError):
        await env.storage.queue.ack(bot_a, "123")  # type: ignore[arg-type]


def test_queue_sync_twins(env, bot_a) -> None:
    q = env.storage.queue
    receipt = q.put_sync(bot_a, event_json(1))
    assert q.size_sync(bot_a) == 1
    (item,) = q.get_sync(bot_a)
    assert item.receipt == receipt
    assert q.nack_sync(bot_a, [receipt]) == 1
    (item,) = q.get_sync(bot_a)
    assert q.ack_sync(bot_a, [item.receipt]) == 1
    assert q.size_sync(bot_a) == 0


async def test_queue_concurrent_producers_lose_nothing(env, bot_a) -> None:
    q = env.storage.queue
    receipts = await asyncio.gather(*(q.put(bot_a, event_json(i)) for i in range(40)))
    assert len(set(receipts)) == 40
    seen: set[str] = set()
    while batch := await q.get(bot_a, limit=15):
        seen.update(json.loads(i.payload)["eventId"] for i in batch)
        await q.ack(bot_a, [i.receipt for i in batch])
    assert seen == {f"evt-{i}" for i in range(40)}


async def test_queue_concurrent_consumers_never_share_an_item(env, bot_a) -> None:
    q = env.storage.queue
    for i in range(30):
        await q.put(bot_a, event_json(i))
    batches = await asyncio.gather(*(q.get(bot_a, limit=5) for _ in range(6)))
    receipts = [item.receipt for batch in batches for item in batch]
    assert len(receipts) == 30
    assert len(set(receipts)) == 30


async def test_queue_survives_new_instance_when_durable(env, bot_a) -> None:
    await env.storage.queue.put(bot_a, event_json(1))
    other = env.reopen()
    expected = 0 if env.kind == "memory" else 1
    assert await other.queue.size(bot_a) == expected


# --------------------------------------------------------------------------- lifecycle
async def test_closed_storage_rejects_use(env, bot_a) -> None:
    st = env.reopen()
    await st.aclose()
    await st.aclose()  # idempotent
    st.close()
    with pytest.raises(StorageClosedError):
        await st.cursors.get(bot_a)
    with pytest.raises(StorageClosedError):
        st.dedup.seen_sync(bot_a, "e")
    with pytest.raises(StorageClosedError):
        await st.queue.put(bot_a, b"x")


async def test_context_managers(env, bot_a) -> None:
    async with env.reopen() as st:
        await st.cursors.set(bot_a, "1")
    with pytest.raises(StorageClosedError):
        st.cursors.get_sync(bot_a)
    with env.reopen() as st2:
        st2.cursors.set_sync(bot_a, "2")
    with pytest.raises(StorageClosedError):
        st2.cursors.get_sync(bot_a)
    assert "backend=" in repr(st)
