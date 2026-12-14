"""Fixtures for the webhook unit tests (synthetic ids and secrets only)."""

from __future__ import annotations

import sys
from pathlib import Path
from typing import TYPE_CHECKING

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))

from wh_support import NOW, SAMPLE_BOT_ID, SECRET, build_delivery

from AnarchyBots.storage import MemoryStorage
from AnarchyBots.testing import FakeClock
from AnarchyBots.webhook import WebhookReceiver, WebhookVerifier

if TYPE_CHECKING:
    from collections.abc import Callable

    from wh_support import Delivery


@pytest.fixture
def clock() -> FakeClock:
    """A fake clock whose wall time starts at the vectors' reference time."""
    return FakeClock(wall_start=float(NOW))


@pytest.fixture
def verifier(clock: FakeClock) -> WebhookVerifier:
    return WebhookVerifier([SECRET], clock=clock)


@pytest.fixture
def storage(clock: FakeClock) -> MemoryStorage:
    return MemoryStorage(clock=clock)


@pytest.fixture
def receiver(
    verifier: WebhookVerifier, storage: MemoryStorage, clock: FakeClock
) -> WebhookReceiver:
    return WebhookReceiver(
        verifier, bot_id=SAMPLE_BOT_ID, dedup=storage.dedup, queue=storage.queue, clock=clock
    )


@pytest.fixture
def make_delivery() -> Callable[..., Delivery]:
    return build_delivery
