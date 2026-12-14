"""SB-04: the LiveKit URL comes from the server's join answer and must be sane before the SDK dials it.

The documented grant looks like ``{"url": "wss://...", "token": "...", "identity": "..."}``. The URL is
trusted only as far as the TLS-protected API origin that delivered it, but a compromised / hostile answer
must not be able to make the bot's host open a plain ``ws://`` socket, a ``file:``/``http:`` URL, a URL
with embedded credentials, or an internal address through the LiveKit client. Only ``wss`` is accepted
(``ws`` needs an explicit, deliberate opt-in for local development), and nothing about the URL or token is
echoed in the error.
"""

from __future__ import annotations

from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

import pytest
from pydantic import SecretStr

from AnarchyBots.live.errors import RtcConnectionError
from AnarchyBots.live.livekit_adapter import LiveKitAdapter
from AnarchyBots.models.live import LiveGrant

TOKEN = "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiJib3QifQ.c2lnbmF0dXJl"  # a made-up JWT-shaped value


class _Room:
    instances: list[_Room] = []  # noqa: RUF012 - test double

    def __init__(self) -> None:
        self.connect_args: tuple[Any, ...] | None = None
        _Room.instances.append(self)

    def on(self, *_a: Any, **_k: Any) -> None: ...

    async def connect(self, url: str, token: str, options: Any) -> None:
        self.connect_args = (url, token, options)

    async def disconnect(self) -> None: ...


def _rtc() -> Any:
    _Room.instances = []

    def room_options(**kw: Any) -> SimpleNamespace:
        return SimpleNamespace(kwargs=kw)

    return SimpleNamespace(Room=_Room, RoomOptions=room_options)


def _grant(url: str) -> LiveGrant:
    return LiveGrant(
        url=url, token=SecretStr(TOKEN), identity="bot:x:1", received_at=datetime.now(UTC)
    )


BAD_URLS = [
    "ws://livekit.example.test/room",  # plaintext
    "http://livekit.example.test",
    "https://livekit.example.test",
    "file:///etc/passwd",
    "ftp://livekit.example.test",
    "javascript:alert(1)",
    "wss://user:pass@livekit.example.test/room",  # embedded credentials
    "wss://:pass@livekit.example.test",
    "wss:///no-host",
    "wss://",
    "livekit.example.test",  # no scheme
    "",
    "wss://livekit.example.test/\r\nX: y",
    "wss://livekit.example.test/ room",
    "wss://livekit.example.test/\x00",
    "wss://" + "a" * 3000 + ".example.test",
]


@pytest.mark.parametrize("url", BAD_URLS, ids=lambda u: repr(u)[:40])
async def test_unsafe_grant_urls_are_refused_before_dialling(url: str) -> None:
    rtc = _rtc()
    adapter = LiveKitAdapter(rtc_module=rtc)
    with pytest.raises(RtcConnectionError) as info:
        await adapter.connect(_grant(url))
    assert _Room.instances == [] or _Room.instances[0].connect_args is None
    text = f"{info.value!s} {info.value!r}"
    assert TOKEN not in text
    assert "pass" not in text  # embedded credentials are never echoed


@pytest.mark.parametrize(
    "url",
    ["wss://livekit.example.test", "wss://lk.example.test:7443/path?x=1", "WSS://LK.EXAMPLE.TEST"],
)
async def test_normal_wss_urls_still_connect(url: str) -> None:
    rtc = _rtc()
    adapter = LiveKitAdapter(rtc_module=rtc)
    await adapter.connect(_grant(url))
    assert _Room.instances[0].connect_args is not None
    assert adapter.connected


async def test_plain_ws_needs_an_explicit_opt_in() -> None:
    rtc = _rtc()
    with pytest.raises(RtcConnectionError):
        await LiveKitAdapter(rtc_module=rtc).connect(_grant("ws://localhost:7880"))
    adapter = LiveKitAdapter(rtc_module=_rtc(), allow_insecure_ws=True)
    await adapter.connect(_grant("ws://localhost:7880"))
    assert adapter.connected
