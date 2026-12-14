"""Typed argument conversion and signature compilation."""

from __future__ import annotations

import enum
from typing import Annotated, Any, Literal

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from AnarchyBots.commands import (
    CommandRegistrationError,
    Converter,
    Rest,
    RestText,
    UsageError,
    tokenize,
)
from AnarchyBots.commands.converters import MISSING, bind_arguments, build_params


class Color(enum.Enum):
    RED = "r"
    GREEN = "g"


async def run(handler: Any, text: str, ctx: Any = None) -> list[Any]:
    return await bind_arguments(build_params(handler), tokenize(text), ctx)


async def h_int(ctx: Any, n: int) -> None: ...
async def h_float(ctx: Any, x: float) -> None: ...
async def h_bool(ctx: Any, flag: bool) -> None: ...
async def h_str(ctx: Any, a: str, b) -> None: ...
async def h_enum(ctx: Any, color: Color) -> None: ...
async def h_lit(ctx: Any, mode: Literal["fast", "slow", 3]) -> None: ...
async def h_opt(ctx: Any, who: str | None = None) -> None: ...
async def h_opt_required(ctx: Any, who: str | None) -> None: ...
async def h_defaults(ctx: Any, a: int, b: int = 5, c: str = "z") -> None: ...
async def h_var(ctx: Any, first: str, *rest: int) -> None: ...
async def h_rest(ctx: Any, who: str, text: RestText) -> None: ...
async def h_rest_default(ctx: Any, text: Annotated[str, Rest()] = "none") -> None: ...


class TestBuiltinTypes:
    async def test_int(self) -> None:
        assert await run(h_int, "42") == [42]
        assert await run(h_int, "-7") == [-7]
        assert await run(h_int, "+3") == [3]

    @pytest.mark.parametrize("bad", ["x", "1.5", "", "1e3", "٣", "9" * 41, "0x10", "1_000"])
    async def test_int_rejects(self, bad: str) -> None:
        with pytest.raises(UsageError) as info:
            await run(h_int, f'"{bad}"')
        assert info.value.argument == "n"
        assert bad not in str(info.value) or bad == ""

    async def test_float(self) -> None:
        assert await run(h_float, "1.5") == [1.5]
        assert await run(h_float, ".5") == [0.5]
        assert await run(h_float, "2e3") == [2000.0]
        assert await run(h_float, "-3.") == [-3.0]

    @pytest.mark.parametrize("bad", ["nan", "inf", "-inf", "1e999", "abc", "1,5", "0x1p3"])
    async def test_float_rejects(self, bad: str) -> None:
        with pytest.raises(UsageError):
            await run(h_float, bad)

    @pytest.mark.parametrize(
        ("text", "expected"),
        [("true", True), ("YES", True), ("on", True), ("1", True), ("no", False), ("Off", False)],
    )
    async def test_bool(self, text: str, expected: bool) -> None:
        assert await run(h_bool, text) == [expected]

    async def test_bool_rejects(self) -> None:
        with pytest.raises(UsageError):
            await run(h_bool, "maybe")

    async def test_unannotated_is_text(self) -> None:
        assert await run(h_str, "a b") == ["a", "b"]

    async def test_enum_by_name_or_value_case_insensitive(self) -> None:
        assert await run(h_enum, "red") == [Color.RED]
        assert await run(h_enum, "G") == [Color.GREEN]
        with pytest.raises(UsageError, match="one of"):
            await run(h_enum, "blue")

    async def test_literal(self) -> None:
        assert await run(h_lit, "FAST") == ["fast"]
        assert await run(h_lit, "3") == [3]
        with pytest.raises(UsageError):
            await run(h_lit, "medium")


class TestStructure:
    async def test_optional_with_default(self) -> None:
        assert await run(h_opt, "") == []
        assert await run(h_opt, "bob") == ["bob"]

    async def test_optional_without_default_is_required(self) -> None:
        with pytest.raises(UsageError, match="Missing argument 'who'"):
            await run(h_opt_required, "")

    async def test_defaults_are_left_to_the_handler(self) -> None:
        assert await run(h_defaults, "1") == [1]
        assert await run(h_defaults, "1 2") == [1, 2]
        assert await run(h_defaults, "1 2 x") == [1, 2, "x"]

    async def test_missing_required(self) -> None:
        with pytest.raises(UsageError) as info:
            await run(h_defaults, "")
        assert info.value.argument == "a"

    async def test_too_many(self) -> None:
        with pytest.raises(UsageError, match="Too many"):
            await run(h_defaults, "1 2 x y")

    async def test_varargs(self) -> None:
        assert await run(h_var, "a") == ["a"]
        assert await run(h_var, "a 1 2 3") == ["a", 1, 2, 3]
        with pytest.raises(UsageError):
            await run(h_var, "a 1 x")

    async def test_rest_keeps_raw_spacing(self) -> None:
        assert await run(h_rest, 'bob  hello   "big" world') == ["bob", 'hello   "big" world']

    async def test_rest_missing(self) -> None:
        with pytest.raises(UsageError, match="'text'"):
            await run(h_rest, "bob")

    async def test_rest_default(self) -> None:
        assert await run(h_rest_default, "") == []
        assert await run(h_rest_default, "a  b") == ["a  b"]

    async def test_usage_fragments(self) -> None:
        params = build_params(h_defaults)
        assert [p.usage() for p in params] == ["<a>", "[b]", "[c]"]
        assert [p.usage() for p in build_params(h_var)] == ["<first>", "[rest...]"]
        assert [p.usage() for p in build_params(h_rest)] == ["<who>", "<text...>"]
        assert [p.usage() for p in build_params(h_rest_default)] == ["[text...]"]
        assert build_params(h_defaults)[1].default == 5
        assert build_params(h_int)[0].default is MISSING


def _upper(ctx: Any, token: str) -> str:
    return token.upper()


_SEEN: list[Any] = []


async def _lookup(ctx: Any, token: str) -> int:
    _SEEN.append(ctx)
    return len(token)


def _bad_value(ctx: Any, token: str) -> int:
    raise ValueError(token)


def _bad_usage(ctx: Any, token: str) -> int:
    raise UsageError("custom", argument="n")


def _boom(ctx: Any, token: str) -> int:
    raise RuntimeError("bug")


async def h_upper(ctx: Any, name: Annotated[str, Converter(_upper, "name")]) -> None: ...
async def h_lookup(ctx: Any, n: Annotated[int, Converter(_lookup)]) -> None: ...
async def h_bad_value(ctx: Any, n: Annotated[int, Converter(_bad_value)]) -> None: ...
async def h_bad_usage(ctx: Any, n: Annotated[int, Converter(_bad_usage)]) -> None: ...
async def h_boom(ctx: Any, n: Annotated[int, Converter(_boom)]) -> None: ...


class TestCustomConverters:
    """Converters are referenced from annotations, so (with ``from __future__ import annotations``)
    they must be module-level names - exactly like any other type used in an annotation."""

    async def test_sync_converter(self) -> None:
        assert await run(h_upper, "ana") == ["ANA"]

    async def test_async_converter_gets_context(self) -> None:
        _SEEN.clear()
        assert await run(h_lookup, "abcd", ctx="CTX") == [4]
        assert _SEEN == ["CTX"]

    async def test_value_error_becomes_usage_error(self) -> None:
        with pytest.raises(UsageError) as info:
            await run(h_bad_value, "secret")
        assert "secret" not in str(info.value)

    async def test_usage_error_passes_through(self) -> None:
        with pytest.raises(UsageError, match="custom"):
            await run(h_bad_usage, "x")

    async def test_other_exceptions_are_not_hidden(self) -> None:
        with pytest.raises(RuntimeError):
            await run(h_boom, "x")

    def test_local_converter_gives_a_clear_registration_error(self) -> None:
        def local(ctx: Any, token: str) -> str:
            return token

        async def h(ctx: Any, name: Annotated[str, Converter(local)]) -> None: ...

        with pytest.raises(CommandRegistrationError, match="cannot inspect"):
            build_params(h)


class TestRegistrationErrors:
    def test_no_context_parameter(self) -> None:
        def h() -> None: ...

        with pytest.raises(CommandRegistrationError, match="context"):
            build_params(h)

    def test_keyword_only_rejected(self) -> None:
        async def h(ctx: Any, *, force: bool = False) -> None: ...

        with pytest.raises(CommandRegistrationError, match="keyword-only"):
            build_params(h)

    def test_kwargs_rejected(self) -> None:
        async def h(ctx: Any, **kw: Any) -> None: ...

        with pytest.raises(CommandRegistrationError, match="kwargs"):
            build_params(h)

    def test_unsupported_annotation(self) -> None:
        async def h(ctx: Any, x: dict[str, int]) -> None: ...

        with pytest.raises(CommandRegistrationError, match="unsupported annotation"):
            build_params(h)

    def test_union_of_two_types_rejected(self) -> None:
        async def h(ctx: Any, x: int | str) -> None: ...

        with pytest.raises(CommandRegistrationError, match=r"only 'X \| None'"):
            build_params(h)

    def test_literal_of_floats_rejected(self) -> None:
        async def h(ctx: Any, x: Literal[1.5]) -> None: ...  # type: ignore[valid-type]

        with pytest.raises(CommandRegistrationError, match="Literal"):
            build_params(h)

    def test_nothing_after_rest(self) -> None:
        async def h(ctx: Any, a: RestText, b: str = "x") -> None: ...

        with pytest.raises(CommandRegistrationError, match="nothing may follow"):
            build_params(h)

    def test_nothing_after_varargs(self) -> None:
        async def h(ctx: Any, *a: str, b: str = "x") -> None: ...

        with pytest.raises(CommandRegistrationError):
            build_params(h)

    def test_rest_must_wrap_str(self) -> None:
        async def h(ctx: Any, a: Annotated[int, Rest()]) -> None: ...

        with pytest.raises(CommandRegistrationError, match="Rest must wrap str"):
            build_params(h)

    def test_unresolvable_forward_reference(self) -> None:
        async def h(ctx: Any, a: DoesNotExist) -> None: ...  # type: ignore[name-defined]  # noqa: F821

        with pytest.raises(CommandRegistrationError, match="cannot inspect"):
            build_params(h)


class TestProperties:
    @given(st.text(max_size=60))
    @settings(max_examples=400, deadline=None)
    async def test_int_conversion_never_raises_other_errors(self, text: str) -> None:
        try:
            [value] = await bind_arguments(build_params(h_int), tokenize(f'"{text}"'), None)
        except UsageError:
            return
        assert isinstance(value, int)

    @given(st.integers(min_value=-(10**17), max_value=10**17))
    @settings(max_examples=200, deadline=None)
    async def test_int_round_trip(self, number: int) -> None:
        assert await run(h_int, str(number)) == [number]

    @given(st.floats(allow_nan=False, allow_infinity=False, width=32))
    @settings(max_examples=200, deadline=None)
    async def test_float_round_trip(self, number: float) -> None:
        text = repr(number)
        if len(text) > 40:
            return
        [value] = await run(h_float, text)
        assert value == number

    @given(st.text(max_size=40))
    @settings(max_examples=200, deadline=None)
    async def test_bool_total(self, text: str) -> None:
        try:
            [value] = await bind_arguments(build_params(h_bool), tokenize(f'"{text}"'), None)
        except UsageError:
            return
        assert isinstance(value, bool)
