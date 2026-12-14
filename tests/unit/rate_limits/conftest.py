"""Shared fixtures for the rate-limit tests (no __init__.py: pytest runs in importlib mode)."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

from AnarchyBots.config import RateLimitConfig
from AnarchyBots.testing.clock import FakeClock

# importlib mode does not put the test directory on sys.path; helpers live next to the tests
_HERE = str(Path(__file__).parent)
if _HERE not in sys.path:
    sys.path.insert(0, _HERE)


@pytest.fixture
def clock() -> FakeClock:
    """Auto-advancing virtual clock starting at t=1000 (so ``now`` is never 0)."""
    return FakeClock(start=1000.0)


@pytest.fixture
def manual_clock() -> FakeClock:
    """Virtual clock whose sleepers really wait until ``advance()`` is called."""
    return FakeClock(start=1000.0, auto_advance=False)


@pytest.fixture
def config() -> RateLimitConfig:
    return RateLimitConfig()
