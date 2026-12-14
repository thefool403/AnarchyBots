"""Fixtures for the webhook security tests (reuses the helpers of tests/unit/webhook)."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "unit" / "webhook"))

from wh_support import NOW, SAMPLE_BOT_ID, SECRET

from AnarchyBots.storage import MemoryStorage
from AnarchyBots.testing import FakeClock
from AnarchyBots.webhook import WebhookReceiver, WebhookVerifier


@pytest.fixture
def clock() -> FakeClock:
    return FakeClock(wall_start=float(NOW))


@pytest.fixture
def storage(clock: FakeClock) -> MemoryStorage:
    return MemoryStorage(clock=clock)


@pytest.fixture
def verifier(clock: FakeClock) -> WebhookVerifier:
    return WebhookVerifier([SECRET], clock=clock)


@pytest.fixture
def receiver(
    verifier: WebhookVerifier, storage: MemoryStorage, clock: FakeClock
) -> WebhookReceiver:
    return WebhookReceiver(
        verifier, bot_id=SAMPLE_BOT_ID, dedup=storage.dedup, queue=storage.queue, clock=clock
    )
