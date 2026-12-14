"""Documentation tables that mirror the code must not drift from it.

* ``docs/errors.md``: the generated cause table (``scripts/gen_error_docs.py``) is up to date;
* ``docs/reference/resources.md``: every documented endpoint is mapped to an SDK method and its upstream anchor;
* ``docs/rate-limiting.md``: the rule table equals ``rate_limits.DEFAULT_RULES``.
"""

from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path

import pytest

from AnarchyBots.exceptions import ERROR_CLASSES
from AnarchyBots.rate_limits import DEFAULT_RULES

ROOT = Path(__file__).resolve().parents[3]
DOCS = ROOT / "docs"


def _load_script(name: str):  # type: ignore[no-untyped-def]
    path = ROOT / "scripts" / f"{name}.py"
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


def test_error_table_in_docs_is_up_to_date() -> None:
    gen = _load_script("gen_error_docs")
    current = (DOCS / "errors.md").read_text(encoding="utf-8")
    assert gen.render_document(current) == current, (
        "docs/errors.md is stale: run `python scripts/gen_error_docs.py --write`"
    )


def test_every_error_cause_class_is_in_the_error_page() -> None:
    page = (DOCS / "errors.md").read_text(encoding="utf-8")
    for cause, cls in ERROR_CLASSES.items():
        assert f"`{cause}`" in page, cause
        assert f"`{cls.__name__}`" in page, cls.__name__


def _endpoints() -> list[dict[str, str]]:
    manifest = json.loads((ROOT / "contracts" / "api-v1.json").read_text(encoding="utf-8"))
    return manifest["endpoints"]


@pytest.mark.parametrize("endpoint", _endpoints(), ids=lambda e: e["id"])
def test_every_endpoint_is_mapped_in_the_reference(endpoint: dict[str, str]) -> None:
    page = (DOCS / "reference" / "resources.md").read_text(encoding="utf-8")
    row = f"`{endpoint['method']} {endpoint['path']}`"
    assert row in page, f"{row} is missing from docs/reference/resources.md"
    assert endpoint["source"] in page, f"upstream link {endpoint['source']} is missing"


def _refill(interval: float) -> str:
    if interval < 1:
        return f"{round(1 / interval):g} / s"
    if interval == 1:
        return "1 / s"
    return f"1 / {interval:g} s"


def _cap(cap: int, window: float) -> str:
    return f"{cap} / h" if window == 3600 else f"{cap} / {round(window / 60):g} min"


@pytest.mark.parametrize("name", sorted(DEFAULT_RULES))
def test_rate_rule_table_matches_the_code(name: str) -> None:
    rule = DEFAULT_RULES[name]
    page = (DOCS / "rate-limiting.md").read_text(encoding="utf-8")
    rows = [line for line in page.splitlines() if line.startswith(f"| `{name}` |")]
    assert len(rows) == 1, f"no (or several) rows for {name}"
    cells = [c.strip() for c in rows[0].strip("|").split("|")]
    assert cells[1] == str(rule.burst)
    assert cells[2] == _refill(rule.refill_interval)
    assert cells[3] == _cap(rule.window_cap, rule.window_seconds)
