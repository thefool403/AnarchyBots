"""The upstream rule table, route mapping and registry (numbers copied from the official docs)."""

from __future__ import annotations

import dataclasses

import pytest

from AnarchyBots.config import RuleOverride
from AnarchyBots.exceptions import ConfigurationError
from AnarchyBots.rate_limits import (
    ALL_ROUTES,
    DEFAULT_RULES,
    IP_RULE_NAME,
    RateLimitRule,
    RuleRegistry,
    normalize_endpoint,
)

H = 3600.0

# name: (burst, seconds per token, cap per window, window seconds, scope) -- upstream table
UPSTREAM = {
    "bot-api-ip": (60, 0.1, 20_000, H, "ip"),  # 10 / s
    "bot-read": (10, 1.0, 1200, H, "bot"),  # 1 / s
    "bot-events": (10, 0.5, 7200, H, "bot"),  # 2 / s
    "bot-send": (5, 1.0, 300, H, "bot"),  # 1 / s
    "bot-thread": (3, 2.0, 60, 600.0, "bot_thread"),  # 1 / 2 s, 60 / 10 min
    "bot-edit": (5, 2.0, 300, H, "bot"),  # 1 / 2 s
    "bot-test": (2, 30.0, 20, H, "bot"),  # 1 / 30 s
    "bot-profile": (5, 6.0, 300, H, "bot"),  # 1 / 6 s
    "bot-icon": (3, 60.0, 10, H, "bot"),  # 1 / 60 s
    "bot-media": (5, 6.0, 100, H, "bot"),  # 1 / 6 s
    "bot-live": (10, 3.0, 300, H, "bot"),  # 1 / 3 s
}

# upstream route -> rule names that are charged (besides bot-api-ip)
UPSTREAM_ROUTES = {
    "GET /me": {"bot-read"},
    "GET /threads/:threadId": {"bot-read"},
    "GET /threads/:threadId/messages/:messageId": {"bot-read"},
    "GET /events": {"bot-events"},
    "GET /webhook/failures": {"bot-events"},
    "POST /threads/:threadId/messages": {"bot-send", "bot-thread"},
    "PATCH /threads/:threadId/messages/:messageId": {"bot-thread", "bot-edit"},
    "DELETE /threads/:threadId/messages/:messageId": {"bot-thread", "bot-edit"},
    "POST /events/test": {"bot-test"},
    "PATCH /me": {"bot-profile"},
    "PUT /me/icon": {"bot-icon"},
    "PUT /me/cover": {"bot-icon"},
    "POST /me/gallery": {"bot-icon"},
    "POST /media": {"bot-media"},
    "GET /live-rooms": {"bot-live"},
    "POST /live-rooms/:threadId/join": {"bot-live"},
    "POST /live-rooms/:threadId/leave": {"bot-live"},
}


def test_eleven_upstream_rules() -> None:
    assert set(DEFAULT_RULES) == set(UPSTREAM)
    assert len(DEFAULT_RULES) == 11


@pytest.mark.parametrize("name", sorted(UPSTREAM))
def test_rule_numbers_match_upstream_table(name: str) -> None:
    burst, interval, cap, window, scope = UPSTREAM[name]
    rule = DEFAULT_RULES[name]
    assert (rule.burst, rule.refill_interval, rule.window_cap, rule.window_seconds) == (
        burst,
        interval,
        cap,
        window,
    )
    assert rule.scope == scope
    assert rule.name == name
    assert rule.refill_rate == pytest.approx(1.0 / interval)


def test_ip_rule_applies_to_all_routes() -> None:
    assert DEFAULT_RULES[IP_RULE_NAME].routes == (ALL_ROUTES,)
    assert IP_RULE_NAME == "bot-api-ip"


def test_route_lists_in_rules_match_upstream_table() -> None:
    routes_by_rule = {
        name: set(rule.routes) for name, rule in DEFAULT_RULES.items() if rule.scope != "ip"
    }
    expected: dict[str, set[str]] = {}
    for route, names in UPSTREAM_ROUTES.items():
        for n in names:
            expected.setdefault(n, set()).add(route)
    assert routes_by_rule == expected


@pytest.mark.parametrize(("endpoint", "names"), sorted(UPSTREAM_ROUTES.items()))
def test_registry_maps_every_documented_route(endpoint: str, names: set[str]) -> None:
    reg = RuleRegistry()
    assert set(reg.rules_for(endpoint)) == names
    assert set(reg.rules_for(endpoint, include_ip=True)) == names | {IP_RULE_NAME}
    assert reg.rules_for(endpoint, include_ip=True)[0] == IP_RULE_NAME


def test_message_send_charges_send_then_thread() -> None:
    assert RuleRegistry().rules_for("POST /threads/:threadId/messages") == (
        "bot-send",
        "bot-thread",
    )


def test_unknown_endpoint_has_no_specific_rule() -> None:
    reg = RuleRegistry()
    assert reg.rules_for("POST /something/new") == ()
    assert reg.rules_for("POST /something/new", include_ip=True) == (IP_RULE_NAME,)


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("post /threads/:threadId/messages", "POST /threads/:threadId/messages"),
        ("  GET    /me  ", "GET /me"),
        ("GET /bot-api/v1/me", "GET /me"),
        ("GET /me/", "GET /me"),
        (
            "PATCH /bot-api/v1/threads/:threadId/messages/:messageId/",
            "PATCH /threads/:threadId/messages/:messageId",
        ),
        ("weird", "weird"),
    ],
)
def test_normalize_endpoint(raw: str, expected: str) -> None:
    assert normalize_endpoint(raw) == expected


def test_registry_accepts_normalisable_endpoints() -> None:
    assert RuleRegistry().rules_for("post /bot-api/v1/media/") == ("bot-media",)


def test_scope_of_and_lookup() -> None:
    reg = RuleRegistry()
    assert reg.scope_of("bot-thread") == "bot_thread"
    assert reg.scope_of("bot-send") == "bot"
    assert reg.scope_of("bot-api-ip") == "ip"
    assert reg.get("bot-send") is DEFAULT_RULES["bot-send"]
    assert reg.find("bot-send") is DEFAULT_RULES["bot-send"]
    assert reg.find("nope") is None
    assert reg.find(None) is None
    assert "bot-send" in reg
    assert "nope" not in reg
    assert len(reg) == 11
    assert set(reg) == set(UPSTREAM)
    assert reg.names()[0] == IP_RULE_NAME
    assert reg.ip_rule is DEFAULT_RULES[IP_RULE_NAME]
    assert set(reg.known_endpoints()) == set(UPSTREAM_ROUTES)
    with pytest.raises(KeyError):
        reg.get("nope")


def test_default_rules_are_read_only() -> None:
    with pytest.raises(TypeError):
        DEFAULT_RULES["x"] = DEFAULT_RULES["bot-send"]  # type: ignore[index]


def test_rules_are_frozen() -> None:
    with pytest.raises(dataclasses.FrozenInstanceError):
        DEFAULT_RULES["bot-send"].burst = 99  # type: ignore[misc]


def test_overrides_replace_only_given_fields() -> None:
    reg = RuleRegistry({"bot-send": RuleOverride(burst=2, window_cap=10)})
    rule = reg.get("bot-send")
    assert (rule.burst, rule.window_cap) == (2, 10)
    assert rule.refill_interval == DEFAULT_RULES["bot-send"].refill_interval
    assert rule.routes == DEFAULT_RULES["bot-send"].routes
    # untouched rules and the module-level defaults stay as upstream
    assert reg.get("bot-read") == DEFAULT_RULES["bot-read"]
    assert DEFAULT_RULES["bot-send"].burst == 5


def test_override_refill_interval_and_empty_override() -> None:
    reg = RuleRegistry(
        {"bot-media": RuleOverride(refill_interval=12.0), "bot-read": RuleOverride()}
    )
    assert reg.get("bot-media").refill_interval == 12.0
    assert reg.get("bot-read") == DEFAULT_RULES["bot-read"]


def test_override_of_unknown_rule_is_rejected() -> None:
    with pytest.raises(ConfigurationError, match="bot-sned"):
        RuleRegistry({"bot-sned": RuleOverride(burst=1)})


def test_custom_rules_must_contain_ip_rule() -> None:
    only = {"bot-send": DEFAULT_RULES["bot-send"]}
    with pytest.raises(ConfigurationError, match="bot-api-ip"):
        RuleRegistry(rules=only)


def test_custom_rule_set() -> None:
    custom = {
        IP_RULE_NAME: DEFAULT_RULES[IP_RULE_NAME],
        "bot-new": RateLimitRule("bot-new", 1, 1.0, 5, 10.0, routes=("GET /new",)),
    }
    reg = RuleRegistry(rules=custom)
    assert reg.rules_for("GET /new") == ("bot-new",)


@pytest.mark.parametrize(
    "kwargs",
    [
        {"name": ""},
        {"burst": 0},
        {"refill_interval": 0.0},
        {"refill_interval": float("inf")},
        {"refill_interval": float("nan")},
        {"window_cap": 0},
        {"window_seconds": 0.0},
        {"window_seconds": float("inf")},
    ],
)
def test_invalid_rule_parameters_rejected(kwargs: dict[str, object]) -> None:
    base: dict[str, object] = {
        "name": "x",
        "burst": 1,
        "refill_interval": 1.0,
        "window_cap": 1,
        "window_seconds": 1.0,
    }
    base.update(kwargs)
    with pytest.raises(ConfigurationError):
        RateLimitRule(**base)  # type: ignore[arg-type]
