"""UTC time helpers, bounded JSON, optional-dependency helper and lazy ``utils`` exports."""

from __future__ import annotations

import contextlib
import json
import subprocess
import sys
from datetime import UTC, datetime, timedelta, timezone

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

import AnarchyBots.utils as utils
from AnarchyBots.exceptions import MissingDependencyError, ProtocolError, ValidationError
from AnarchyBots.utils.json import dumps_compact, loads_limited
from AnarchyBots.utils.optional import require
from AnarchyBots.utils.time import parse_utc, to_wire, utcnow


# --------------------------------------------------------------------------- time
def test_utcnow_is_aware_utc() -> None:
    now = utcnow()
    assert now.tzinfo is not None
    assert now.utcoffset() == timedelta(0)
    assert abs((datetime.now(UTC) - now).total_seconds()) < 5


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("2026-11-11T12:00:00.123Z", datetime(2026, 11, 11, 12, 0, 0, 123000, tzinfo=UTC)),
        ("2026-11-11T12:00:00Z", datetime(2026, 11, 11, 12, 0, 0, tzinfo=UTC)),
        ("2026-11-11T12:00:00.000+00:00", datetime(2026, 11, 11, 12, 0, 0, tzinfo=UTC)),
        ("2026-11-11T14:00:00+02:00", datetime(2026, 11, 11, 12, 0, 0, tzinfo=UTC)),
        ("2026-11-11T12:00:00", datetime(2026, 11, 11, 12, 0, 0, tzinfo=UTC)),
    ],
)
def test_parse_utc(text: str, expected: datetime) -> None:
    parsed = parse_utc(text)
    assert parsed == expected
    assert parsed.utcoffset() == timedelta(0)


@pytest.mark.parametrize(
    "bad", ["", "yesterday", "2026-13-40T00:00:00Z", "12:00", None, 5, b"2026-11-11T12:00:00Z"]
)
def test_parse_utc_rejects_garbage(bad: object) -> None:
    with pytest.raises(ValidationError):
        parse_utc(bad)  # type: ignore[arg-type]


def test_to_wire_format() -> None:
    assert (
        to_wire(datetime(2026, 11, 11, 12, 0, 0, 123456, tzinfo=UTC)) == "2026-11-11T12:00:00.123Z"
    )
    assert to_wire(datetime(2026, 11, 11, 12, 0, 0, tzinfo=UTC)) == "2026-11-11T12:00:00.000Z"
    assert (
        to_wire(datetime(2026, 11, 11, 14, 0, 0, tzinfo=timezone(timedelta(hours=2))))
        == "2026-11-11T12:00:00.000Z"
    )
    naive = datetime(2026, 11, 11, 12, 0, 0)  # noqa: DTZ001 - naive input is the point
    assert to_wire(naive) == "2026-11-11T12:00:00.000Z"  # naive = UTC
    with pytest.raises(ValidationError):
        to_wire("2026-11-11")  # type: ignore[arg-type]


@settings(max_examples=200)
@given(
    st.datetimes(
        min_value=datetime(2000, 1, 1),  # noqa: DTZ001 - hypothesis wants naive bounds
        max_value=datetime(2100, 1, 1),  # noqa: DTZ001
        timezones=st.just(UTC),
    )
)
def test_property_wire_round_trip_to_millisecond(value: datetime) -> None:
    parsed = parse_utc(to_wire(value))
    assert abs((parsed - value).total_seconds()) < 0.001
    assert to_wire(parsed) == to_wire(value)


# --------------------------------------------------------------------------- json
def test_loads_limited_parses_bytes_and_str() -> None:
    assert loads_limited(b'{"a": [1, 2, {"b": null}]}', max_bytes=100) == {"a": [1, 2, {"b": None}]}
    assert loads_limited('{"ñ": "é"}', max_bytes=100) == {"ñ": "é"}
    assert loads_limited(bytearray(b"[1]"), max_bytes=10) == [1]
    assert loads_limited(memoryview(b"3"), max_bytes=10) == 3


def test_loads_limited_enforces_size() -> None:
    assert loads_limited(b"[1]", max_bytes=3) == [1]
    with pytest.raises(ProtocolError, match="limit"):
        loads_limited(b"[1,1]", max_bytes=4)
    with pytest.raises(ProtocolError):
        loads_limited("é" * 10, max_bytes=15)  # 20 bytes in UTF-8


@pytest.mark.parametrize(
    "bad",
    [
        b"",
        b"{",
        b"nope",
        b"{'a':1}",
        b'{"a":1}}',
        b"\xff\xfe",
        b"NaN",
        b"Infinity",
        b"-Infinity",
        b'{"a": NaN}',
    ],
)
def test_loads_limited_rejects_invalid_or_non_finite(bad: bytes) -> None:
    with pytest.raises(ProtocolError):
        loads_limited(bad, max_bytes=1000)


def test_loads_limited_enforces_depth_without_recursing() -> None:
    ok = "[" * 64 + "]" * 64
    assert loads_limited(ok, max_bytes=10_000, max_depth=64)
    with pytest.raises(ProtocolError, match="deeper"):
        loads_limited("[" * 65 + "]" * 65, max_bytes=10_000, max_depth=64)
    with pytest.raises(ProtocolError, match="deeper"):
        loads_limited('{"a":' * 70 + "1" + "}" * 70, max_bytes=10_000, max_depth=64)


def test_loads_limited_survives_pathological_nesting() -> None:
    with pytest.raises(ProtocolError):
        loads_limited("[" * 200_000 + "]" * 200_000, max_bytes=1_000_000, max_depth=64)


def test_loads_limited_wide_documents_skip_the_depth_walk() -> None:
    wide = json.dumps([{"i": i, "v": [i]} for i in range(200)])
    assert len(loads_limited(wide, max_bytes=1_000_000, max_depth=8)) == 200


def test_loads_limited_errors_never_echo_the_payload() -> None:
    with pytest.raises(ProtocolError) as info:
        loads_limited(b'{"token": "anb_test_secretsecret", ', max_bytes=1000)
    assert "anb_test" not in str(info.value)


def test_dumps_compact() -> None:
    assert (
        dumps_compact({"a": 1, "b": [True, None], "c": "é"})
        == '{"a":1,"b":[true,null],"c":"é"}'.encode()
    )
    assert dumps_compact("x") == b'"x"'


@pytest.mark.parametrize("bad", [float("nan"), float("inf"), object(), {1, 2}, b"bytes"])
def test_dumps_compact_rejects_non_json(bad: object) -> None:
    with pytest.raises(ValidationError):
        dumps_compact({"k": bad})


JSON_VALUES = st.recursive(
    st.none()
    | st.booleans()
    | st.integers(min_value=-(2**53), max_value=2**53)
    | st.floats(allow_nan=False, allow_infinity=False)
    | st.text(max_size=20),
    lambda c: st.lists(c, max_size=4) | st.dictionaries(st.text(max_size=8), c, max_size=4),
    max_leaves=20,
)


@settings(max_examples=200, deadline=None)
@given(JSON_VALUES)
def test_property_dumps_loads_round_trip(value: object) -> None:
    assert loads_limited(dumps_compact(value), max_bytes=1_000_000) == value


@settings(max_examples=300, deadline=None)
@given(st.binary(max_size=200))
def test_property_arbitrary_bytes_only_ever_raise_protocol_error(data: bytes) -> None:
    with contextlib.suppress(ProtocolError):
        loads_limited(data, max_bytes=1000)


# --------------------------------------------------------------------------- optional
def test_require_returns_installed_modules() -> None:
    assert require("json", extra="none") is json
    assert require("os.path", extra="none").__name__ in {"posixpath", "ntpath"}


def test_require_raises_actionable_error_for_missing_module() -> None:
    with pytest.raises(MissingDependencyError) as info:
        require("definitely_not_installed_pkg.sub", extra="redis", package="redis-py")
    err = info.value
    assert err.extra == "redis"
    assert err.package == "redis-py"
    assert 'pip install "AnarchyBots[redis]"' in str(err)
    assert isinstance(err.__cause__, ImportError)


def test_require_defaults_package_to_the_top_level_module() -> None:
    with pytest.raises(MissingDependencyError) as info:
        require("nonexistent_zz.sub", extra="media")
    assert info.value.package == "nonexistent_zz"


# --------------------------------------------------------------------------- lazy utils exports
def test_lazy_exports_resolve_and_are_cached() -> None:
    for name in utils.__all__:
        assert getattr(utils, name) is not None
    assert utils.UNSET is utils.UNSET
    assert "redact_text" in dir(utils)


def test_all_matches_the_lazy_export_table() -> None:
    assert set(utils.__all__) == set(utils._EXPORTS)


def test_unknown_lazy_export_raises_attribute_error() -> None:
    with pytest.raises(AttributeError, match="no attribute"):
        _ = utils.does_not_exist  # type: ignore[attr-defined]


def _run_python(code: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(  # noqa: S603 - fixed argv, no untrusted input
        [sys.executable, "-I", "-c", code], capture_output=True, text=True, check=False
    )


def test_importing_exceptions_first_has_no_import_cycle() -> None:
    code = (
        "import AnarchyBots.exceptions, AnarchyBots.utils.ids, AnarchyBots.utils.time, "
        "AnarchyBots.utils.json; print('ok')"
    )
    out = _run_python(code)
    assert out.returncode == 0, out.stderr
    assert out.stdout.strip() == "ok"


@pytest.mark.parametrize(
    "first",
    [
        "AnarchyBots.utils.ids",
        "AnarchyBots.utils.json",
        "AnarchyBots.utils.time",
        "AnarchyBots.utils.optional",
        "AnarchyBots.utils",
    ],
)
def test_any_utils_module_can_be_imported_first(first: str) -> None:
    out = _run_python(f"import {first}; import AnarchyBots.exceptions")
    assert out.returncode == 0, out.stderr
