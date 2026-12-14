"""Fixtures for the REST contract tests: both real clients over a scripted MockTransport."""

from __future__ import annotations

import sys
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pytest

sys.path.insert(0, str(Path(__file__).parents[1] / "unit" / "resources"))

from rest_harness import Api, Script, build_client

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Callable


@pytest.fixture(params=["async", "sync"])
def flavor(request: pytest.FixtureRequest) -> str:
    return str(request.param)


@pytest.fixture
def script() -> Script:
    return Script()


@pytest.fixture
async def api(flavor: str, script: Script) -> AsyncIterator[Api]:
    instance = build_client(flavor, script)
    try:
        yield instance
    finally:
        await instance.aclose()


@pytest.fixture
def make_api(flavor: str, script: Script) -> Callable[..., Api]:
    def factory(**kwargs: Any) -> Api:
        return build_client(flavor, script, **kwargs)

    return factory
