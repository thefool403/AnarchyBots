"""SA-02: validators must reject a trailing newline.

Python's ``$`` matches *before* a trailing ``\\n``, so ``re.match(r"^x$", "x\\n")`` succeeds. Several
validators used that form for header names, endpoint templates, namespaces, logger names, event types and
rule names. Real HTTP stacks reject such header names late, but local validation must not rely on that
(response splitting / log injection / key confusion with custom transports)."""

from __future__ import annotations

import pytest

from AnarchyBots.config import (
    EventConfig,
    HTTPConfig,
    LoggingConfig,
    RateLimitConfig,
    RuleOverride,
    StorageConfig,
)
from AnarchyBots.exceptions import AnarchyError
from AnarchyBots.transport.spec import RequestSpec

BAD_SUFFIXES = ["\n", "\r\n", "\r", "\x00", " "]


@pytest.mark.security
@pytest.mark.parametrize("suffix", BAD_SUFFIXES)
def test_config_extra_header_name_rejects_control_suffix(suffix: str) -> None:
    with pytest.raises(AnarchyError):
        HTTPConfig(extra_headers={f"X-Trace{suffix}": "v"})


@pytest.mark.security
@pytest.mark.parametrize("suffix", BAD_SUFFIXES)
def test_request_spec_header_name_rejects_control_suffix(suffix: str) -> None:
    with pytest.raises(AnarchyError):
        RequestSpec(method="GET", endpoint="GET /me", path="/me", headers={f"X-A{suffix}": "v"})


@pytest.mark.security
@pytest.mark.parametrize("suffix", ["\n", "\r\n", "\x00"])
def test_request_spec_endpoint_rejects_control_suffix(suffix: str) -> None:
    with pytest.raises(AnarchyError):
        RequestSpec(method="GET", endpoint=f"GET /me{suffix}", path="/me")


@pytest.mark.security
@pytest.mark.parametrize("suffix", ["\n", "\r\n"])
def test_config_names_reject_trailing_newline(suffix: str) -> None:
    with pytest.raises(AnarchyError):
        LoggingConfig(logger_name=f"AnarchyBots.app{suffix}")
    with pytest.raises(AnarchyError):
        StorageConfig(namespace_prefix=f"tenant{suffix}")
    with pytest.raises(AnarchyError):
        EventConfig(types=(f"message{suffix}",))
    with pytest.raises(AnarchyError):
        RateLimitConfig(rule_overrides={f"bot-read{suffix}": RuleOverride(burst=1)})


@pytest.mark.security
def test_valid_values_are_still_accepted() -> None:
    assert HTTPConfig(extra_headers={"X-Trace": "v"}).extra_headers == {"X-Trace": "v"}
    assert LoggingConfig(logger_name="AnarchyBots.app").logger_name == "AnarchyBots.app"
    assert StorageConfig(namespace_prefix="tenant-1").namespace_prefix == "tenant-1"
    assert EventConfig(types=("message", "room.join")).types == ("message", "room.join")
    RequestSpec(method="GET", endpoint="GET /me", path="/me", headers={"X-A": "v"})
