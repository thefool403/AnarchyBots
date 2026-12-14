"""SA-04 / SA-05 / SA-06 / SA-07: file permissions, secret repr hardening, hostile event keys, O_NOFOLLOW."""

from __future__ import annotations

import os
import stat
import sys
from typing import TYPE_CHECKING, Any

import httpx
import pytest

from AnarchyBots.auth import SecretToken, authorization_header
from AnarchyBots.events import parse_event
from AnarchyBots.events.types import UnknownEvent
from AnarchyBots.media.source import read_media_source
from AnarchyBots.storage.sqlite import SqliteStorage

if TYPE_CHECKING:
    from pathlib import Path

TOKEN = "anb_test_0123456789abcdef0123456789abcdef"
PNG_1X1 = bytes.fromhex(
    "89504e470d0a1a0a0000000d49484452000000010000000108060000001f15c489"
    "0000000d49444154789c6360f8ffff3f0005fe02fea7d6bd2d0000000049454e44ae426082"
)


# --------------------------------------------------------------------------- SA-04 sqlite permissions
@pytest.mark.security
def test_sqlite_file_is_created_owner_only(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The database can hold queued webhook events (chat text): it must be created with mode 0600."""
    calls: list[tuple[str, int, int]] = []
    real_open = os.open

    def spy(path: Any, flags: int, mode: int = 0o777, **kw: Any) -> int:
        calls.append((str(path), flags, mode))
        return real_open(path, flags, mode, **kw)

    monkeypatch.setattr(os, "open", spy)
    db = tmp_path / "state" / "bot.sqlite3"
    storage = SqliteStorage(db, namespace="anarchy")
    try:
        created = [c for c in calls if c[0] == str(db)]
        assert created, "the database file must be pre-created explicitly with a restrictive mode"
        assert created[0][2] == 0o600
        assert created[0][1] & os.O_CREAT
    finally:
        storage.close()


@pytest.mark.security
@pytest.mark.skipif(sys.platform == "win32", reason="POSIX permission bits")
def test_sqlite_file_mode_on_disk_is_0600(tmp_path: Path) -> None:
    db = tmp_path / "private" / "bot.sqlite3"
    storage = SqliteStorage(db, namespace="anarchy")
    try:
        assert stat.S_IMODE(db.stat().st_mode) == 0o600
        assert stat.S_IMODE(db.parent.stat().st_mode) == 0o700
    finally:
        storage.close()


@pytest.mark.security
def test_existing_database_file_is_not_touched(tmp_path: Path) -> None:
    db = tmp_path / "bot.sqlite3"
    first = SqliteStorage(db, namespace="anarchy")
    first.cursors.set_sync("bot-1", "17")
    first.close()
    second = SqliteStorage(db, namespace="anarchy")
    try:
        assert second.cursors.get_sync("bot-1") == "17"
    finally:
        second.close()


# --------------------------------------------------------------------------- SA-05 header repr hardening
@pytest.mark.security
def test_authorization_header_repr_never_shows_the_token() -> None:
    header = authorization_header(TOKEN)
    assert header == f"Bot {TOKEN}"  # still a normal, comparable str
    assert isinstance(header, str)
    assert TOKEN not in repr(header)
    assert TOKEN not in repr({"Authorization": header})
    assert TOKEN not in f"{header!r}"
    assert TOKEN not in repr([header])


@pytest.mark.security
def test_revealed_token_repr_is_masked_but_usable() -> None:
    raw = SecretToken(TOKEN).reveal()
    assert raw == TOKEN
    assert TOKEN not in repr(raw)
    assert TOKEN not in repr((raw,))
    assert raw.encode("ascii") == TOKEN.encode("ascii")
    assert SecretToken(raw) == SecretToken(TOKEN)
    assert hash(raw) == hash(TOKEN)


@pytest.mark.security
def test_masked_header_still_reaches_the_wire_intact() -> None:
    header = authorization_header(TOKEN)
    request = httpx.Request(
        "GET", "https://api.anarchyapps.org/bot-api/v1/me", headers={"Authorization": header}
    )
    assert request.headers["authorization"] == f"Bot {TOKEN}"


@pytest.mark.security
def test_traceback_locals_do_not_expose_the_header() -> None:
    """A locals-capturing formatter (rich, ``TracebackException(capture_locals=True)``) uses ``repr``."""
    import traceback

    def boom() -> None:
        headers = {"Authorization": authorization_header(TOKEN)}
        raise RuntimeError(len(headers))

    try:
        boom()
    except RuntimeError as exc:
        text = "".join(
            traceback.TracebackException.from_exception(exc, capture_locals=True).format()
        )
    assert TOKEN not in text


# --------------------------------------------------------------------------- SA-06 hostile event keys
@pytest.mark.security
@pytest.mark.parametrize(
    "payload",
    [
        {"type": "ping", 1: 2},
        {"type": "future.thing", None: "x", "eventId": "e"},
        {"type": "message", ("a", "b"): 1},
        {"type": "message", b"bytes-key": 1, "eventId": "e", "botId": "b"},
    ],
)
def test_parse_event_survives_non_string_keys(payload: dict[Any, Any]) -> None:
    event = parse_event(payload)
    assert isinstance(event, UnknownEvent)
    assert all(isinstance(key, str) for key in event.payload)


# --------------------------------------------------------------------------- SA-07 O_NOFOLLOW
@pytest.mark.security
def test_media_files_are_opened_without_following_a_final_symlink(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    if not hasattr(os, "O_NOFOLLOW"):
        pytest.skip("O_NOFOLLOW is POSIX only")
    flags_seen: list[int] = []
    real_open = os.open

    def spy(path: Any, flags: int, *a: Any, **kw: Any) -> int:
        flags_seen.append(flags)
        return real_open(path, flags, *a, **kw)

    monkeypatch.setattr(os, "open", spy)
    image = tmp_path / "pixel.png"
    image.write_bytes(PNG_1X1)
    read_media_source(image)
    assert flags_seen
    assert all(flag & os.O_NOFOLLOW for flag in flags_seen)
