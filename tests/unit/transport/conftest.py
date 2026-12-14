"""Fixtures for the transport tests: a sync/async parametrised harness over a scripted httpx handler."""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pytest

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Callable
    from types import ModuleType


def load_kit() -> ModuleType:
    """Load ``_kit.py`` by path (tests have no packages; ``--import-mode=importlib``)."""
    name = "anarchy_transport_test_kit"
    if name in sys.modules:
        return sys.modules[name]
    path = Path(__file__).resolve().parent / "_kit.py"
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


kit = load_kit()


@pytest.fixture(params=["async", "sync"])
def flavor(request: pytest.FixtureRequest) -> str:
    return str(request.param)


@pytest.fixture
def transport_kit() -> ModuleType:
    return kit


@pytest.fixture
async def make(flavor: str) -> AsyncIterator[Callable[..., Any]]:
    """Factory ``make(script, **kwargs) -> Harness`` for the current flavour; closes everything afterwards."""
    created: list[Any] = []

    def factory(*steps: Any, repeat: bool = False, **kwargs: Any) -> Any:
        script = (
            steps[0]
            if len(steps) == 1 and isinstance(steps[0], kit.Script)
            else kit.Script(*steps, repeat=repeat)
        )
        harness = kit.Harness(flavor, script, **kwargs)
        created.append(harness)
        return harness

    yield factory
    for harness in created:
        await harness.close()
