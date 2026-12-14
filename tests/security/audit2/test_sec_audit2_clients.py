"""Client-level adversarial tests (SB-02, plus controls that were verified and must stay true).

* SB-02: ``copy.copy`` of a client used to succeed and returned a second "instance" that silently shared
  the connection pool, credentials and rate-limit state. Copying and pickling are now refused.
* Verified controls: hostile ids never reach the network; ``MediaUrlGuard`` guards **every** image path;
  repr/str never contain the token; closed clients raise ``ClosedClientError`` on every namespace.
"""

from __future__ import annotations

import copy
import pickle
from pathlib import Path
from typing import Any

import httpx
import pytest

from AnarchyBots import AnarchyClient, AsyncAnarchyClient
from AnarchyBots.config import ClientConfig, RateLimitConfig
from AnarchyBots.exceptions import AnarchyError, ClosedClientError
from AnarchyBots.models import Embed, MediaUpload

TOKEN = "anb_test_a1b2c3d4e5f60718293a4b5c6d7e8f90"
PNG = (Path(__file__).parents[2] / "fixtures" / "images" / "tiny.png").read_bytes()
MEDIA_URL = "https://cdn.example.test/media/Qx7b2r1-640-480v2_00.webp"
EXTERNAL = "https://evil.example.test/tracker.png"

_MESSAGE = {
    "messageId": "90211",
    "threadId": "48213",
    "uid": "b0715e2c-8a3f-4c6d-9e1b-2a3c4d5e6f70",
    "type": 0,
    "content": "x",
    "createdTime": "2026-11-11T12:00:00.000Z",
    "mediaValue": None,
    "mediaType": 0,
    "extensions": {"bot": {"id": "6f1c2b9e-3d4a-4e5f-8a7b-1c2d3e4f5a6b", "buttons": []}},
}


_CHAT_MESSAGE = {
    "messageId": "90210",
    "content": "!play lofi",
    "createdTime": "2026-11-11T12:00:00.000Z",
    "mentions": [],
    "author": {
        "uid": "0a1b2c3d-4e5f-4a6b-8c7d-9e0f1a2b3c4d",
        "nickname": "Ana",
        "role": 101,
        "level": 7,
    },
    "own": False,
}


class _Recorder:
    def __init__(self) -> None:
        self.requests: list[httpx.Request] = []

    def handle(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        body: dict[str, Any] = {"anarchy:statuscode": 0}
        if request.url.path.endswith("/media"):
            body["media"] = {"url": MEDIA_URL}
        elif request.method == "GET":
            body["message"] = _CHAT_MESSAGE
        else:
            body["message"] = _MESSAGE
        return httpx.Response(200, json=body)


_CONFIG = ClientConfig(rate_limit=RateLimitConfig(enabled=False))


@pytest.fixture(params=["async", "sync"])
def flavor(request: pytest.FixtureRequest) -> str:
    return str(request.param)


class _Api:
    """Uniform awaitable access to both flavours."""

    def __init__(self, flavor: str) -> None:
        self.flavor = flavor
        self.rec = _Recorder()
        transport = httpx.MockTransport(self.rec.handle)
        self.client: Any = (
            AsyncAnarchyClient(TOKEN, config=_CONFIG, httpx_transport=transport)
            if flavor == "async"
            else AnarchyClient(TOKEN, config=_CONFIG, httpx_transport=transport)
        )

    async def call(self, dotted: str, *args: Any, **kwargs: Any) -> Any:
        target: Any = self.client
        for part in dotted.split("."):
            target = getattr(target, part)
        result = target(*args, **kwargs)
        if self.flavor == "async":
            return await result
        return result

    async def close(self) -> None:
        if self.flavor == "async":
            await self.client.aclose()
        else:
            self.client.close()


@pytest.fixture
async def api(flavor: str) -> Any:
    instance = _Api(flavor)
    try:
        yield instance
    finally:
        await instance.close()


# --------------------------------------------------------------------------- SB-02: copy / pickle
def test_clients_refuse_copy_deepcopy_and_pickle(flavor: str) -> None:
    transport = httpx.MockTransport(lambda r: httpx.Response(200, json={}))
    client: Any = (
        AsyncAnarchyClient(TOKEN, config=_CONFIG, httpx_transport=transport)
        if flavor == "async"
        else AnarchyClient(TOKEN, config=_CONFIG, httpx_transport=transport)
    )
    for attempt in (copy.copy, copy.deepcopy, pickle.dumps):
        with pytest.raises(TypeError, match="cannot be copied or pickled") as info:
            attempt(client)
        assert TOKEN not in str(info.value)


def test_client_repr_and_str_never_contain_the_token(flavor: str) -> None:
    transport = httpx.MockTransport(lambda r: httpx.Response(200, json={}))
    client: Any = (
        AsyncAnarchyClient(TOKEN, config=_CONFIG, httpx_transport=transport)
        if flavor == "async"
        else AnarchyClient(TOKEN, config=_CONFIG, httpx_transport=transport)
    )
    for text in (repr(client), str(client), f"{client!r}", f"{client}"):
        assert TOKEN not in text
        assert "anb_" not in text


# --------------------------------------------------------------------------- hostile ids
HOSTILE_IDS = [
    "../../me",
    "1/../2",
    "%2e%2e",
    "%2E%2E%2F",
    "1\r\nX-Injected: 1",
    "1\n",
    " 1",
    "1 ",
    "\N{ARABIC-INDIC DIGIT THREE}",  # a Unicode digit: str.isdigit() is True, it is NOT an ASCII id
    "",
    "1?x=1",
    "1#frag",
    "1;2",
    "1\\2",
    "9" * 40,
    "-1",
    "+1",
    "1.5",
    "0x10",
    True,
    1.5,
    None,
    b"1",
]


@pytest.mark.parametrize("bad", HOSTILE_IDS, ids=repr)
async def test_hostile_ids_never_reach_the_network(api: Any, bad: Any) -> None:
    calls = [
        ("messages.get", (bad, "5")),
        ("messages.get", ("1", bad)),
        ("messages.delete", ("1", bad)),
        ("messages.edit", (bad, "5"), {"content": "x"}),
        ("messages.send", (bad, "hello")),
        ("messages.remove_buttons", ("1", bad)),
        ("threads.get", (bad,)),
        ("live.join", (bad,)),
        ("live.leave", (bad,)),
    ]
    for entry in calls:
        name, args = entry[0], entry[1]
        kwargs = entry[2] if len(entry) > 2 else {}  # type: ignore[misc]
        with pytest.raises((AnarchyError, TypeError, ValueError)):
            await api.call(name, *args, **kwargs)
    assert api.rec.requests == []


async def test_valid_ids_become_exactly_one_percent_encoded_segment(api: Any) -> None:
    await api.call("messages.get", 48213, "90210")  # ints are accepted and become digit strings
    request = api.rec.requests[0]
    assert request.url.path == "/bot-api/v1/threads/48213/messages/90210"
    assert request.url.query == b""
    assert request.headers["authorization"] == f"Bot {TOKEN}"
    assert TOKEN not in str(request.url)


# --------------------------------------------------------------------------- media URL guard
async def test_untrusted_urls_are_refused_on_every_image_path(api: Any) -> None:
    attempts = [
        ("messages.send", ("1",), {"image": EXTERNAL}),
        ("messages.send", ("1",), {"image": MediaUpload(url=EXTERNAL)}),
        ("messages.send", ("1", "hi"), {"embed": Embed(title="t", image=EXTERNAL)}),
        ("messages.send_embed", ("1", Embed(title="t", image=EXTERNAL)), {}),
        ("messages.send_photo", ("1", EXTERNAL), {}),
        ("messages.send_photo", ("1", MediaUpload(url=EXTERNAL)), {}),
        ("send_message", ("1",), {"image": EXTERNAL}),
    ]
    for name, args, kwargs in attempts:
        with pytest.raises(AnarchyError):
            await api.call(name, *args, **kwargs)
    assert api.rec.requests == [], "an untrusted image URL must never leave the process"


async def test_only_urls_returned_by_the_upload_are_sendable(api: Any) -> None:
    upload = await api.call("media.upload", PNG)
    assert upload.url == MEDIA_URL
    await api.call("messages.send", "1", image=upload.url)
    await api.call("messages.send_embed", "1", Embed(title="t", image=upload.url))
    sent = [r for r in api.rec.requests if r.url.path.endswith("/messages")]
    assert len(sent) == 2
    # an explicit, deliberate opt-in is the only other way
    api.client.media.trust_url(EXTERNAL)
    await api.call("messages.send", "1", image=EXTERNAL)


# --------------------------------------------------------------------------- closed client
async def test_every_namespace_raises_closed_client_error_after_close(flavor: str) -> None:
    api = _Api(flavor)
    await api.close()
    calls = [
        ("me", ()),
        ("capabilities", ()),
        ("messages.send", ("1", "hi")),
        ("messages.get", ("1", "2")),
        ("messages.edit", ("1", "2")),
        ("messages.delete", ("1", "2")),
        ("threads.get", ("1",)),
        ("threads.list", ()),
        ("media.upload", (PNG,)),
        ("profile.get", ()),
        ("profile.set_status", ("x",)),
        ("events.poll", ()),
        ("events.test", ()),
        ("webhooks.failures", ()),
        ("live.list_rooms", ()),
        ("live.join", ("1",)),
    ]
    for name, args in calls:
        kwargs = {"content": "x"} if name == "messages.edit" else {}
        with pytest.raises(ClosedClientError):
            await api.call(name, *args, **kwargs)
    assert api.rec.requests == []
    await api.close()  # closing twice is fine
