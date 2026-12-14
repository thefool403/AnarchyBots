"""The API coverage matrix is real: every documented endpoint, event, error cause and rate rule is implemented.

This is deliberately a *second, independent* check of what ``scripts/gen_api_coverage.py`` reports (the script
introspects the code; this file asserts the facts directly against the machine-readable contract manifests), plus
a drift check that ``docs/api-coverage.md`` is exactly what the script generates today.
"""

from __future__ import annotations

import asyncio
import importlib.util
import inspect
import json
import sys
from pathlib import Path
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parents[2]
CONTRACTS = ROOT / "contracts"
FIXTURES = ROOT / "tests" / "fixtures"

pytestmark = pytest.mark.contract


def _manifest(name: str) -> Any:
    return json.loads((CONTRACTS / f"{name}.json").read_text(encoding="utf-8"))


def _load_generator() -> Any:
    path = ROOT / "scripts" / "gen_api_coverage.py"
    spec = importlib.util.spec_from_file_location("gen_api_coverage", path)
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules["gen_api_coverage"] = module  # dataclasses resolve their module through sys.modules
    spec.loader.exec_module(module)
    return module


@pytest.fixture(scope="module")
def gen() -> Any:
    return _load_generator()


@pytest.fixture(scope="module")
def clients() -> Any:
    from AnarchyBots import AnarchyClient, AsyncAnarchyClient
    from AnarchyBots.testing import FakeAnarchyServer

    server = FakeAnarchyServer()
    bot = server.create_bot(kind="community", name="coverage")
    aclient = AsyncAnarchyClient(bot.token, httpx_transport=server.async_transport())
    sclient = AnarchyClient(bot.token, httpx_transport=server.sync_transport())
    yield aclient, sclient
    sclient.close()
    asyncio.run(aclient.aclose())


def _resolve(obj: Any, dotted: str) -> Any:
    for part in dotted.split("."):
        obj = getattr(obj, part)
    return obj


def _names(fn: Any) -> list[str]:
    return list(inspect.signature(fn).parameters)


# --------------------------------------------------------------------------------------------- REST
def test_every_documented_endpoint_is_mapped_to_sdk_methods_and_nothing_else(gen: Any) -> None:
    documented = {e["id"] for e in _manifest("api-v1")["endpoints"]}
    assert len(documented) == 17
    assert set(gen.SDK_MAP) == documented


def _method_cases() -> list[tuple[str, str]]:
    gen = _load_generator()
    return [(op, m) for op, sdk in gen.SDK_MAP.items() for m in (*sdk.methods, *sdk.also)]


@pytest.mark.parametrize(("op_id", "dotted"), _method_cases())
def test_each_mapped_method_exists_on_both_clients_with_the_same_parameters(
    clients: Any, gen: Any, op_id: str, dotted: str
) -> None:
    aclient, sclient = clients
    a_fn, s_fn = _resolve(aclient, dotted), _resolve(sclient, dotted)
    assert callable(a_fn), f"{op_id}: {dotted} missing on AsyncAnarchyClient"
    assert callable(s_fn), f"{op_id}: {dotted} missing on AnarchyClient"
    if dotted in gen.PARITY_SUBSET:
        assert set(_names(a_fn)) <= set(_names(s_fn))
    else:
        assert _names(a_fn) == _names(s_fn)
        assert [str(p.default) for p in inspect.signature(a_fn).parameters.values()] == [
            str(p.default) for p in inspect.signature(s_fn).parameters.values()
        ]
    # the async client awaits (or async-iterates), the sync client blocks
    assert inspect.iscoroutinefunction(a_fn) or inspect.isasyncgenfunction(a_fn), dotted
    assert not inspect.iscoroutinefunction(s_fn), dotted


@pytest.mark.parametrize(
    "namespace", ["profile", "messages", "threads", "media", "events", "webhooks", "live"]
)
def test_resource_namespaces_expose_identical_public_methods(clients: Any, namespace: str) -> None:
    aclient, sclient = clients

    def public(obj: Any) -> set[str]:
        return {n for n in dir(obj) if not n.startswith("_") and callable(getattr(obj, n))}

    assert public(getattr(aclient, namespace)) == public(getattr(sclient, namespace))


def test_every_documented_endpoint_has_fixtures_and_a_contract_case(gen: Any) -> None:
    index = json.loads((FIXTURES / "index.json").read_text(encoding="utf-8"))["operations"]
    text = (ROOT / "tests" / "contract" / "test_rest_endpoints.py").read_text(encoding="utf-8")
    for endpoint in _manifest("api-v1")["endpoints"]:
        stems = [Path(p).stem for p in index[endpoint["id"]]["responses"]]
        assert stems, endpoint["id"]
        for stem in stems:
            assert f'"{stem}":' in text, f"{stem} has no contract case"


# --------------------------------------------------------------------------------------------- events
def test_every_documented_event_type_has_its_own_typed_class_that_the_fixture_parses_into() -> None:
    from AnarchyBots.constants import EVENT_TYPES
    from AnarchyBots.events.types import EVENT_CLASSES, UnknownEvent, parse_event

    spec = _manifest("events-v1")
    types = [t["type"] for t in spec["types"]]
    assert len(types) == 13
    assert set(types) == set(EVENT_TYPES) == set(EVENT_CLASSES)
    assert len({EVENT_CLASSES[t] for t in types}) == 13  # one class per type
    for t in spec["types"]:
        event = parse_event(json.loads((FIXTURES / t["fixture"]).read_text(encoding="utf-8")))
        assert type(event) is EVENT_CLASSES[t["type"]]
        assert not isinstance(event, UnknownEvent)


# --------------------------------------------------------------------------------------------- errors
def test_every_documented_error_cause_maps_to_a_dedicated_exception_class() -> None:
    from AnarchyBots.exceptions import ERROR_CLASSES, KNOWN_ERROR_CAUSES, UnknownAPIError

    causes = [e["cause"] for e in _manifest("errors-v1")["errors"]]
    assert len(causes) == 33
    assert set(causes) == set(KNOWN_ERROR_CAUSES)
    classes = [ERROR_CLASSES[c] for c in causes]
    assert not any(issubclass(c, UnknownAPIError) for c in classes)
    assert len(set(classes)) == 33, "two causes share an exception class"


# --------------------------------------------------------------------------------------------- rate rules
def test_every_documented_rate_rule_and_route_is_in_the_registry() -> None:
    from AnarchyBots.rate_limits.rules import DEFAULT_RULES, RuleRegistry

    spec = _manifest("rate-limits-v1")
    assert {r["name"] for r in spec["rules"]} == set(DEFAULT_RULES)
    assert len(DEFAULT_RULES) == 11
    registry = RuleRegistry()
    for endpoint, names in spec["endpoint_rules"].items():
        # the rules of one request are charged atomically together: their order carries no meaning
        assert sorted(registry.rules_for(endpoint)) == sorted(names), endpoint


# --------------------------------------------------------------------------------------------- the document
def test_the_coverage_document_is_current_and_every_row_is_verified(gen: Any) -> None:
    report = gen.build_report()
    assert report.problems == []
    assert report.counts["REST operations"] == (17, 17)
    assert report.counts["Event types"] == (14, 14)  # 13 documented + the unknown-type fallback
    assert report.counts["Error causes"] == (34, 34)  # 33 documented + the unknown-cause fallback
    assert report.counts["Rate rules"] == (11, 11)
    current = (ROOT / "docs" / "api-coverage.md").read_text(encoding="utf-8")
    assert current == gen.render(report), (
        "docs/api-coverage.md is stale: run `python scripts/gen_api_coverage.py` and commit the result"
    )
