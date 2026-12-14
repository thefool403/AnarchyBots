"""``feed_event(..., ack=EventCompletion())``: acknowledge a message of your own durable source only after the event
was *handled* (the pattern for an engine that consumes a Redis stream / outbox instead of polling or a webhook)."""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING, Any

import pytest

from AnarchyBots.events import AckHandle, Acknowledgement, AckTracker, EventCompletion

if TYPE_CHECKING:
    from collections.abc import Awaitable


def _wire(harness: Any, content: str = "hi", **overrides: Any) -> dict[str, Any]:
    return harness.server.build_event(
        harness.bot,
        "message",
        harness.thread,
        message={
            "messageId": "1",
            "content": content,
            "createdTime": "2026-12-01T00:00:00.000Z",
            "mentions": [],
            "author": {"uid": harness.ana.uid, "nickname": "Ana", "role": 101, "level": 1},
        },
        **overrides,
    )


async def _settled(completion: EventCompletion, timeout: float = 5.0) -> str:  # noqa: ASYNC109
    return await asyncio.wait_for(completion.wait(), timeout)


def test_both_acknowledgement_kinds_satisfy_the_protocol() -> None:
    handle = AckTracker().open("1", 1)[0]
    assert isinstance(handle, AckHandle)
    for ack in (handle, EventCompletion()):
        runtime_ack: Acknowledgement = ack  # structural typing: this must type-check and run
        runtime_ack.done()


async def test_completion_settles_only_after_the_handler_finished(harness: Any) -> None:
    client = harness.client()
    gate = asyncio.Event()
    seen: list[str] = []

    async def slow(event: Any) -> None:
        await gate.wait()
        seen.append(event.message.content)

    client.add_handler(slow, "message")
    completion = EventCompletion()
    assert await client.feed_event(_wire(harness), ack=completion) == "accepted"
    await asyncio.sleep(0.05)
    assert completion.state == "pending"  # queued and running, but not handled yet
    assert seen == []
    gate.set()
    assert await _settled(completion) == "done"
    assert seen == ["hi"]
    assert completion.state == "done"


async def test_default_policy_reports_the_failure_and_settles_done(harness: Any) -> None:
    client = harness.client()
    errors: list[Any] = []
    client.on_error(errors.append)

    def boom(event: Any) -> None:
        raise RuntimeError("handler bug")

    client.add_handler(boom, "message")
    completion = EventCompletion()
    await client.feed_event(_wire(harness), ack=completion)
    assert (
        await _settled(completion) == "done"
    )  # ack_and_report: a poison event cannot stall the source
    await harness.until(lambda: errors)


async def test_hold_policy_settles_held_and_the_same_event_can_be_fed_again(harness: Any) -> None:
    client = harness.client()
    client.configure_runtime(failure_policy="hold")
    calls: list[int] = []

    def flaky(event: Any) -> None:
        calls.append(1)
        if len(calls) == 1:
            raise RuntimeError("transient")

    client.add_handler(flaky, "message")
    wire = _wire(harness)
    first = EventCompletion()
    assert await client.feed_event(wire, ack=first) == "accepted"
    assert await _settled(first) == "held"  # do NOT acknowledge the source message
    retry = EventCompletion()
    assert (
        await client.feed_event(wire, ack=retry) == "accepted"
    )  # not a duplicate: the mark was forgotten
    assert await _settled(retry) == "done"
    assert len(calls) == 2


async def test_duplicates_and_foreign_events_settle_immediately(harness: Any) -> None:
    client = harness.client()
    client.add_handler(lambda e: None, "message")
    wire = _wire(harness)
    first = EventCompletion()
    await client.feed_event(wire, ack=first)
    assert await _settled(first) == "done"

    duplicate = EventCompletion()
    assert await client.feed_event(wire, ack=duplicate) == "duplicate"
    assert duplicate.state == "done"  # nothing left to wait for

    foreign = EventCompletion()
    other = {**wire, "eventId": "00000000-0000-4000-8000-000000000002", "botId": "someone-else"}
    assert await client.feed_event(other, ack=foreign) == "foreign"
    assert foreign.state == "done"


async def test_a_cancelled_handler_never_acknowledges_the_source(harness: Any) -> None:
    client = harness.client()
    started = asyncio.Event()

    async def hang(event: Any) -> None:
        started.set()
        await asyncio.sleep(3600)

    client.add_handler(hang, "message")
    completion = EventCompletion()
    await client.feed_event(_wire(harness), ack=completion)
    await asyncio.wait_for(started.wait(), 5)
    await client.runtime.aclose(timeout=0.05)  # shutdown cancels the running handler
    assert (
        completion.state == "pending"
    )  # the source message stays unacknowledged: re-delivered later


async def test_per_chat_order_is_kept_and_completions_settle_independently(harness: Any) -> None:
    client = harness.client()
    order: list[str] = []

    async def record(event: Any) -> None:
        await asyncio.sleep(0)
        order.append(event.message.content)

    client.add_handler(record, "message")
    completions: list[EventCompletion] = []
    for n in range(5):
        completion = EventCompletion()
        completions.append(completion)
        await client.feed_event(_wire(harness, f"m{n}"), ack=completion)
    results = await asyncio.gather(*[_settled(c) for c in completions])
    assert results == ["done"] * 5
    assert order == [f"m{n}" for n in range(5)]


async def test_first_settlement_wins_and_wait_is_repeatable() -> None:
    completion = EventCompletion()
    completion.hold()
    completion.done()  # ignored: already settled
    assert completion.state == "held"
    waited: Awaitable[str] = completion.wait()
    assert await waited == "held"
    assert await completion.wait() == "held"


async def test_sync_style_event_object_without_ack_is_unchanged(harness: Any) -> None:
    client = harness.client()
    got: list[str] = []
    client.add_handler(lambda e: got.append(e.event_id), "message")
    wire = _wire(harness)
    assert await client.feed_event(wire) == "accepted"  # the old call shape keeps working
    await client.runtime.dispatcher.wait_idle(2)
    assert got == [wire["eventId"]]


async def test_any_object_with_done_and_hold_is_a_valid_acknowledgement(harness: Any) -> None:
    client = harness.client()
    client.add_handler(lambda e: None, "message")

    class Custom:
        def __init__(self) -> None:
            self.calls: list[str] = []

        def done(self) -> None:
            self.calls.append("done")

        def hold(self) -> None:
            self.calls.append("hold")

    custom = Custom()
    await client.feed_event(_wire(harness), ack=custom)
    await client.runtime.dispatcher.wait_idle(2)
    assert custom.calls == ["done"]


@pytest.mark.parametrize("flavor", ["runtime", "client"])
async def test_runtime_and_client_entry_points_accept_ack(harness: Any, flavor: str) -> None:
    client = harness.client()
    client.add_handler(lambda e: None, "message")
    completion = EventCompletion()
    target = client.runtime if flavor == "runtime" else client
    await target.feed_event(_wire(harness), ack=completion)
    assert await _settled(completion) == "done"
