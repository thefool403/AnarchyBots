"""Fixtures for the fake-server tests.

The fake is exercised with *raw* ``httpx`` only (never through the SDK's own client), so these tests
prove the fake behaves like the documented API independently of the code it is meant to validate.
"""

from __future__ import annotations

import sys
from pathlib import Path
from typing import TYPE_CHECKING

import pytest

sys.path.insert(0, str(Path(__file__).parent))

from fakeserver_helpers import Api

from AnarchyBots.testing import FakeAnarchyServer, FakeBot, FakeClock, FakeThread

if TYPE_CHECKING:
    from collections.abc import Iterator


@pytest.fixture
def clock() -> FakeClock:
    return FakeClock()


@pytest.fixture
def server(clock: FakeClock) -> FakeAnarchyServer:
    return FakeAnarchyServer(clock=clock, seed=7)


@pytest.fixture
def chat(server: FakeAnarchyServer) -> FakeThread:
    return server.add_thread(title="General", ndc_id=12)


@pytest.fixture
def bot(server: FakeAnarchyServer, chat: FakeThread) -> FakeBot:
    """A developer bot already added to ``chat`` (polling queue awake, so events are kept)."""
    b = server.create_bot(name="DJ")
    server.add_bot_to_thread(b, chat)
    b.wake_queue()
    return b


@pytest.fixture
def api(server: FakeAnarchyServer, bot: FakeBot) -> Iterator[Api]:
    client = Api(server, bot)
    yield client
    client.close()


@pytest.fixture
def community_bot(server: FakeAnarchyServer, chat: FakeThread) -> FakeBot:
    b = server.create_bot(kind="community", name="Radio", ndc_id=12)
    server.add_bot_to_thread(b, chat)
    b.wake_queue()
    return b


@pytest.fixture
def community_api(server: FakeAnarchyServer, community_bot: FakeBot) -> Iterator[Api]:
    client = Api(server, community_bot)
    yield client
    client.close()
