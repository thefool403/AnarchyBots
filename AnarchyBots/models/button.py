"""Interactive buttons (``buttons`` of ``POST /threads/:threadId/messages``).

Upstream rules (https://api.anarchyapps.org/developers/bots#mensajes): up to 5 buttons per message;
``id`` of letters, digits, ``_`` or ``-`` (up to 32); ``label`` of up to 40 characters. Buttons can
only be *removed* after sending, never added or relabelled. A press arrives as an ``interaction``
event carrying ``buttonId`` and ``label`` (but **not** the presser's role: never use a button id as
a credential).
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from typing import Annotated, Any, Self, cast

from pydantic import AfterValidator, ValidationInfo
from pydantic_core import PydanticCustomError

from AnarchyBots.constants import BUTTON_ID_RE, Limits
from AnarchyBots.exceptions import ValidationError
from AnarchyBots.models._base import BuilderModel
from AnarchyBots.models._types import bounded, is_lenient

__all__ = ["Button", "ButtonId", "ButtonLabel", "buttons_to_wire", "coerce_buttons"]


def _check_button_id(value: str, info: ValidationInfo) -> str:
    if is_lenient(info):
        return value
    if BUTTON_ID_RE.fullmatch(value) is None:
        if len(value) > Limits.BUTTON_ID_MAX:
            raise PydanticCustomError(
                "string_too_long",
                "String should have at most {max_length} characters",
                {"max_length": Limits.BUTTON_ID_MAX},
            )
        raise PydanticCustomError(
            "button_id",
            "Button id must be 1-{max_length} letters, digits, '_' or '-'",
            {"max_length": Limits.BUTTON_ID_MAX},
        )
    return value


ButtonId = Annotated[str, AfterValidator(_check_button_id)]
ButtonLabel = Annotated[str, bounded(Limits.BUTTON_LABEL_MAX)]


class Button(BuilderModel):
    """A message button: ``Button(id="pause", label="Pause")``.

    Immutable and validated against the upstream limits on construction; invalid input raises
    :class:`AnarchyBots.exceptions.ValidationError`. Server-returned buttons are parsed with the
    same class (leniently).
    """

    id: ButtonId
    label: ButtonLabel

    def to_wire(self) -> dict[str, Any]:
        """The exact upstream shape: ``{"id": ..., "label": ...}``."""
        return {"id": self.id, "label": self.label}

    @classmethod
    def coerce(cls, value: Button | Mapping[str, Any] | tuple[str, str]) -> Self:
        """Accept a ``Button``, a ``{"id", "label"}`` mapping or an ``(id, label)`` pair."""
        if isinstance(value, Button):
            # Re-validate: the instance may have been parsed leniently from a server response.
            return cls(id=value.id, label=value.label)
        if isinstance(value, Mapping):
            return cls.model_validate(dict(value))
        pair: Any = value  # untyped callers may pass anything: check at runtime
        if isinstance(pair, tuple):
            items: tuple[Any, ...] = pair  # pyright: ignore[reportUnknownVariableType]
            if len(items) == 2:
                return cls(id=items[0], label=items[1])
        raise ValidationError(
            "Expected a Button, a mapping or an (id, label) pair", field="buttons"
        )


def coerce_buttons(values: Any) -> tuple[Button, ...]:
    """Normalise ``None``/a sequence of buttons-like values to a validated tuple (max 5)."""
    if values is None:
        return ()
    if isinstance(values, (str, bytes, Mapping)) or not hasattr(values, "__iter__"):
        raise ValidationError("buttons must be a sequence of Button objects", field="buttons")
    result: list[Button] = []
    for index, item in enumerate(cast("Iterable[Any]", values)):
        try:
            result.append(Button.coerce(item))
        except ValidationError as exc:
            sub = exc.field
            raise ValidationError(
                exc.message.removeprefix(f"{sub}: ") if sub else exc.message,
                field=f"buttons.{index}" + (f".{sub}" if sub else ""),
                limit=exc.limit,
            ) from None
    if len(result) > Limits.BUTTONS_MAX:
        raise ValidationError(
            f"At most {Limits.BUTTONS_MAX} buttons per message",
            field="buttons",
            limit=Limits.BUTTONS_MAX,
        )
    return tuple(result)


def buttons_to_wire(buttons: tuple[Button, ...]) -> list[dict[str, Any]]:
    """Serialise buttons to the JSON list the API expects."""
    return [b.to_wire() for b in buttons]
