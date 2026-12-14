"""Shared pytest helpers.

Per-area fixtures live in ``tests/<kind>/<area>/conftest.py`` (no ``__init__.py`` files anywhere under
``tests/``; ``--import-mode=importlib`` is used, so give test modules unique basenames).
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

FIXTURES_DIR = Path(__file__).parent / "fixtures"


def load_fixture(relative: str) -> Any:
    """Load a JSON fixture, e.g. ``load_fixture("responses/me.json")``."""
    return json.loads((FIXTURES_DIR / relative).read_text(encoding="utf-8"))


def fixture_bytes(relative: str) -> bytes:
    """Return a fixture file as raw bytes (exact wire bytes, important for signatures)."""
    return (FIXTURES_DIR / relative).read_bytes()


@pytest.fixture(autouse=True)
def _no_update_lookups(monkeypatch: pytest.MonkeyPatch) -> None:
    """The update check talks to PyPI; no test may do that by accident."""
    monkeypatch.setenv("ANARCHYBOTS_NO_UPDATE_CHECK", "1")


@pytest.fixture(scope="session")
def fixtures_dir() -> Path:
    return FIXTURES_DIR


@pytest.fixture
def synthetic_token() -> str:
    """A syntactically plausible but fake bot token. Never use real credentials in tests."""
    return "anb_test_0123456789abcdef0123456789abcdef"
