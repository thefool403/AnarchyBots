"""Cross-bot isolation: nothing written for one bot id is visible to, or alterable by, another."""

from __future__ import annotations

import json
import uuid

import pytest
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

from AnarchyBots.storage import MemoryStorage, SqliteStorage, new_owner_token

N_BOTS = 100


def bot_ids(n: int = N_BOTS) -> list[str]:
    return [str(uuid.UUID(int=i + 1)) for i in range(n)]


async def test_100_bots_never_cross_over_cursor_dedup_state_lease_queue(env) -> None:
    ids = bot_ids()
    s = env.storage
    owners = {b: new_owner_token() for b in ids}

    for i, b in enumerate(ids):
        await s.cursors.set(b, str(i))
        assert await s.dedup.seen(b, "shared-event-id") is False  # same event id, every bot
        await s.state.set(b, "name", f"bot-{i}")
        assert await s.state.acquire_lease(b, "poller", owner=owners[b], ttl=60)
        await s.queue.put(b, json.dumps({"bot": i, "eventId": "shared-event-id"}))

    for i, b in enumerate(ids):
        assert await s.cursors.get(b) == str(i)
        assert await s.dedup.seen(b, "shared-event-id") is True  # only *its own* mark
        assert await s.state.get(b, "name") == f"bot-{i}"
        assert await s.state.lease_owner(b, "poller") == owners[b]
        assert await s.queue.size(b) == 1
        (item,) = await s.queue.get(b)
        assert json.loads(item.payload)["bot"] == i
        assert item.bot_id == b
        assert await s.queue.ack(b, [item.receipt]) == 1

    # deleting one bot's data leaves every other bot untouched
    victim, survivor = ids[0], ids[1]
    await s.cursors.delete(victim)
    await s.dedup.clear(victim)
    await s.state.delete(victim, "name")
    assert await s.cursors.get(survivor) == "1"
    assert await s.dedup.seen(survivor, "shared-event-id") is True
    assert await s.state.get(survivor, "name") == "bot-1"


async def test_other_bot_cannot_renew_or_release_a_lease(env, bot_a, bot_b) -> None:
    owner = new_owner_token()
    assert await env.storage.state.acquire_lease(bot_a, "poller", owner=owner, ttl=60)
    # same lease name + same owner token under a *different* bot id is a different lease
    assert await env.storage.state.renew_lease(bot_b, "poller", owner=owner, ttl=60) is False
    assert await env.storage.state.release_lease(bot_b, "poller", owner=owner) is False
    assert await env.storage.state.lease_owner(bot_a, "poller") == owner


async def test_other_bot_cannot_ack_receipts(env, bot_a, bot_b) -> None:
    receipt = await env.storage.queue.put(bot_a, b"{}")
    assert await env.storage.queue.ack(bot_b, [receipt]) == 0
    assert await env.storage.queue.size(bot_a) == 1


async def test_namespaces_isolate_applications_sharing_a_backend(tmp_path, bot_a) -> None:
    path = tmp_path / "shared.sqlite"
    with (
        SqliteStorage(path, namespace="app-one") as one,
        SqliteStorage(path, namespace="app-two") as two,
    ):
        await one.cursors.set(bot_a, "1")
        await one.dedup.seen(bot_a, "e")
        await one.state.set(bot_a, "k", "v")
        await one.queue.put(bot_a, b"{}")
        assert await two.cursors.get(bot_a) is None
        assert await two.dedup.seen(bot_a, "e") is False
        assert await two.state.get(bot_a, "k") is None
        assert await two.queue.size(bot_a) == 0


async def test_two_memory_storages_never_share_state(bot_a) -> None:
    one, two = MemoryStorage(), MemoryStorage()
    await one.cursors.set(bot_a, "9")
    assert await two.cursors.get(bot_a) is None
    one.close()
    assert await two.cursors.get(bot_a) is None  # closing one does not affect the other
    two.close()


# ids that stay valid bot ids but are *similar*: prefixes, separators next to each other
_ids = st.text(alphabet="abc012.-_", min_size=1, max_size=6).filter(lambda s: s[0].isalnum())


@settings(
    max_examples=60, deadline=None, suppress_health_check=[HealthCheck.function_scoped_fixture]
)
@given(a=_ids, b=_ids, cursor=st.text(alphabet="0123456789", min_size=1, max_size=6))
def test_property_distinct_bot_ids_have_distinct_keyspaces(a: str, b: str, cursor: str) -> None:
    storage = MemoryStorage()
    try:
        storage.cursors.set_sync(a, cursor)
        storage.dedup.seen_sync(a, "evt")
        storage.state.set_sync(a, "k", "v")
        if a != b:
            assert storage.cursors.get_sync(b) is None
            assert storage.dedup.seen_sync(b, "evt") is False
            assert storage.state.get_sync(b, "k") is None
        else:
            assert storage.cursors.get_sync(b) == cursor
    finally:
        storage.close()


@pytest.mark.parametrize("trick", ["a:b", "a{b}", "a*", "a?", "a[1]", "a b", "a\nb", "../a", "a/b"])
async def test_key_injection_in_bot_id_is_rejected(env, trick) -> None:
    from AnarchyBots.exceptions import ValidationError

    with pytest.raises(ValidationError):
        await env.storage.cursors.set(trick, "1")
