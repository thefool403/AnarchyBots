"""Bounded-cardinality label normalisation + cross-checks against the other SDK modules."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from hypothesis import given
from hypothesis import strategies as st

from AnarchyBots import exceptions as exc
from AnarchyBots.constants import EVENT_TYPES
from AnarchyBots.observability import labels as lbl
from AnarchyBots.observability.labels import BotLabeler


class TestNormalisers:
    def test_endpoint_known_template_passes(self) -> None:
        assert (
            lbl.endpoint_label("POST /threads/:threadId/messages")
            == "POST /threads/:threadId/messages"
        )

    def test_endpoint_rendered_path_is_bucketed(self) -> None:
        # a rendered path would create one series per chat
        assert lbl.endpoint_label("POST /threads/48213/messages") == lbl.OTHER
        assert lbl.endpoint_label(None) == lbl.OTHER

    def test_method(self) -> None:
        assert lbl.method_label("get") == "GET"
        assert lbl.method_label("TRACE") == lbl.OTHER
        assert lbl.method_label(None) == lbl.OTHER

    @pytest.mark.parametrize(
        ("status", "expected"),
        [
            (None, "none"),
            (200, "2xx"),
            (204, "2xx"),
            (301, "3xx"),
            (404, "4xx"),
            (429, "4xx"),
            (503, "5xx"),
            (100, "1xx"),
            (0, "other"),
            (600, "other"),
            (-5, "other"),
        ],
    )
    def test_status_class(self, status: int | None, expected: str) -> None:
        assert lbl.status_class(status) == expected

    def test_cause(self) -> None:
        assert lbl.cause_label("not_in_chat") == "not_in_chat"
        assert lbl.cause_label("brand_new_cause_v1_2") == lbl.OTHER
        assert lbl.cause_label(None) == lbl.NONE

    def test_rule(self) -> None:
        assert lbl.rule_label("bot-send") == "bot-send"
        assert lbl.rule_label("bot-future") == lbl.OTHER
        assert lbl.rule_label(None) == lbl.NONE

    def test_event_type(self) -> None:
        assert lbl.event_type_label("message") == "message"
        assert lbl.event_type_label("room.future") == lbl.OTHER
        assert lbl.event_type_label(None) == lbl.OTHER

    def test_outcome_and_reason(self) -> None:
        assert lbl.outcome_label("ok") == "ok"
        assert lbl.outcome_label("weird") == lbl.OTHER
        assert lbl.outcome_label(None) == lbl.OTHER
        assert lbl.retry_reason_label("timeout") == "timeout"
        assert lbl.retry_reason_label("because") == lbl.OTHER
        assert lbl.retry_reason_label(None) == lbl.OTHER

    def test_live_state_is_case_insensitive(self) -> None:
        assert lbl.live_state_label("ready") == "READY"
        assert lbl.live_state_label("EXPLODED") == lbl.OTHER
        assert lbl.live_state_label(None) == lbl.OTHER

    def test_bot_kind(self) -> None:
        assert lbl.bot_kind_label("Community") == "community"
        assert lbl.bot_kind_label("admin") == lbl.OTHER
        assert lbl.bot_kind_label(None) == lbl.NONE

    def test_error_type_is_derived_from_the_sdk_hierarchy(self) -> None:
        assert lbl.error_type_label("InvalidTokenError") == "InvalidTokenError"
        assert lbl.error_type_label("NetworkError") == "NetworkError"
        assert lbl.error_type_label("ValueError") == lbl.OTHER
        assert lbl.error_type_label(None) == lbl.OTHER


class TestBoundedness:
    """Whatever string goes in, the output set stays closed and small."""

    @given(st.text())
    def test_all_normalisers_return_members_of_closed_sets(self, value: str) -> None:
        assert lbl.endpoint_label(value) in lbl.KNOWN_ENDPOINTS | {lbl.OTHER}
        assert lbl.cause_label(value) in exc.KNOWN_ERROR_CAUSES | {lbl.OTHER}
        assert lbl.rule_label(value) in lbl.KNOWN_RULES | {lbl.OTHER}
        assert lbl.event_type_label(value) in lbl.KNOWN_EVENT_TYPES | {lbl.OTHER}
        assert lbl.outcome_label(value) in lbl.KNOWN_OUTCOMES | {lbl.OTHER}
        assert lbl.retry_reason_label(value) in lbl.KNOWN_RETRY_REASONS | {lbl.OTHER}
        assert lbl.live_state_label(value) in lbl.KNOWN_LIVE_STATES | {lbl.OTHER}
        assert lbl.bot_kind_label(value) in {"developer", "community", lbl.OTHER}
        assert lbl.method_label(value) in {"GET", "POST", "PUT", "PATCH", "DELETE", lbl.OTHER}
        assert lbl.error_type_label(value) in lbl.KNOWN_ERROR_TYPES | {lbl.OTHER}

    @given(st.integers())
    def test_status_class_is_closed(self, status: int) -> None:
        assert lbl.status_class(status) in {"1xx", "2xx", "3xx", "4xx", "5xx", lbl.OTHER}


class TestCrossChecks:
    """The local allow-lists must not drift from the modules that own the real values."""

    def test_event_types_match_constants(self) -> None:
        assert frozenset(EVENT_TYPES) == lbl.KNOWN_EVENT_TYPES
        assert len(lbl.KNOWN_EVENT_TYPES) == 13

    def test_rules_match_the_rate_limit_registry(self) -> None:
        from AnarchyBots.rate_limits.rules import DEFAULT_RULES

        assert frozenset(DEFAULT_RULES) == lbl.KNOWN_RULES

    def test_retry_reasons_match_the_retry_engine(self) -> None:
        from AnarchyBots.retry.policy import RetryReason

        values = {v for k, v in vars(RetryReason).items() if k.isupper() and isinstance(v, str)}
        assert values <= lbl.KNOWN_RETRY_REASONS, values - lbl.KNOWN_RETRY_REASONS

    def test_endpoints_match_the_contract_manifest(self) -> None:
        manifest = Path(__file__).resolve().parents[3] / "contracts" / "api-v1.json"
        if not manifest.exists():  # contracts agent may not have landed it yet
            pytest.skip("contracts/api-v1.json not present")
        data = json.loads(manifest.read_text(encoding="utf-8"))
        endpoints = data.get("endpoints", data)
        found: set[str] = set()
        items = endpoints.values() if isinstance(endpoints, dict) else endpoints
        for item in items:
            if isinstance(item, dict) and "method" in item and "path" in item:
                found.add(f"{item['method']} {item['path']}")
        if not found:
            pytest.skip("manifest has no recognisable method/path entries")
        assert found == set(lbl.KNOWN_ENDPOINTS)

    def test_causes_are_the_exception_modules(self) -> None:
        assert lbl.cause_label("invalid_embed") == "invalid_embed"
        assert exc.KNOWN_ERROR_CAUSES  # sanity


class TestBotLabeler:
    def test_none_and_empty_map_to_none(self) -> None:
        labeler = BotLabeler()
        assert labeler.label(None) == lbl.NO_BOT
        assert labeler.label("") == lbl.NO_BOT

    def test_label_is_opaque_stable_and_not_the_raw_id(self) -> None:
        labeler = BotLabeler()
        bot = "6f1c2b9e-3d4a-4e5f-8a7b-1c2d3e4f5a6b"
        value = labeler.label(bot)
        assert value == labeler.label(bot)
        assert len(value) == 8
        assert bot not in value
        assert value != bot[:8]

    def test_cap_is_enforced(self) -> None:
        labeler = BotLabeler(max_bots=3)
        values = {labeler.label(f"bot-{i}") for i in range(50)}
        assert len(values) == 4  # three distinct hashes + the shared "other"
        assert lbl.OTHER in values
        assert len(labeler) == 3
        # an already-known bot keeps its label past the cap
        assert labeler.label("bot-0") != lbl.OTHER

    def test_salt_changes_the_hash(self) -> None:
        assert BotLabeler(salt=b"a").label("x") != BotLabeler(salt=b"b").label("x")

    @pytest.mark.parametrize(("kwargs"), [{"max_bots": 0}, {"hash_length": 3}, {"hash_length": 33}])
    def test_invalid_arguments(self, kwargs: dict[str, int]) -> None:
        with pytest.raises(ValueError):
            BotLabeler(**kwargs)

    def test_repr_has_no_ids(self) -> None:
        labeler = BotLabeler()
        labeler.label("secret-bot-id")
        assert "secret-bot-id" not in repr(labeler)
        assert labeler.max_bots == 100
