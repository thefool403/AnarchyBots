"""Fixtures for the webhook framework-integration tests."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "unit" / "webhook"))

from wh_support import NOW, OTHER_BOT_ID, OTHER_SECRET, SAMPLE_BOT_ID, SECRET

from AnarchyBots.storage import MemoryStorage
from AnarchyBots.testing import FakeClock
from AnarchyBots.webhook import WebhookRouter

ROUTE_A = "route-for-bot-a-0001"
ROUTE_B = "route-for-bot-b-0002"


@pytest.fixture
def clock() -> FakeClock:
    return FakeClock(wall_start=float(NOW))


@pytest.fixture
def storage(clock: FakeClock) -> MemoryStorage:
    return MemoryStorage(clock=clock)


@pytest.fixture
def router(storage: MemoryStorage, clock: FakeClock) -> WebhookRouter:
    router = WebhookRouter(dedup=storage.dedup, queue=storage.queue, clock=clock)
    router.register(ROUTE_A, bot_id=SAMPLE_BOT_ID, secrets=[SECRET])
    router.register(ROUTE_B, bot_id=OTHER_BOT_ID, secrets=[OTHER_SECRET])
    return router
