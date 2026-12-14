"""Edge cases of the fake server's internals (small branches that behave like the real API)."""

from __future__ import annotations

import asyncio
import struct
from typing import Any

import pytest
from fakeserver_helpers import Api, err, ok

from AnarchyBots.testing import FakeAnarchyServer, FakeBot, FakeClock, FakeThread
from AnarchyBots.testing._images import image_dimensions, sniff_image
from AnarchyBots.testing._util import SystemServerClock
from AnarchyBots.testing.asgi import serve
from AnarchyBots.testing.factories import make_png

pytestmark = pytest.mark.integration


def riff_webp(chunk: bytes) -> bytes:
    body = b"WEBP" + chunk
    return b"RIFF" + struct.pack("<I", len(body)) + body


class TestImageDimensions:
    def test_jpeg_with_junk_and_restart_markers(self) -> None:
        sof = b"\xff\xc0\x00\x0b\x08\x00\x05\x00\x07\x01\x01\x11\x00"
        stray = b"\xff\xd8" + b"\x00\x00" + sof + b"\xff\xd9"  # junk bytes between markers
        assert image_dimensions(stray, "jpeg") == (7, 5)
        assert image_dimensions(b"\xff\xd8\xff\xd0" + sof + b"\xff\xd9") == (7, 5)
        assert image_dimensions(b"\xff\xd8\xff\xe0\x00\x04JF" + sof + b"\xff\xd9") == (7, 5)

    def test_jpeg_without_a_frame_header(self) -> None:
        assert image_dimensions(b"\xff\xd8\xff\xe0\x00\x04JF" + b"\xff\xd9" * 8) == (0, 0)

    def test_webp_lossy_and_lossless_headers(self) -> None:
        lossy = riff_webp(
            b"VP8 "
            + struct.pack("<I", 10)
            + b"\x00\x00\x00\x9d\x01\x2a"
            + struct.pack("<HH", 0x4000 | 33, 22)
        )
        assert sniff_image(lossy) == "webp"
        assert image_dimensions(lossy) == (33, 22)  # the two scale bits are masked off
        bits = (40 - 1) | ((30 - 1) << 14)
        lossless = riff_webp(b"VP8L" + struct.pack("<I", 5) + b"\x2f" + bits.to_bytes(4, "little"))
        assert image_dimensions(lossless) == (40, 30)

    def test_unknown_kind(self) -> None:
        assert image_dimensions(b"whatever", "bmp") == (0, 0)


class TestClocks:
    def test_system_server_clock(self) -> None:
        clock = SystemServerClock()
        assert clock.time() > 1_700_000_000
        before = clock.monotonic()
        clock.sleep_sync(0)
        asyncio.run(clock.sleep(0))
        assert clock.monotonic() >= before

    async def test_async_sleep_fallbacks(self) -> None:
        class SyncSleepClock:
            """``sleep`` that is not a coroutine function."""

            def __init__(self) -> None:
                self.slept: list[float] = []

            def time(self) -> float:
                return 1.8e9

            def monotonic(self) -> float:
                return 0.0

            def sleep(self, delay: float) -> None:
                self.slept.append(delay)

        class NoSleepClock:
            def time(self) -> float:
                return 1.8e9

            def monotonic(self) -> float:
                return 0.0

        for clock in (SyncSleepClock(), NoSleepClock()):
            server = FakeAnarchyServer(clock=clock)  # type: ignore[arg-type]
            bot = server.create_bot()
            server.fail_next(delay=0.001, status=503)
            res = await server.handle_async(
                "GET", "/bot-api/v1/me", {"authorization": f"Bot {bot.token}"}
            )
            assert res.status == 503
        assert clock is not None
        first = SyncSleepClock()
        srv = FakeAnarchyServer(clock=first)  # type: ignore[arg-type]
        b = srv.create_bot()
        srv.fail_next(delay=0.002, status=503)
        await srv.handle_async("GET", "/bot-api/v1/me", {"authorization": f"Bot {b.token}"})
        assert first.slept == [0.002]


class TestEmbedAndGalleryEdges:
    def test_blank_embed_parts_are_dropped(self, api: Api, chat: FakeThread) -> None:
        embed = {
            "title": "t",
            "description": "   ",
            "author": {"name": "  "},
            "footer": {"text": ""},
            "fields": [],
        }
        stored = ok(api.send(chat.thread_id, embed=embed))["message"]["extensions"]["bot"]["embed"]
        assert stored == {"title": "t"}

    def test_embed_only_with_blank_parts_is_invalid(self, api: Api, chat: FakeThread) -> None:
        err(api.send(chat.thread_id, embed={"description": " ", "fields": []}), "invalid_embed")

    @pytest.mark.parametrize(
        ("embed", "field"),
        [
            ({"title": "t", "fields": [5]}, "body.embed.fields.0"),
            ({"title": "t", "image": 5}, "body.embed.image"),
            ({"title": "t", "url": 5}, "body.embed.url"),
            ({"title": "t", "description": 5}, "body.embed.description"),
        ],
    )
    def test_more_malformed_embed_parts(
        self, api: Api, chat: FakeThread, embed: dict[str, Any], field: str
    ) -> None:
        assert (
            err(api.send(chat.thread_id, embed=embed), "invalid_request")["anarchy:field"] == field
        )

    def test_gallery_longer_than_fifty_entries(self, api: Api) -> None:
        err(
            api.patch("/me", json={"gallery": [{"refId": f"r{i}"} for i in range(51)]}),
            "invalid_gallery",
        )

    def test_caption_of_the_wrong_type(self, api: Api) -> None:
        added = ok(api.upload("/me/gallery", make_png()))["added"]
        res = api.patch("/me", json={"gallery": [{"refId": added["refId"], "caption": 5}]})
        assert err(res, "invalid_request")["anarchy:field"] == "body.gallery.0.caption"

    def test_bio_made_only_of_symbols_is_allowed(self, api: Api) -> None:
        assert ok(api.patch("/me", json={"bio": "★ ★ ★"}))["profile"]["bio"] == "★ ★ ★"


class TestWorldEdges:
    def test_lookups_by_id(self, server: FakeAnarchyServer, bot: FakeBot, chat: FakeThread) -> None:
        room = server.add_live_room()
        assert server.bot(bot.bot_id) is bot
        assert server.thread(chat.thread_id) is chat
        assert server.room(room.thread_id) is room

    def test_replying_to_someone_elses_message_is_not_a_reply_trigger(
        self, server: FakeAnarchyServer, api: Api, chat: FakeThread
    ) -> None:
        first = server.say(chat, "Ana", "a person's message")
        server.say(chat, "Bea", "replying to a person", reply_to=first.message_id)
        server.say(chat, "Bea", "replying to nothing known", reply_to="123456")
        events = ok(api.get("/events", params={"after": "0"}))["eventList"]
        assert [e["trigger"] for e in events] == [None, None, None]

    def test_pressing_a_button_after_the_bot_left(
        self, server: FakeAnarchyServer, api: Api, bot: FakeBot, chat: FakeThread
    ) -> None:
        sent = api.send(chat.thread_id, content="?", buttons=[{"id": "a", "label": "A"}]).json()[
            "message"
        ]
        server.remove_bot_from_thread(bot, chat)
        with pytest.raises(LookupError, match="no longer in the chat"):
            server.press_button(chat, sent["messageId"], "a", "Ana")

    def test_a_user_who_is_not_in_the_room_leaving_is_silent(
        self, server: FakeAnarchyServer, community_api: Api
    ) -> None:
        room = server.add_live_room()
        ok(community_api.post(f"/live-rooms/{room.thread_id}/join"))
        server.user_leave_room(room, "ghost")
        types = [
            e["type"] for e in ok(community_api.get("/events", params={"after": "0"}))["eventList"]
        ]
        assert types == ["room.ready"]

    def test_leaving_before_the_delayed_ready_cancels_it(self, clock: FakeClock) -> None:
        server = FakeAnarchyServer(clock=clock, room_ready_delay=5.0, queue_starts_active=True)
        room = server.add_live_room()
        bot = server.create_bot(kind="community", ndc_id=12)
        client = Api(server, bot)
        ok(client.post(f"/live-rooms/{room.thread_id}/join"))
        ok(client.post(f"/live-rooms/{room.thread_id}/leave"))
        clock.advance(10)
        assert ok(client.get("/events", params={"after": "0"}))["eventList"] == []
        client.close()

    def test_a_pending_ready_for_a_bot_that_already_left_is_skipped(self, clock: FakeClock) -> None:
        server = FakeAnarchyServer(clock=clock, room_ready_delay=5.0, queue_starts_active=True)
        room = server.add_live_room()
        bot = server.create_bot(kind="community", ndc_id=12)
        client = Api(server, bot)
        ok(client.post(f"/live-rooms/{room.thread_id}/join"))
        bot.joined_rooms.clear()  # simulate state changing behind the scheduler's back
        clock.advance(10)
        assert ok(client.get("/events", params={"after": "0"}))["eventList"] == []
        client.close()

    def test_idempotency_purge(self, server: FakeAnarchyServer, clock: FakeClock) -> None:
        server.idempotency[("b", "t", "old")] = (clock.time() - 1, "1")
        server.idempotency[("b", "t", "new")] = (clock.time() + 600, "2")
        server.purge_idempotency(clock.time())
        assert list(server.idempotency) == [("b", "t", "new")]

    def test_the_idempotency_cache_is_purged_when_it_grows(
        self, server: FakeAnarchyServer, api: Api, chat: FakeThread, clock: FakeClock
    ) -> None:
        for i in range(10_001):
            server.idempotency[("x", "y", f"k{i}")] = (clock.time() - 1, "1")  # all expired
        ok(
            api.post(
                f"/threads/{chat.thread_id}/messages",
                json={"content": "x"},
                headers={"Idempotency-Key": "fresh"},
            )
        )
        assert len(server.idempotency) == 1

    def test_waiters_full_flag_is_readable(self, server: FakeAnarchyServer) -> None:
        assert server.waiters_full is False
        server.waiters_full = True
        assert server.waiters_full is True

    async def test_server_level_handle_async(self, server: FakeAnarchyServer, bot: FakeBot) -> None:
        res = await server.handle_async(
            "GET", "/bot-api/v1/me", {"authorization": f"Bot {bot.token}"}
        )
        assert res.status == 200

    def test_a_person_cannot_read_another_bots_message(
        self, server: FakeAnarchyServer, api: Api, chat: FakeThread
    ) -> None:
        other = server.create_bot(name="other")
        server.add_bot_to_thread(other, chat)
        other_api = Api(server, other)
        theirs = other_api.send(chat.thread_id, content="theirs").json()["message"]
        other_api.close()
        err(
            api.get(f"/threads/{chat.thread_id}/messages/{theirs['messageId']}"),
            "message_not_found",
        )


class TestAsgiEdges:
    async def _run(
        self, server: FakeAnarchyServer, scope_type: str, inbox: list[dict[str, Any]]
    ) -> list[dict[str, Any]]:
        sent: list[dict[str, Any]] = []
        pending = list(inbox)

        async def receive() -> dict[str, Any]:
            return pending.pop(0) if pending else {"type": "http.disconnect"}

        async def send(message: dict[str, Any]) -> None:
            sent.append(message)

        scope = {
            "type": scope_type,
            "method": "GET",
            "path": "/bot-api/v1/me",
            "query_string": b"",
            "headers": [],
        }
        await server.asgi_app()(scope, receive, send)
        return sent

    async def test_unknown_lifespan_messages_are_skipped(self, server: FakeAnarchyServer) -> None:
        sent = await self._run(
            server, "lifespan", [{"type": "lifespan.noise"}, {"type": "lifespan.shutdown"}]
        )
        assert [m["type"] for m in sent] == ["lifespan.shutdown.complete"]

    async def test_client_disconnecting_before_the_body_is_complete(
        self, server: FakeAnarchyServer
    ) -> None:
        sent = await self._run(server, "http", [{"type": "http.disconnect"}])
        assert sent == []

    async def test_path_is_rebuilt_from_the_decoded_path_without_raw_path(
        self, server: FakeAnarchyServer
    ) -> None:
        sent = await self._run(
            server, "http", [{"type": "http.request", "body": b"", "more_body": False}]
        )
        assert sent[0]["status"] == 401  # routed (and refused for lack of a token), not "not_found"

    def test_serving_fails_loudly_when_the_port_cannot_be_bound(
        self, server: FakeAnarchyServer
    ) -> None:
        pytest.importorskip("uvicorn")
        with (
            pytest.raises(RuntimeError, match="failed to start"),
            serve(server.asgi_app(), host="256.256.256.256"),
        ):
            pass  # pragma: no cover - never entered

    def test_deleted_person_messages_cannot_be_read(
        self, server: FakeAnarchyServer, api: Api, chat: FakeThread
    ) -> None:
        person = server.say(chat, "Ana", "soon gone")
        ok(api.get(f"/threads/{chat.thread_id}/messages/{person.message_id}"))
        server.delete_user_message(chat, person.message_id)
        err(api.get(f"/threads/{chat.thread_id}/messages/{person.message_id}"), "message_not_found")

    async def test_unknown_asgi_messages_are_ignored(
        self, server: FakeAnarchyServer, bot: FakeBot
    ) -> None:
        server.fail_next(drop="timeout")
        noise = {"type": "http.noise"}
        inbox = [
            noise,
            {"type": "http.request", "body": b"", "more_body": False},
            noise,
            {"type": "http.disconnect"},
        ]
        scope_headers = [(b"authorization", f"Bot {bot.token}".encode())]
        sent: list[dict[str, Any]] = []

        async def receive() -> dict[str, Any]:
            return inbox.pop(0) if inbox else {"type": "http.disconnect"}

        async def send(message: dict[str, Any]) -> None:
            sent.append(message)

        scope = {
            "type": "http",
            "method": "GET",
            "path": "/bot-api/v1/me",
            "query_string": b"",
            "headers": scope_headers,
        }
        await server.asgi_app()(scope, receive, send)
        assert sent == []


class TestLargeImages:
    def test_gif_data_spanning_several_sub_blocks_is_still_valid(self) -> None:
        image = pytest.importorskip("PIL.Image")
        import io

        from AnarchyBots.testing.factories import make_gif

        data = make_gif(64, 48)
        assert len(data) > 1000  # more than one 255-byte sub-block
        with image.open(io.BytesIO(data)) as img:
            img.load()
            assert img.size == (64, 48)
