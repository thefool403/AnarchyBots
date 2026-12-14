"""Fixtures for the model tests (fixture loading + doc samples)."""

from __future__ import annotations

import json
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pytest

if TYPE_CHECKING:
    from collections.abc import Callable

FIXTURES = Path(__file__).resolve().parents[2] / "fixtures"


@pytest.fixture(scope="session")
def fx() -> Callable[[str], Any]:
    """``fx("responses/getMe.json")`` -> parsed fixture file."""

    def load(relative: str) -> Any:
        return json.loads((FIXTURES / relative).read_text(encoding="utf-8"))

    return load


@pytest.fixture(scope="session")
def body_of(fx: Callable[[str], Any]) -> Callable[[str], dict[str, Any]]:
    """``body_of("getMe")`` -> the ``response.body`` of ``responses/getMe.json``."""

    def get(name: str) -> dict[str, Any]:
        body = fx(f"responses/{name}.json")["response"]["body"]
        assert isinstance(body, dict)
        return body

    return get
