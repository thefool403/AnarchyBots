"""Header normalisation and the streaming body-size guards."""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest

from AnarchyBots.exceptions import WebhookVerificationError
from AnarchyBots.webhook._body import declared_length, read_limited, read_limited_async
from AnarchyBots.webhook._headers import collect_headers, single_header

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

WANTED = frozenset({"x-a", "x-b"})


# --------------------------------------------------------------------------- headers
def test_collect_from_a_dict_is_case_insensitive() -> None:
    found = collect_headers({"X-A": "1", "x-B": "2", "Other": "3"}, WANTED)
    assert found == {"x-a": ["1"], "x-b": ["2"]}


def test_collect_keeps_every_duplicate_in_order() -> None:
    found = collect_headers([("X-A", "1"), ("x-a", "2"), (b"X-B", b"3")], WANTED)
    assert found == {"x-a": ["1", "2"], "x-b": ["3"]}
    assert single_header(found, "x-a") == ("1", True)
    assert single_header(found, "x-b") == ("3", False)
    assert single_header(found, "x-missing") == (None, False)


def test_bytes_values_decode_as_latin1() -> None:
    assert collect_headers([(b"x-a", b"caf\xe9")], WANTED) == {"x-a": ["café"]}


def test_non_text_and_oversized_values_become_empty_strings() -> None:
    found = collect_headers([("x-a", 7), ("x-b", "y" * 2000)], WANTED)  # type: ignore[list-item]
    assert found == {"x-a": [""], "x-b": [""]}


def test_non_text_names_are_skipped() -> None:
    assert collect_headers([(1, "x"), ("x-a", "ok")], WANTED) == {"x-a": ["ok"]}  # type: ignore[list-item]


def test_starlette_headers_expose_duplicates() -> None:
    from starlette.datastructures import Headers

    raw = Headers(raw=[(b"x-a", b"1"), (b"x-a", b"2"), (b"x-b", b"3")])
    assert collect_headers(raw, WANTED) == {"x-a": ["1", "2"], "x-b": ["3"]}


def test_werkzeug_headers_expose_duplicates() -> None:
    from werkzeug.datastructures import Headers

    headers = Headers([("X-A", "1"), ("x-a", "2")])
    assert collect_headers(list(headers.items()), WANTED) == {"x-a": ["1", "2"]}
    assert collect_headers(headers, WANTED) == {"x-a": ["1", "2"]}


# --------------------------------------------------------------------------- Content-Length
@pytest.mark.parametrize(
    ("headers", "expected"),
    [
        ({"Content-Length": "123"}, 123),
        ({"content-length": "0"}, 0),
        ({}, None),
        ({"Content-Length": "-1"}, None),
        ({"Content-Length": "12.5"}, None),
        ({"Content-Length": " 12"}, None),
        ({"Content-Length": "١٢٣"}, None),
        ({"Content-Length": "9" * 13}, None),
        ({"Content-Length": ""}, None),
        ([("content-length", "5"), ("Content-Length", "6")], None),
    ],
)
def test_declared_length(headers, expected) -> None:  # type: ignore[no-untyped-def]
    assert declared_length(headers) == expected


# --------------------------------------------------------------------------- bounded reads
class _Chunked:
    """A blocking stream that hands out ``chunks`` and counts what was requested."""

    def __init__(self, chunks: list[bytes]) -> None:
        self._chunks = list(chunks)
        self.requested = 0

    def read(self, size: int = -1, /) -> bytes:
        self.requested += size
        return self._chunks.pop(0) if self._chunks else b""


def test_read_limited_returns_everything_within_the_limit() -> None:
    assert read_limited(_Chunked([b"ab", b"cd"]), 4) == b"abcd"
    assert read_limited(_Chunked([]), 4) == b""


def test_read_limited_raises_one_byte_over() -> None:
    with pytest.raises(WebhookVerificationError) as info:
        read_limited(_Chunked([b"abc", b"de"]), 4)
    assert info.value.reason == "body_too_large"


def test_read_limited_never_asks_for_more_than_limit_plus_one() -> None:
    stream = _Chunked([b"x" * 10] * 1000)
    with pytest.raises(WebhookVerificationError):
        read_limited(stream, 20)
    assert stream.requested <= 21 + 65_536  # one chunk request at most beyond the limit


async def _gen(chunks: list[bytes], seen: list[int]) -> AsyncIterator[bytes]:
    for chunk in chunks:
        seen.append(len(chunk))
        yield chunk


async def test_read_limited_async_within_limit() -> None:
    seen: list[int] = []
    assert await read_limited_async(_gen([b"ab", b"cd"], seen), 4) == b"abcd"


async def test_read_limited_async_stops_consuming_once_exceeded() -> None:
    seen: list[int] = []
    with pytest.raises(WebhookVerificationError):
        await read_limited_async(_gen([b"x" * 10] * 10_000, seen), 25)
    assert len(seen) == 3  # 10, 20, 30 > 25 -> stopped; the other 9 997 chunks were never pulled
