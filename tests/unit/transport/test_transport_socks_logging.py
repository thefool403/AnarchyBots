"""``httpcore`` prints SOCKS5 credentials in its DEBUG trace; the SDK scrubs them before any handler sees them."""

from __future__ import annotations

import logging

import pytest

from AnarchyBots.transport._httpx import SocksAuthLogFilter, protect_socks_logging

USER = "proxyuser_7f3a"
PASSWORD = "p4ss) (secret'\"9c1d"


def _record(message: str, *args: object) -> logging.LogRecord:
    return logging.LogRecord("httpcore.socks", logging.DEBUG, __file__, 1, message, args, None)


@pytest.mark.parametrize(
    "message",
    [
        f"setup_socks5_connection.started stream=<S> host='api.test' port=443 auth=({USER!r}, {PASSWORD!r})",
        f"setup_socks5_connection.started host='h' port=1 auth=({USER.encode()!r}, {PASSWORD.encode()!r})",
        f"setup_socks5_connection.started auth=({USER.encode()!r}, {PASSWORD.encode()!r}) trailing=1",
    ],
)
def test_filter_hides_the_credentials_and_keeps_the_rest(message: str) -> None:
    record = _record(message)
    assert SocksAuthLogFilter().filter(record) is True
    text = record.getMessage()
    assert USER not in text
    assert "9c1d" not in text
    assert "auth=(***)" in text
    assert text.startswith("setup_socks5_connection.started")
    if "trailing" in message:
        assert text.endswith("auth=(***) trailing=1")


def test_filter_leaves_other_records_untouched() -> None:
    record = _record("connect_tcp.started host=%r port=%d", "127.0.0.1", 1080)
    SocksAuthLogFilter().filter(record)
    assert record.getMessage() == "connect_tcp.started host='127.0.0.1' port=1080"


def test_protect_is_idempotent_and_acts_on_the_httpcore_socks_logger() -> None:
    logger = logging.getLogger("httpcore.socks")
    protect_socks_logging()
    protect_socks_logging()
    assert sum(isinstance(f, SocksAuthLogFilter) for f in logger.filters) == 1
