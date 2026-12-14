"""Cross-cutting behaviour of the model base classes (errors, lenient parsing, extras, ids)."""

from __future__ import annotations

import json
import uuid
from typing import Any

import pydantic
import pytest

from AnarchyBots.exceptions import AnarchyError, ValidationError
from AnarchyBots.models import (
    AnarchyModel,
    BotInfo,
    Button,
    Embed,
    Message,
    SendMessageRequest,
    Thread,
    convert_validation_error,
    parse_uuid,
)
from AnarchyBots.models._types import to_snake


class TestErrorConversion:
    def test_builders_raise_sdk_validation_error_not_pydantic(self) -> None:
        with pytest.raises(ValidationError) as info:
            Button(id="bad id!", label="x")
        assert isinstance(info.value, ValueError)
        assert isinstance(info.value, AnarchyError)
        assert not isinstance(info.value, pydantic.ValidationError)
        assert info.value.field == "id"
        assert info.value.__suppress_context__  # no noisy pydantic traceback chained

    def test_model_validate_and_json_raise_sdk_error(self) -> None:
        with pytest.raises(ValidationError):
            Button.model_validate({"id": "bad id", "label": "x"})
        with pytest.raises(ValidationError):
            Button.model_validate_json('{"id": "bad id", "label": "x"}')

    def test_value_is_never_copied_into_the_message(self) -> None:
        secret = "S3CR3T-value-with-space "
        with pytest.raises(ValidationError) as info:
            Button(id=secret, label="x")
        assert "S3CR3T" not in str(info.value)

    def test_multiple_problems_are_counted(self) -> None:
        with pytest.raises(ValidationError) as info:
            Button(id="bad id", label="")
        assert "+1 more problem" in info.value.message

    def test_convert_helper_joins_prefix(self) -> None:
        try:
            Button.__pydantic_validator__.validate_python({"id": "bad id", "label": "x"})
        except pydantic.ValidationError as exc:
            converted = convert_validation_error(exc, prefix="buttons.3")
        assert converted.field == "buttons.3.id"

    def test_missing_required_field_names_the_field(self) -> None:
        with pytest.raises(ValidationError) as info:
            Button(id="ok")  # type: ignore[call-arg]
        assert info.value.field == "label"


class TestLenientNestedParsing:
    """Guards the ``__pydantic_base_init__`` marker: nested builders keep the lenient context."""

    def test_server_data_that_breaks_local_limits_still_parses(self) -> None:
        wire = {
            "messageId": "1",
            "extensions": {
                "bot": {
                    "id": "u",
                    "buttons": [{"id": "not valid id!", "label": "x" * 100}],
                    "embed": {
                        "title": "t" * 400,
                        "color": "red",
                        "image": {"url": "https://h.example/m/x.webp"},
                    },
                }
            },
        }
        message = Message.model_validate(wire)
        assert message.buttons[0].label == "x" * 100
        assert message.embed is not None
        assert len(message.embed.title or "") == 400
        assert message.embed.image == "https://h.example/m/x.webp"

    def test_unknown_keys_in_builders_are_kept_when_lenient_but_rejected_when_strict(self) -> None:
        parsed = Embed.model_validate({"title": "t", "futureThing": 1}, context={"lenient": True})
        assert parsed.extras == {"futureThing": 1}
        with pytest.raises(ValidationError, match="futureThing"):
            Embed.model_validate({"title": "t", "futureThing": 1})
        with pytest.raises(ValidationError, match="titel"):
            Embed(title="x", titel="y")  # typo fails loudly

    def test_response_models_reject_structurally_broken_payload_with_plain_pydantic_error(
        self,
    ) -> None:
        with pytest.raises(pydantic.ValidationError):
            Message.model_validate({"threadId": "1"})  # messageId is required


class TestValidationContext:
    def test_response_models_parse_json_leniently(self) -> None:
        button = '{"id": "bad id", "label": ""}'
        text = '{"messageId": "1", "extensions": {"bot": {"buttons": [' + button + "]}}}"
        assert Message.model_validate_json(text).buttons[0].id == "bad id"

    def test_an_explicit_context_wins_over_the_default(self) -> None:
        wire = {"messageId": "1", "extensions": {"bot": {"embed": {"title": "t" * 400}}}}
        strict = {"lenient": False}
        with pytest.raises(pydantic.ValidationError):  # nested embed limit applies again
            Message.model_validate(wire, context=strict)
        with pytest.raises(pydantic.ValidationError):
            Message.model_validate_json(json.dumps(wire), context=strict)
        assert Message.model_validate(wire, context={"lenient": True}).embed is not None

    def test_request_models_accept_the_lenient_context_for_replaying_server_data(self) -> None:
        assert SendMessageRequest.model_validate({}, context={"lenient": True}).to_wire() == {}

    def test_request_model_rejects_non_mappings(self) -> None:
        with pytest.raises(ValidationError):
            SendMessageRequest.model_validate(["content"])

    def test_malformed_urls_are_rejected_not_crashed_on(self) -> None:
        for url in ("https://[::1", "https://[bad", "https://exa mple.test"):
            with pytest.raises(ValidationError):
                Embed(title="t", url=url)


class TestExtrasAndRaw:
    def test_unknown_fields_survive_a_round_trip(self) -> None:
        wire = {"threadId": "48213", "ndcId": 12, "title": "General", "brandNew": {"a": [1, 2]}}
        thread = Thread.model_validate(wire)
        assert thread.extras == {"brandNew": {"a": [1, 2]}}
        out = thread.to_wire()
        assert out["brandNew"] == {"a": [1, 2]}
        assert out["threadId"] == "48213"

    def test_raw_without_keep_raw_is_rebuilt_wire(self) -> None:
        thread = Thread.from_wire({"threadId": "7", "x": 1})
        assert thread.raw == thread.to_wire() == {"threadId": "7", "x": 1}

    def test_keep_raw_keeps_a_reference_not_a_copy(self) -> None:
        data = {"threadId": "7", "x": 1}
        thread = Thread.from_wire(data, keep_raw=True)
        assert thread.raw is data

    def test_models_are_immutable(self) -> None:
        thread = Thread.model_validate({"threadId": "7"})
        with pytest.raises(pydantic.ValidationError):
            thread.title = "x"  # type: ignore[misc]
        button = Button(id="a", label="A")
        with pytest.raises(pydantic.ValidationError):
            button.label = "B"  # type: ignore[misc]

    def test_python_names_and_camel_aliases_are_both_accepted(self) -> None:
        by_alias = Thread.model_validate({"threadId": "7", "ndcId": 3})
        by_name = Thread(thread_id="7", ndc_id=3)
        assert by_alias == by_name
        assert by_alias.to_wire() == {"threadId": "7", "ndcId": 3}


class TestIdentifiers:
    @pytest.mark.parametrize("value", ["48213", "00123", "9" * 40, ""])
    def test_digit_strings_are_preserved_verbatim(self, value: str) -> None:
        assert Thread.model_validate({"threadId": value}).thread_id == value

    def test_integers_become_strings_never_the_other_way_round(self) -> None:
        thread = Thread.model_validate({"threadId": 48213})
        assert thread.thread_id == "48213"
        assert isinstance(thread.thread_id, str)

    def test_booleans_are_not_identifiers(self) -> None:
        with pytest.raises(pydantic.ValidationError):
            Thread.model_validate({"threadId": True})

    def test_uuid_strings_are_kept_exactly_and_uuid_objects_are_rendered(self) -> None:
        upper = "6F1C2B9E-3D4A-4E5F-8A7B-1C2D3E4F5A6B"
        info = BotInfo.model_validate({"botId": upper, "uid": uuid.UUID(int=5), "name": "x"})
        assert info.bot_id == upper  # no case normalisation
        assert info.uid == "00000000-0000-0000-0000-000000000005"

    def test_parse_uuid_never_raises(self) -> None:
        assert parse_uuid("6f1c2b9e-3d4a-4e5f-8a7b-1c2d3e4f5a6b") == uuid.UUID(
            "6f1c2b9e-3d4a-4e5f-8a7b-1c2d3e4f5a6b"
        )
        for bad in ("nope", "", None, "6f1c"):
            assert parse_uuid(bad) is None
        assert parse_uuid(5) is None  # type: ignore[arg-type]

    @pytest.mark.parametrize(
        ("camel", "snake"),
        [
            ("replyMessageId", "reply_message_id"),
            ("id", "id"),
            ("refId", "ref_id"),
            ("ndcId", "ndc_id"),
        ],
    )
    def test_to_snake(self, camel: str, snake: str) -> None:
        assert to_snake(camel) == snake


def test_every_public_model_is_an_anarchy_model() -> None:
    import AnarchyBots.models as models

    classes: list[Any] = [
        getattr(models, n) for n in models.__all__ if isinstance(getattr(models, n), type)
    ]
    pydantic_models = [c for c in classes if issubclass(c, pydantic.BaseModel)]
    assert pydantic_models
    assert all(issubclass(c, AnarchyModel) for c in pydantic_models)
