"""Header and envelope parsing helpers, httpx error classification."""

from __future__ import annotations

import math
import socket
import ssl

import httpx
import pytest
from hypothesis import given
from hypothesis import strategies as st

from AnarchyBots.transport.errors import classify_exception
from AnarchyBots.transport.parsing import is_json_content_type, parse_retry_after, split_envelope


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("2", 2.0),
        ("0", 0.0),
        (" 30 ", 30.0),
        ("1.5", 1.5),
        ("86400", 86400.0),
        (None, None),
        ("", None),
        ("   ", None),
        ("-5", None),
        ("abc", None),
        ("nan", None),
        ("inf", None),
        ("1e3", None),
        ("2 seconds", None),
        ("Wed, 21 Oct 2015 07:28:00 GMT", 0.0),  # in the past relative to default now -> 0
    ],
)
def test_parse_retry_after_table(value, expected):
    result = parse_retry_after(value, now=1_800_000_000.0)
    assert result == expected


def test_parse_retry_after_http_date():
    # Wed, 21 Oct 2015 07:28:00 GMT == 1445412480
    assert parse_retry_after("Wed, 21 Oct 2015 07:28:30 GMT", now=1_445_412_480.0) == pytest.approx(
        30.0
    )
    assert parse_retry_after(
        "Wed, 21 Oct 2015 07:28:00 -0000", now=1_445_412_450.0
    ) == pytest.approx(30.0)
    assert parse_retry_after("not a date at all", now=0.0) is None


@given(st.text(max_size=40))
def test_parse_retry_after_is_always_none_or_finite_non_negative(text):
    result = parse_retry_after(text, now=1_800_000_000.0)
    assert result is None or (math.isfinite(result) and result >= 0)


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("application/json", True),
        ("application/json; charset=utf-8", True),
        ("Application/JSON", True),
        ("application/problem+json", True),
        ("application/vnd.api+json; charset=utf-8", True),
        ("text/plain", False),
        ("text/html; charset=utf-8", False),
        ("application/jsonp", False),
        ("application/x-json", False),
        ("", False),
        (None, False),
    ],
)
def test_is_json_content_type(value, expected):
    assert is_json_content_type(value) is expected


def test_split_envelope_removes_every_anarchy_key_and_keeps_the_rest():
    obj = {
        "anarchy:statuscode": 0,
        "anarchy:timestamp": "t",
        "anarchy:duration": "4",
        "anarchy:future": "x",
        "bot": {"name": "x"},
        "cursor": "17",
    }
    data, code, ts, dur = split_envelope(obj)
    assert data == {"bot": {"name": "x"}, "cursor": "17"}
    assert (code, ts, dur) == (0, "t", "4")
    assert obj["anarchy:future"] == "x"  # the original is untouched


@pytest.mark.parametrize("code", [True, False, "0", 1.5, None])
def test_split_envelope_rejects_non_integer_statuscodes(code):
    _, statuscode, _, _ = split_envelope({"anarchy:statuscode": code})
    assert statuscode is None


def test_split_envelope_coerces_odd_timestamp_types_to_str():
    _, _, ts, dur = split_envelope({"anarchy:timestamp": 5, "anarchy:duration": 4})
    assert (ts, dur) == ("5", "4")


# ----------------------------------------------------------------- classification
def chained(outer, inner):
    outer.__cause__ = inner
    return outer


@pytest.mark.parametrize(
    ("exc", "kind", "reason", "sent", "tls", "phase"),
    [
        (httpx.ConnectTimeout("t"), "timeout", "connect_timeout", False, False, "connect"),
        (httpx.PoolTimeout("t"), "timeout", "pool", False, False, "pool"),
        (httpx.ReadTimeout("t"), "timeout", "read_timeout", True, False, "read"),
        (httpx.WriteTimeout("t"), "timeout", "write_timeout", True, False, "write"),
        (httpx.ProxyError("p"), "network", "proxy", False, False, None),
        (httpx.ConnectError("c"), "network", "connect", False, False, None),
        (
            chained(httpx.ConnectError("c"), socket.gaierror(1, "x")),
            "network",
            "dns",
            False,
            False,
            None,
        ),
        (
            chained(httpx.ConnectError("c"), ConnectionRefusedError()),
            "network",
            "connection_refused",
            False,
            False,
            None,
        ),
        (
            chained(httpx.ConnectError("c"), ssl.SSLCertVerificationError("bad")),
            "network",
            "tls",
            False,
            True,
            None,
        ),
        (
            chained(httpx.ConnectError("c"), ssl.SSLError("handshake")),
            "network",
            "tls",
            False,
            True,
            None,
        ),
        (httpx.ReadError("r"), "network", "read_error", True, False, None),
        (httpx.WriteError("w"), "network", "write_error", True, False, None),
        (httpx.RemoteProtocolError("r"), "network", "connection_reset", True, False, None),
        (httpx.CloseError("c"), "network", "close_error", True, False, None),
        (httpx.LocalProtocolError("l"), "protocol", "local_protocol", False, False, None),
        (httpx.UnsupportedProtocol("u"), "protocol", "local_protocol", False, False, None),
        (httpx.DecodingError("d"), "protocol", "decode", True, False, None),
        (httpx.TooManyRedirects("m"), "protocol", "redirect", True, False, None),
        (httpx.StreamConsumed(), "protocol", "stream", True, False, None),
        (ConnectionRefusedError(), "network", "connection_refused", False, False, None),
        (ConnectionResetError(), "network", "os_error", True, False, None),
        (TimeoutError(), "timeout", "timeout", True, False, "read"),
        (ssl.SSLError("raw"), "network", "tls", False, True, None),
        (ValueError("not an http problem"), "protocol", "unexpected", True, False, None),
    ],
)
def test_classify_exception(exc, kind, reason, sent, tls, phase):
    failure = classify_exception(exc)
    assert failure.kind == kind
    assert failure.reason == reason
    assert failure.request_sent is sent
    assert failure.tls is tls
    assert failure.phase == phase
    assert failure.summary


def test_classify_unknown_timeout_subclass_assumes_the_worst():
    class Weird(httpx.TimeoutException):
        pass

    failure = classify_exception(Weird("w"))
    assert failure.kind == "timeout"
    assert failure.request_sent is True


def test_classify_generic_network_error_and_http_error():
    assert classify_exception(httpx.NetworkError("n")).reason == "network_error"
    assert classify_exception(httpx.HTTPError("h")).reason == "http_error"


def test_classification_walks_a_bounded_exception_chain():
    a = ValueError("a")
    b = ValueError("b")
    a.__cause__ = b
    b.__cause__ = a  # a cycle must not hang the classifier
    assert classify_exception(chained(httpx.ConnectError("c"), a)).reason == "connect"
