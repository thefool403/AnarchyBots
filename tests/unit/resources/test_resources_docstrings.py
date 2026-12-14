"""Guard against copy-paste slips between the sync and async twins (a sync class describing itself as async)."""

from __future__ import annotations

import inspect
import re

import pytest

from AnarchyBots import AnarchyClient, AsyncAnarchyClient
from AnarchyBots.resources import (
    AsyncEventsResource,
    AsyncLiveResource,
    AsyncMediaResource,
    AsyncMessagesResource,
    AsyncProfileResource,
    AsyncThreadsResource,
    AsyncWebhooksResource,
    EventsResource,
    LiveResource,
    MediaResource,
    MessagesResource,
    ProfileResource,
    ThreadsResource,
    WebhooksResource,
)

TWINS = [
    (ProfileResource, AsyncProfileResource),
    (MessagesResource, AsyncMessagesResource),
    (ThreadsResource, AsyncThreadsResource),
    (MediaResource, AsyncMediaResource),
    (EventsResource, AsyncEventsResource),
    (WebhooksResource, AsyncWebhooksResource),
    (LiveResource, AsyncLiveResource),
    (AnarchyClient, AsyncAnarchyClient),
]
ASYNC_WORDS = re.compile(r"\b(awaitable|coroutine|await(s|ed|ing)?)\b", re.IGNORECASE)
BLOCKING_WORDS = re.compile(r"\b(blocking|blocks the thread)\b", re.IGNORECASE)


def _docs(cls: type) -> list[tuple[str, str]]:
    out = [(cls.__name__, inspect.getdoc(cls) or "")]
    for name, member in inspect.getmembers(cls):
        if name.startswith("_") or not callable(member):
            continue
        out.append((f"{cls.__name__}.{name}", inspect.getdoc(member) or ""))
    return out


def test_the_client_classes_describe_themselves_correctly() -> None:
    assert (AnarchyClient.__doc__ or "").lstrip().startswith("Synchronous client")
    assert (AsyncAnarchyClient.__doc__ or "").lstrip().startswith("Asynchronous client")


@pytest.mark.parametrize(("sync_cls", "async_cls"), TWINS, ids=lambda c: c.__name__)
def test_sync_twins_do_not_talk_about_awaiting(sync_cls: type, async_cls: type) -> None:
    for owner, doc in _docs(sync_cls):
        assert not ASYNC_WORDS.search(doc), f"{owner} (sync) mentions awaiting: {doc[:120]!r}"


@pytest.mark.parametrize(("sync_cls", "async_cls"), TWINS, ids=lambda c: c.__name__)
def test_async_twins_do_not_describe_themselves_as_blocking(
    sync_cls: type, async_cls: type
) -> None:
    for owner, doc in _docs(async_cls):
        assert not BLOCKING_WORDS.search(doc), f"{owner} (async) says blocking: {doc[:120]!r}"
