"""Fixtures for the media unit tests (builders are loaded by file path)."""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path
from typing import TYPE_CHECKING

import pytest

if TYPE_CHECKING:
    from types import ModuleType

_NAME = "anarchy_media_test_builders"


def load_builders() -> ModuleType:
    if _NAME in sys.modules:
        return sys.modules[_NAME]
    path = Path(__file__).with_name("_builders.py")
    spec = importlib.util.spec_from_file_location(_NAME, path)
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[_NAME] = module
    spec.loader.exec_module(module)
    return module


@pytest.fixture(scope="session")
def imgs() -> ModuleType:
    """Stateless image-byte builders (``imgs.png(...)``, ``imgs.jpeg(...)``, ...)."""
    return load_builders()
