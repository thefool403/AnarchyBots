"""Guard: docs/configuration.md documents every field, default and preset of the code."""

from __future__ import annotations

import re
from pathlib import Path

import pytest

from AnarchyBots import config as cfg_mod

DOC = (Path(__file__).parents[3] / "docs" / "configuration.md").read_text(encoding="utf-8")

SECTIONS: dict[str, type[cfg_mod._ConfigModel]] = {
    "http": cfg_mod.HTTPConfig,
    "network": cfg_mod.NetworkConfig,
    "retry": cfg_mod.RetryConfig,
    "rate_limit": cfg_mod.RateLimitConfig,
    "events": cfg_mod.EventConfig,
    "webhook": cfg_mod.WebhookConfig,
    "logging": cfg_mod.LoggingConfig,
    "live": cfg_mod.LiveConfig,
    "storage": cfg_mod.StorageConfig,
}


def _section_rows(key: str) -> dict[str, str]:
    start = DOC.index(f"## `{key}` — `{SECTIONS[key].__name__}`")
    end = DOC.find("\n## ", start + 1)
    block = DOC[start : end if end != -1 else len(DOC)]
    rows: dict[str, str] = {}
    for line in block.splitlines():
        if line.startswith("| `") and line.count("|") >= 6:
            rows[line.split("`")[1]] = line
    return rows


@pytest.mark.parametrize("key", list(SECTIONS))
def test_every_field_is_documented_with_its_real_default(key: str) -> None:
    model = SECTIONS[key]
    rows = _section_rows(key)
    assert set(rows) == set(model.model_fields), f"{key}: documented fields differ from the model"
    instance = model()
    for name in model.model_fields:
        default = getattr(instance, name)
        row = rows[name]
        if isinstance(default, (bool, int, float, str)) or default is None:
            assert f"| `{default!r}` |" in row, f"{key}.{name}: default {default!r} not in docs"


@pytest.mark.parametrize("key", [k for k in SECTIONS if k != "network"])
def test_environment_variable_names_are_documented(key: str) -> None:
    section_env = {"rate_limit": "RATE_LIMIT"}.get(key, key.upper())
    excluded = cfg_mod._ENV_SECTIONS[section_env][2]
    rows = _section_rows(key)
    for name, row in rows.items():
        expected = "—" if name in excluded else f"`ANARCHY_{section_env}_{name.upper()}`"
        assert expected in row, f"{key}.{name}: env column should be {expected}"


@pytest.mark.parametrize(
    "preset", ["development", "production_webhook", "docker_worker", "multi_bot", "distributed"]
)
def test_every_preset_is_documented(preset: str) -> None:
    assert f"ClientConfig.{preset}(" in DOC


def test_circuit_breaker_and_rule_override_defaults_are_documented() -> None:
    cb = cfg_mod.CircuitBreakerConfig()
    for name in ("failure_threshold", "recovery_timeout", "half_open_max_calls"):
        assert f"| `{name}` | `{getattr(cb, name)}` |" in DOC
    assert "RuleOverride" in DOC


def test_docs_never_contain_a_token_shaped_string() -> None:
    assert re.search(r"anb_[A-Za-z0-9_\-]{8,}", DOC) is None
