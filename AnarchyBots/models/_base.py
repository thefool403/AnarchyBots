"""Base classes shared by every model.

Three flavours, picked per model according to *who produced the data*:

* ``ResponseModel``: data that came **from the server**. Parsed *leniently*
  (``context={"lenient": True}``): unknown fields are kept (``extra="allow"``, see
  :attr:`AnarchyModel.extras`), upstream limit changes never raise, values are immutable. A
  structurally impossible payload (e.g. a missing required key) raises the plain
  :class:`pydantic.ValidationError`; the REST layer converts that into
  :class:`AnarchyBots.exceptions.ProtocolError`.
* ``BuilderModel``: data that the **application builds** and the SDK sends (``Button``,
  ``Embed`` ...). Validated *strictly* against every documented upstream limit. A failure raises
  :class:`AnarchyBots.exceptions.ValidationError` (never pydantic's own error) whose ``.field`` is
  a Python-style dotted path such as ``"embed.fields.2.value"``. The same classes also parse server
  data when validated with ``context={"lenient": True}`` (that is how
  ``Message.extensions.bot.embed`` is read).
* ``RequestModel``: a ``BuilderModel`` that is a complete request body (``SendMessageRequest``
  ...); unknown keys are rejected.

Memory / "raw" access policy
----------------------------

Models do **not** keep a second copy of the mapping they were parsed from. Unknown fields live in
``model_extra`` and :meth:`AnarchyModel.to_wire` re-creates the wire form (known and unknown fields,
camelCase keys). The transport layer's ``ApiResponse.raw`` already holds the original parsed
object; pass ``keep_raw=True`` to :meth:`AnarchyModel.from_wire` to keep a *reference* (not a copy)
to it on the model, exposed as :attr:`AnarchyModel.raw`.
"""

from __future__ import annotations

# ruff: noqa: TC003
# (pydantic resolves field annotations at runtime, so these imports must stay at module level.)
from collections.abc import Mapping
from typing import TYPE_CHECKING, Any, Self

from pydantic import BaseModel, ConfigDict, model_validator
from pydantic import ValidationError as PydanticValidationError
from pydantic.alias_generators import to_camel
from pydantic_core import PydanticCustomError

from AnarchyBots.exceptions import ValidationError
from AnarchyBots.models._types import is_lenient, to_snake

if TYPE_CHECKING:
    from pydantic import ValidationInfo

__all__ = [
    "AnarchyModel",
    "BuilderModel",
    "RequestModel",
    "ResponseModel",
    "convert_validation_error",
]

_LENIENT_CONTEXT: dict[str, Any] = {"lenient": True}
_RAW_KEY = "_raw"


def _field_path(loc: tuple[int | str, ...], prefix: str = "") -> str | None:
    parts = [to_snake(p) if isinstance(p, str) else str(p) for p in loc]
    if prefix:
        parts.insert(0, prefix)
    return ".".join(parts) or None


def convert_validation_error(exc: PydanticValidationError, *, prefix: str = "") -> ValidationError:
    """Translate a pydantic error into the SDK's :class:`~AnarchyBots.exceptions.ValidationError`.

    Only the *first* problem is reported as the exception (``.field`` / ``.limit``); the message
    mentions how many more there are. The offending *value* is never copied into the message (it may
    be sensitive).
    """
    errors = exc.errors(include_url=False, include_input=False, include_context=True)
    first = errors[0]
    ctx = first.get("ctx") or {}
    path = _field_path(first["loc"], prefix)
    limit = None
    for key in ("max_length", "min_length", "limit", "le", "ge", "lt", "gt"):
        if key in ctx:
            limit = ctx[key]
            break
    message = str(first["msg"]).removeprefix("Value error, ")
    inner = ctx.get("error")
    if isinstance(
        inner, ValidationError
    ):  # a nested builder already produced an SDK error: join the paths
        inner_path = inner.field
        message = inner.message.removeprefix(f"{inner_path}: ") if inner_path else inner.message
        limit = inner.limit if inner.limit is not None else limit
        if inner_path and path and not (path == inner_path or path.endswith(f".{inner_path}")):
            path = f"{path}.{inner_path}"
        else:
            path = path or inner_path
    if len(errors) > 1:
        message = f"{message} (+{len(errors) - 1} more problem(s))"
    return ValidationError(message, field=path, limit=limit)


class AnarchyModel(BaseModel):
    """Common configuration of every SDK model (camelCase aliases, unknown fields kept)."""

    model_config = ConfigDict(
        alias_generator=to_camel,
        populate_by_name=True,
        extra="allow",
        frozen=True,
        protected_namespaces=(),
        arbitrary_types_allowed=True,
        ser_json_timedelta="float",
    )

    # NOTE: the optional "raw" reference is deliberately NOT a ``PrivateAttr``. A private attribute
    # on this base class makes pydantic re-wrap ``model_post_init`` at *every* level of the class
    # hierarchy, so one parsed ``message`` event ran the initialiser 15 times (a ``MessageEvent`` six
    # times); that was a third of the cost of parsing an event. The
    # reference lives in pydantic's private-state slot instead, so equality, copying and pickling
    # behave exactly as they did with a ``PrivateAttr``.

    # ------------------------------------------------------------------ introspection
    @property
    def extras(self) -> dict[str, Any]:
        """Fields the SDK does not model (new upstream fields land here, untouched)."""
        return dict(self.model_extra or {})

    @property
    def raw(self) -> Mapping[str, Any]:
        """The parsed wire object: the referenced original if ``keep_raw=True`` was used, else a
        rebuilt copy.
        """
        private = self.__pydantic_private__
        raw = private.get(_RAW_KEY) if private else None
        return raw if raw is not None else self.to_wire()

    # ------------------------------------------------------------------ (de)serialisation
    def to_wire(self) -> dict[str, Any]:
        """JSON-compatible dict with upstream camelCase keys (explicitly-set fields and unknown
        extras).
        """
        return self.model_dump(mode="json", by_alias=True, exclude_unset=True)

    @classmethod
    def from_wire(cls, data: Mapping[str, Any], *, keep_raw: bool = False) -> Self:
        """Parse an upstream JSON object (leniently for response models)."""
        obj = cls.model_validate(data)
        if keep_raw:
            private = obj.__pydantic_private__
            if private is None:
                private = {}
                object.__setattr__(obj, "__pydantic_private__", private)
            private[_RAW_KEY] = data
        return obj


class ResponseModel(AnarchyModel):
    """A model for server data: lenient validation, immutable, forward compatible."""

    @classmethod
    def model_validate(cls, obj: Any, **kwargs: Any) -> Self:
        if kwargs.get("context") is None:
            kwargs["context"] = _LENIENT_CONTEXT
        return super().model_validate(obj, **kwargs)

    @classmethod
    def model_validate_json(cls, json_data: str | bytes | bytearray, **kwargs: Any) -> Self:
        if kwargs.get("context") is None:
            kwargs["context"] = _LENIENT_CONTEXT
        return super().model_validate_json(json_data, **kwargs)


class BuilderModel(AnarchyModel):
    """A validated, immutable model that the application constructs (and that may also be parsed
    from the server).
    """

    def __init__(self, /, **data: Any) -> None:
        try:
            super().__init__(**data)
        except PydanticValidationError as exc:
            raise convert_validation_error(exc) from None

    # Pydantic treats a custom ``__init__`` as "call me for *nested* validation too", which would
    # drop the
    # validation context (and with it lenient parsing of server data). The marker below is the one
    # pydantic
    # itself puts on ``BaseModel.__init__`` / ``RootModel.__init__``; ``test_models_lenient_nested``
    # guards it.
    __init__.__pydantic_base_init__ = True  # type: ignore[attr-defined]  # pyright: ignore[reportFunctionMemberAccess]

    @classmethod
    def model_validate(cls, obj: Any, **kwargs: Any) -> Self:
        try:
            return super().model_validate(obj, **kwargs)
        except PydanticValidationError as exc:
            raise convert_validation_error(exc) from None

    @classmethod
    def model_validate_json(cls, json_data: str | bytes | bytearray, **kwargs: Any) -> Self:
        try:
            return super().model_validate_json(json_data, **kwargs)
        except PydanticValidationError as exc:
            raise convert_validation_error(exc) from None

    @model_validator(mode="after")
    def _reject_unknown_keys(self, info: ValidationInfo) -> Self:
        """Typos such as ``Embed(titel=...)`` fail loudly instead of being silently dropped."""
        if self.model_extra and not is_lenient(info):
            names = ", ".join(sorted(self.model_extra))
            raise PydanticCustomError(
                "extra_forbidden", "Unknown field(s): {names}", {"names": names}
            )
        return self

    def _evolve(self, **changes: Any) -> Self:
        """Return a new, re-validated instance with ``changes`` applied (the builders' setters use
        this).
        """
        data = {name: getattr(self, name) for name in type(self).model_fields}
        data.update(changes)
        return type(self).model_validate(data)


class RequestModel(BuilderModel):
    """A complete request body: unknown keys are always rejected by pydantic itself."""

    model_config = ConfigDict(extra="forbid")
