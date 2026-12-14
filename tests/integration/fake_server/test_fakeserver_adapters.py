"""The ASGI adapter (in-process and on a real local port)."""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING, Any

import httpx
import pytest

from AnarchyBots.testing.factories import make_png

if TYPE_CHECKING:
    from AnarchyBots.testing import FakeAnarchyServer, FakeBot, FakeClock, FakeThread

pytestmark = pytest.mark.integration


def auth(bot: FakeBot) -> dict[str, str]:
    return {"Authorization": f"Bot {bot.token}"}


class TestAsgiInProcess:
    async def test_requests_round_trip(
        self, server: FakeAnarchyServer, bot: FakeBot, chat: FakeThread
    ) -> None:
        transport = httpx.ASGITransport(app=server.asgi_app(), client=("203.0.113.9", 4000))
        async with httpx.AsyncClient(
            transport=transport, base_url="http://fake", headers=auth(bot)
        ) as http:
            me = await http.get("/bot-api/v1/me")
            assert me.json()["bot"]["botId"] == bot.bot_id
            up = await http.post(
                "/bot-api/v1/media", content=make_png(), headers={"Content-Type": "image/png"}
            )
            assert up.json()["media"]["url"].startswith("https://")
            sent = await http.post(
                f"/bot-api/v1/threads/{chat.thread_id}/messages", json={"content": "über 日本"}
            )
            assert sent.json()["message"]["content"] == "über 日本"
            events = await http.get("/bot-api/v1/events", params={"after": "0", "limit": "5"})
            assert events.json()["eventList"] == []
        assert server.requests[-1].query == {"after": "0", "limit": "5"}
        assert server.requests[0].client_address == "203.0.113.9"

    async def test_errors_and_unknown_routes(self, server: FakeAnarchyServer) -> None:
        transport = httpx.ASGITransport(app=server.asgi_app())
        async with httpx.AsyncClient(transport=transport, base_url="http://fake") as http:
            assert (await http.get("/bot-api/v1/me")).status_code == 401
            assert (await http.get("/other")).json()["anarchy:error"] == "not_found"

    async def test_long_poll_over_asgi(
        self, server: FakeAnarchyServer, bot: FakeBot, chat: FakeThread, clock: FakeClock
    ) -> None:
        transport = httpx.ASGITransport(app=server.asgi_app())
        async with httpx.AsyncClient(
            transport=transport, base_url="http://fake", headers=auth(bot)
        ) as http:
            task = asyncio.create_task(http.get("/bot-api/v1/events", params={"wait": "25"}))
            for _ in range(5):
                await asyncio.sleep(0)
            server.say(chat, "Ana", "hello")
            assert [e["type"] for e in (await task).json()["eventList"]] == ["message"]

    async def test_lifespan_protocol(self, server: FakeAnarchyServer) -> None:
        app = server.asgi_app()
        inbox: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
        sent: list[dict[str, Any]] = []

        async def receive() -> dict[str, Any]:
            return await inbox.get()

        async def send(message: dict[str, Any]) -> None:
            sent.append(message)

        await inbox.put({"type": "lifespan.startup"})
        await inbox.put({"type": "lifespan.shutdown"})
        await app({"type": "lifespan"}, receive, send)
        assert [m["type"] for m in sent] == [
            "lifespan.startup.complete",
            "lifespan.shutdown.complete",
        ]

    async def test_non_http_scopes_are_ignored(self, server: FakeAnarchyServer) -> None:
        async def receive() -> dict[str, Any]:  # pragma: no cover - never awaited
            raise AssertionError

        async def send(message: dict[str, Any]) -> None:  # pragma: no cover - never awaited
            raise AssertionError

        await server.asgi_app()({"type": "websocket"}, receive, send)

    async def _raw_call(
        self, server: FakeAnarchyServer, bot: FakeBot, *, disconnect_after: bool = False
    ) -> list[dict[str, Any]]:
        sent: list[dict[str, Any]] = []
        inbox: list[dict[str, Any]] = [{"type": "http.request", "body": b"", "more_body": False}]
        if disconnect_after:
            inbox.append({"type": "http.disconnect"})

        async def receive() -> dict[str, Any]:
            if inbox:
                return inbox.pop(0)
            await asyncio.sleep(0.001)
            return {"type": "http.disconnect"}

        async def send(message: dict[str, Any]) -> None:
            sent.append(message)

        scope = {
            "type": "http",
            "method": "GET",
            "path": "/bot-api/v1/me",
            "raw_path": b"/bot-api/v1/me",
            "query_string": b"",
            "headers": [(b"authorization", f"Bot {bot.token}".encode())],
            "client": ("127.0.0.1", 1),
        }
        await server.asgi_app()(scope, receive, send)
        return sent

    async def test_dropped_response_is_a_truncated_body(
        self, server: FakeAnarchyServer, bot: FakeBot
    ) -> None:
        server.fail_next(drop="reset")
        sent = await self._raw_call(server, bot)
        declared = dict(sent[0]["headers"])[b"content-length"]
        assert int(declared) > len(sent[1]["body"])  # the client sees an incomplete response

    async def test_timeout_stalls_until_the_client_disconnects(
        self, server: FakeAnarchyServer, bot: FakeBot
    ) -> None:
        server.fail_next(drop="timeout")
        sent = await asyncio.wait_for(
            self._raw_call(server, bot, disconnect_after=True), timeout=30
        )
        assert sent == []  # nothing was ever answered

    async def test_pre_send_failures_degrade_to_503_on_a_real_connection(
        self, server: FakeAnarchyServer, bot: FakeBot
    ) -> None:
        server.fail_next(drop="connect")
        sent = await self._raw_call(server, bot)
        assert sent[0]["status"] == 503


class TestRealPort:
    def test_serves_on_a_local_port(
        self, server: FakeAnarchyServer, bot: FakeBot, chat: FakeThread
    ) -> None:
        pytest.importorskip("uvicorn")
        with (
            server.serve() as running,
            httpx.Client(base_url=running.base_url, headers=auth(bot)) as http,
        ):
            assert running.base_url.startswith("http://127.0.0.1:")
            assert http.get("/bot-api/v1/me").json()["bot"]["name"] == "DJ"
            sent = http.post(
                f"/bot-api/v1/threads/{chat.thread_id}/messages", json={"content": "hi"}
            )
            assert sent.status_code == 200
            up = http.post(
                "/bot-api/v1/media", content=make_png(), headers={"Content-Type": "image/png"}
            )
            assert up.status_code == 200
            server.fail_next(drop_response=True)
            with pytest.raises(httpx.TransportError):
                http.get("/bot-api/v1/me")
            assert http.get("/bot-api/v1/me").status_code == 200
        assert server.requests[0].client_address == "127.0.0.1"

    def test_connection_is_closed_after_the_block(
        self, server: FakeAnarchyServer, bot: FakeBot
    ) -> None:
        pytest.importorskip("uvicorn")
        with server.serve() as running:
            base = running.base_url
        with pytest.raises(httpx.TransportError):
            httpx.get(base + "/bot-api/v1/me", headers=auth(bot), timeout=2)
