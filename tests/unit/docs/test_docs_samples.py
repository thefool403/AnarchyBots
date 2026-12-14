"""Every Python sample in README.md and docs/**/*.md is checked; marked ones are executed.

See ``scripts/check_doc_samples.py`` for the convention (``# doctest: run`` / ``run-async`` / ``skip``).
Executed samples run against ``FakeAnarchyServer`` - no network, no real credentials.
"""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

import pytest

_SCRIPT = Path(__file__).resolve().parents[3] / "scripts" / "check_doc_samples.py"
_spec = importlib.util.spec_from_file_location("check_doc_samples", _SCRIPT)
assert _spec is not None
assert _spec.loader is not None
checker = importlib.util.module_from_spec(_spec)
sys.modules["check_doc_samples"] = checker
_spec.loader.exec_module(checker)

EXEMPT_SYNTAX_PAGES = checker.EXEMPT_SYNTAX_PAGES

BLOCKS = checker.collect()
RUNNABLE = [b for b in BLOCKS if b.mode in {checker.RUN, checker.RUN_ASYNC}]
CHECKED = [
    b
    for b in BLOCKS
    if b.path.resolve().relative_to(checker.ROOT).as_posix() not in EXEMPT_SYNTAX_PAGES
]


def test_the_docs_contain_runnable_samples() -> None:
    # Guards against the convention silently breaking (e.g. a renamed marker) and nothing being executed.
    assert len(RUNNABLE) >= 20, f"only {len(RUNNABLE)} runnable doc samples found"


@pytest.mark.parametrize("block", CHECKED, ids=lambda b: b.id)
def test_python_block_is_valid_syntax(block: object) -> None:
    checker.check_syntax(block)


@pytest.mark.parametrize("block", RUNNABLE, ids=lambda b: b.id)
def test_marked_sample_runs_against_the_fake_server(block: object) -> None:
    checker.run_block(block)
