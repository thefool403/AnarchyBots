"""Typed argument parsing: turn a handler signature into converters.

A command handler is an ordinary function whose first parameter is the context and whose other
parameters are the command's arguments, typed with annotations::

    @app.command("remind")
    async def remind(ctx, minutes: int, unit: Literal["m", "h"] = "m", *, ...)  # keyword-only: not allowed

Supported annotations: ``str`` (default when unannotated), ``int``, ``float``, ``bool``, ``Enum``
subclasses (by member name or value), ``Literal[...]``, ``X | None`` / ``Optional[X]``, ``*args: X``
(variadic) and ``Annotated[str, Rest()]`` (the raw remaining text, spacing preserved). Custom converters
use ``Annotated[T, Converter(fn)]`` with ``fn(ctx, token) -> T`` (sync or async).

All conversions are strict and bounded (no ``eval``, no ``int()`` of unbounded strings, no ``nan``/
``inf`` floats) and every failure is a :class:`~AnarchyBots.commands.errors.UsageError` that names the
*argument*, never echoes the value.
"""

from __future__ import annotations

import enum
import inspect
import math
import re
import types
import typing
from dataclasses import dataclass
from typing import TYPE_CHECKING, Annotated, Any, Final, Literal, Union, get_args, get_origin

from AnarchyBots.commands.errors import CommandRegistrationError, UsageError

if TYPE_CHECKING:
    from collections.abc import Callable

__all__ = [
    "MISSING",
    "Converter",
    "Param",
    "Rest",
    "RestText",
    "bind_arguments",
    "build_params",
]


class _Missing:
    __slots__ = ()

    def __repr__(self) -> str:
        return "MISSING"

    def __bool__(self) -> bool:
        return False


MISSING: Final = _Missing()
"""Marks a parameter without a default (i.e. required)."""

# ASCII digits only: ``\d`` would also match e.g. Arabic-Indic digits, which ``int()`` accepts.
_INT_RE: Final = re.compile(r"[+-]?[0-9]{1,18}")
_FLOAT_RE: Final = re.compile(r"[+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[eE][+-]?[0-9]{1,3})?")
_TRUE: Final = frozenset({"true", "yes", "y", "on", "1", "enable", "enabled"})
_FALSE: Final = frozenset({"false", "no", "n", "off", "0", "disable", "disabled"})
_MAX_TOKEN_FOR_NUMBER: Final = 40
_MAX_LABEL: Final = 60


class Rest:
    """Annotation marker: take **all remaining text** as one ``str`` (``Annotated[str, Rest()]``)."""

    __slots__ = ()


RestText = Annotated[str, Rest()]
"""Shorthand for ``Annotated[str, Rest()]``."""


@dataclass(frozen=True, slots=True)
class Converter:
    """Annotation marker: ``Annotated[T, Converter(fn)]`` converts a token with ``fn(ctx, token)``.

    ``fn`` may be sync or async and should raise ``ValueError`` (turned into a
    :class:`UsageError`) for invalid input. ``label`` is shown in the usage text.
    """

    fn: Callable[[Any, str], Any]
    label: str | None = None


@dataclass(frozen=True, slots=True)
class Param:
    """One compiled handler parameter."""

    name: str
    kind: Literal["positional", "varargs", "rest"]
    convert: Callable[[Any, str], Any]
    label: str
    default: Any = MISSING

    @property
    def required(self) -> bool:
        return self.default is MISSING and self.kind == "positional"

    def usage(self) -> str:
        """``<name>`` (required), ``[name]`` (optional), ``[name...]`` (variadic), ``<text...>`` (rest)."""
        if self.kind == "varargs":
            return f"[{self.name}...]"
        if self.kind == "rest":
            return f"<{self.name}...>" if self.default is MISSING else f"[{self.name}...]"
        return f"<{self.name}>" if self.required else f"[{self.name}]"


# ---------------------------------------------------------------------------------------------
def _fail(name: str, expected: str) -> UsageError:
    return UsageError(f"Argument '{name}' must be {expected}.", argument=name)


def _str_converter(_ctx: Any, token: str) -> str:
    return token


def _make_int(name: str) -> Callable[[Any, str], int]:
    def convert(_ctx: Any, token: str) -> int:
        if len(token) > _MAX_TOKEN_FOR_NUMBER or _INT_RE.fullmatch(token) is None:
            raise _fail(name, "a whole number")
        return int(token, 10)

    return convert


def _make_float(name: str) -> Callable[[Any, str], float]:
    def convert(_ctx: Any, token: str) -> float:
        if len(token) > _MAX_TOKEN_FOR_NUMBER or _FLOAT_RE.fullmatch(token) is None:
            raise _fail(name, "a number")
        value = float(token)
        if not math.isfinite(value):
            raise _fail(name, "a finite number")
        return value

    return convert


def _make_bool(name: str) -> Callable[[Any, str], bool]:
    def convert(_ctx: Any, token: str) -> bool:
        lowered = token.casefold()
        if lowered in _TRUE:
            return True
        if lowered in _FALSE:
            return False
        raise _fail(name, "yes or no")

    return convert


def _make_choice(name: str, mapping: dict[str, Any], label: str) -> Callable[[Any, str], Any]:
    def convert(_ctx: Any, token: str) -> Any:
        try:
            return mapping[token.casefold()]
        except KeyError:
            raise _fail(name, f"one of {label}") from None

    return convert


def _make_custom(name: str, fn: Callable[[Any, str], Any]) -> Callable[[Any, str], Any]:
    async def convert(ctx: Any, token: str) -> Any:
        try:
            result = fn(ctx, token)
            if inspect.isawaitable(result):
                result = await result
        except UsageError:
            raise
        except (ValueError, TypeError, ArithmeticError):
            raise _fail(name, "valid") from None
        return result

    return convert


def _truncate(label: str) -> str:
    return label if len(label) <= _MAX_LABEL else label[: _MAX_LABEL - 1] + "…"


def _converter_for(  # noqa: PLR0911 - one return per supported annotation family
    annotation: Any, name: str
) -> tuple[Callable[[Any, str], Any], str]:
    """Return ``(converter, label)`` for one non-variadic annotation."""
    if annotation is inspect.Parameter.empty or annotation is Any or annotation is str:
        return _str_converter, "text"
    origin = get_origin(annotation)
    if origin is Annotated:
        base, *meta = get_args(annotation)
        for item in meta:
            if isinstance(item, Converter):
                return _make_custom(name, item.fn), item.label or "value"
        return _converter_for(base, name)
    if origin is Union or origin is types.UnionType:
        members = [a for a in get_args(annotation) if a is not type(None)]
        if len(members) == len(get_args(annotation)) or len(members) != 1:
            raise CommandRegistrationError(
                f"argument '{name}': only 'X | None' unions are supported, not {annotation!r}"
            )
        return _converter_for(members[0], name)
    if origin is Literal:
        values = get_args(annotation)
        mapping: dict[str, Any] = {}
        for value in values:
            if not isinstance(value, (str, int, bool)):
                raise CommandRegistrationError(
                    f"argument '{name}': Literal values must be str, int or bool"
                )
            mapping.setdefault(str(value).casefold(), value)
        label = _truncate("|".join(str(v) for v in values))
        return _make_choice(name, mapping, label), label
    if annotation is bool:
        return _make_bool(name), "yes|no"
    if annotation is int:
        return _make_int(name), "number"
    if annotation is float:
        return _make_float(name), "number"
    if isinstance(annotation, type) and issubclass(annotation, enum.Enum):
        enum_map: dict[str, Any] = {}
        for member in annotation:
            enum_map.setdefault(member.name.casefold(), member)
            enum_map.setdefault(str(member.value).casefold(), member)
        label = _truncate("|".join(m.name.lower() for m in annotation))
        return _make_choice(name, enum_map, label), label
    raise CommandRegistrationError(
        f"argument '{name}': unsupported annotation {annotation!r} "
        "(use str, int, float, bool, Enum, Literal, X | None, Annotated[..., Converter(fn)] or Rest)"
    )


def build_params(handler: Callable[..., Any]) -> tuple[Param, ...]:
    """Compile ``handler``'s signature (everything after the context) into :class:`Param` objects.

    Raises:
        CommandRegistrationError: unsupported signature or annotation, so mistakes surface at
            registration time.
    """
    try:
        signature = inspect.signature(handler)
        hints = typing.get_type_hints(handler, include_extras=True)
    except (TypeError, ValueError, NameError) as exc:
        raise CommandRegistrationError(
            f"cannot inspect the signature of {getattr(handler, '__qualname__', handler)!r}: {exc}"
        ) from exc
    parameters = list(signature.parameters.values())
    if not parameters:
        raise CommandRegistrationError(
            f"{getattr(handler, '__qualname__', handler)!r} must accept the context as its first parameter"
        )
    first = parameters[0]
    if first.kind not in (
        inspect.Parameter.POSITIONAL_ONLY,
        inspect.Parameter.POSITIONAL_OR_KEYWORD,
    ):
        raise CommandRegistrationError("the first parameter must be the command context")
    params: list[Param] = []
    seen_rest = seen_varargs = False
    for parameter in parameters[1:]:
        name = parameter.name
        if seen_rest or seen_varargs:
            raise CommandRegistrationError(
                f"argument '{name}': nothing may follow a variadic or rest argument"
            )
        annotation = hints.get(name, parameter.annotation)
        if parameter.kind is inspect.Parameter.VAR_KEYWORD:
            raise CommandRegistrationError("**kwargs handlers are not supported")
        if parameter.kind is inspect.Parameter.KEYWORD_ONLY:
            raise CommandRegistrationError(
                f"argument '{name}': keyword-only parameters are not supported"
            )
        if parameter.kind is inspect.Parameter.VAR_POSITIONAL:
            conv, label = _converter_for(annotation, name)
            params.append(Param(name, "varargs", conv, label))
            seen_varargs = True
            continue
        default = MISSING if parameter.default is inspect.Parameter.empty else parameter.default
        if get_origin(annotation) is Annotated and any(
            m is Rest or isinstance(m, Rest) for m in get_args(annotation)[1:]
        ):
            base = get_args(annotation)[0]
            if base is not str:
                raise CommandRegistrationError(f"argument '{name}': Rest must wrap str")
            params.append(Param(name, "rest", _str_converter, "text", default))
            seen_rest = True
            continue
        conv, label = _converter_for(annotation, name)
        params.append(Param(name, "positional", conv, label, default))
    return tuple(params)


async def _convert(param: Param, ctx: Any, token: str) -> Any:
    result = param.convert(ctx, token)
    if inspect.isawaitable(result):
        result = await result
    return result


async def bind_arguments(params: tuple[Param, ...], tokens: Any, ctx: Any) -> list[Any]:
    """Convert ``tokens`` (a :class:`~AnarchyBots.commands.parser.Tokens`) to handler arguments.

    Returns the positional argument list (the variadic tail flattened in). Trailing optional
    parameters without a token are simply omitted so the handler's own defaults apply.

    Raises:
        UsageError: a required argument is missing, a value is invalid or there are too many tokens.
    """
    values = tokens.values
    out: list[Any] = []
    index = 0
    for param in params:
        if param.kind == "varargs":
            while index < len(values):
                out.append(await _convert(param, ctx, values[index]))
                index += 1
            return out
        if param.kind == "rest":
            rest = tokens.rest_from(index)
            index = len(values)
            if rest:
                out.append(rest)
            elif param.default is MISSING:
                raise UsageError(f"Missing argument '{param.name}'.", argument=param.name)
            return out
        if index >= len(values):
            if param.default is MISSING:
                raise UsageError(f"Missing argument '{param.name}'.", argument=param.name)
            return out
        out.append(await _convert(param, ctx, values[index]))
        index += 1
    if index < len(values):
        raise UsageError("Too many arguments.")
    return out
