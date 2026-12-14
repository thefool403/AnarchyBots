"""World API, factories, signing helpers, isolation/determinism and low-level units."""

from __future__ import annotations

import hashlib
import hmac
import json
import threading
from concurrent.futures import ThreadPoolExecutor
from typing import Any

import httpx
import pytest
from fakeserver_helpers import Api, ok

from AnarchyBots.testing import (
    FakeAnarchyCore,
    FakeAnarchyServer,
    FakeBot,
    FakeClock,
    FakeThread,
    World,
    compute_signature,
    factories,
    reference_verify,
    sign_webhook,
)
from AnarchyBots.testing._events import EventQueue, InvalidCursorError
from AnarchyBots.testing._images import image_dimensions, sniff_image
from AnarchyBots.testing._spec import ERROR_TABLE, EVENT_TYPES
from AnarchyBots.testing._util import iso, new_uuid
from AnarchyBots.testing._validate import (
    ApiError,
    embed_summary,
    parse_json_object,
    poses_as_staff,
    validate_numeric_id,
)

pytestmark = pytest.mark.integration


class TestWorldApi:
    def test_unknown_references(self, server: FakeAnarchyServer) -> None:
        for call in (
            lambda: server.bot("nope"),
            lambda: server.thread("nope"),
            lambda: server.room("nope"),
        ):
            with pytest.raises(KeyError):
                call()

    def test_bad_kind(self, server: FakeAnarchyServer) -> None:
        with pytest.raises(ValueError, match="kind"):
            server.create_bot(kind="admin")

    def test_threads(self, server: FakeAnarchyServer) -> None:
        assert server.add_thread().thread_id == "48213"
        assert server.add_thread().thread_id == "48214"
        server.add_thread(thread_id="7")
        with pytest.raises(ValueError, match="already exists"):
            server.add_thread(thread_id="7")

    def test_five_bots_per_chat_and_community_match(
        self, server: FakeAnarchyServer, chat: FakeThread
    ) -> None:
        for i in range(5):
            server.add_bot_to_thread(server.create_bot(name=f"b{i}"), chat)
        with pytest.raises(ValueError, match="up to 5 bots"):
            server.add_bot_to_thread(server.create_bot(name="sixth"), chat)
        foreign = server.create_bot(kind="community", ndc_id=99)
        other_chat = server.add_thread(ndc_id=12)
        with pytest.raises(ValueError, match="own community"):
            server.add_bot_to_thread(foreign, other_chat)

    def test_adding_twice_is_a_no_op_and_removal_reports(
        self, server: FakeAnarchyServer, bot: FakeBot, chat: FakeThread
    ) -> None:
        first = bot.memberships[chat.thread_id]
        assert server.add_bot_to_thread(bot, chat) is first
        assert server.remove_bot_from_thread(bot, chat) is True
        assert server.remove_bot_from_thread(bot, chat) is False

    def test_users_are_resolved_by_object_uid_or_nickname(self, server: FakeAnarchyServer) -> None:
        ana = server.create_user("Ana", role=102)
        assert server.user(ana) is ana
        assert server.user(ana.uid) is ana
        assert server.user("Ana") is ana
        bea = server.user("Bea")  # unknown nicknames create a person on the fly
        assert bea is not ana
        assert server.user("Bea") is bea

    def test_message_editing_and_deleting_require_a_persons_message(
        self, server: FakeAnarchyServer, api: Api, chat: FakeThread
    ) -> None:
        mine = api.send(chat.thread_id, content="bot message").json()["message"]["messageId"]
        with pytest.raises(KeyError):
            server.edit_user_message(chat, mine, "x")
        with pytest.raises(KeyError):
            server.edit_user_message(chat, "1", "x")
        assert server.delete_user_message(chat, mine) is False
        assert server.delete_user_message(chat, "1") is False

    def test_push_event_to_an_unknown_bot(self, server: FakeAnarchyServer) -> None:
        with pytest.raises(KeyError):
            server.push_event("missing", "ping")

    def test_webhook_secret_can_be_chosen(self, server: FakeAnarchyServer, bot: FakeBot) -> None:
        server.set_webhook(bot, "https://bot.example/h", secret="my-secret")
        assert bot.webhook_secret == "my-secret"
        other = server.create_bot(webhook_url="https://bot.example/h2", webhook_secret="s2")
        assert (other.webhook_url, other.webhook_secret) == ("https://bot.example/h2", "s2")

    def test_wake_queue(self, server: FakeAnarchyServer) -> None:
        sleepy = server.create_bot()
        assert sleepy.queue.active is False
        sleepy.wake_queue()
        assert sleepy.queue.active is True


class TestStandaloneCore:
    def test_core_without_a_world_builds_its_own(self) -> None:
        core = FakeAnarchyCore(seed=5)
        bot = core.world.create_bot()
        res = core.handle("GET", "/bot-api/v1/me", {"Authorization": f"Bot {bot.token}"})
        assert res.status == 200
        assert res.json()["bot"]["botId"] == bot.bot_id

    def test_world_and_kwargs_are_exclusive(self) -> None:
        with pytest.raises(TypeError):
            FakeAnarchyCore(World(), seed=1)

    async def test_handle_async(self) -> None:
        core = FakeAnarchyCore(seed=5)
        bot = core.world.create_bot()
        res = await core.handle_async(
            "GET", "/bot-api/v1/me", {"authorization": f"Bot {bot.token}"}
        )
        assert res.status == 200

    def test_world_clock_without_sleep_methods_falls_back_to_real_sleeping(self) -> None:
        class Bare:
            def time(self) -> float:
                return 1.8e9

            def monotonic(self) -> float:
                return 0.0

        server = FakeAnarchyServer(clock=Bare(), queue_starts_active=True)
        bot = server.create_bot()
        server.fail_next(delay=0.001, status=503)
        res = server.handle("GET", "/bot-api/v1/me", {"authorization": f"Bot {bot.token}"})
        assert res.status == 503


class TestDeterminismAndIsolation:
    def test_same_seed_same_world(self, clock: FakeClock) -> None:
        def build(seed: int | None) -> tuple[str, str, str]:
            s = FakeAnarchyServer(clock=FakeClock(), seed=seed)
            b = s.create_bot()
            return b.bot_id, b.token, b.webhook_secret or ""

        assert build(11) == build(11)
        assert build(11) != build(12)
        assert build(None) != build(None)

    def test_two_servers_share_nothing(self) -> None:
        a, b = FakeAnarchyServer(seed=1), FakeAnarchyServer(seed=1)
        bot_a, bot_b = a.create_bot(), b.create_bot()
        assert bot_a.token == bot_b.token  # same seed, same synthetic token ...
        a.revoke(bot_a)
        client_b = Api(b, bot_b)
        ok(client_b.get("/me"))  # ... but revoking it on one server does not affect the other
        client_b.close()

    def test_one_hundred_bots_see_only_their_own_world(self) -> None:
        clock = FakeClock()
        server = FakeAnarchyServer(clock=clock, seed=100, queue_starts_active=True, max_recorded=0)
        bots: list[FakeBot] = []
        chats: list[FakeThread] = []
        for i in range(100):
            chat = server.add_thread(title=f"chat-{i}", ndc_id=12)
            bot = server.create_bot(name=f"bot-{i}")
            server.add_bot_to_thread(bot, chat)
            chats.append(chat)
            bots.append(bot)
        assert len({b.token for b in bots}) == 100
        for i, chat in enumerate(chats):
            server.say(chat, "Ana", f"!ping from chat {i}")
        for i, bot in enumerate(bots):
            client = Api(server, bot)
            events = client.get("/events", params={"after": "0", "limit": "100"}).json()[
                "eventList"
            ]
            assert [e["type"] for e in events] == ["thread.added", "message"]
            assert {e["botId"] for e in events} == {bot.bot_id}
            assert events[1]["message"]["content"] == f"!ping from chat {i}"
            assert (
                client.get(f"/threads/{chats[(i + 1) % 100].thread_id}").status_code == 403
            )  # not their chat
            client.close()

    def test_thread_safety_under_concurrent_requests(self) -> None:
        server = FakeAnarchyServer(seed=2, max_recorded=0)
        chat = server.add_thread()
        bots = [server.create_bot(name=f"t{i}") for i in range(4)]
        for b in bots:
            server.add_bot_to_thread(b, chat) if b is not bots[-1] else None
        senders = [*bots[:-1], server.create_bot(name="solo")]
        server.add_bot_to_thread(senders[-1], server.add_thread())  # keep the last in its own chat
        results: list[str] = []
        lock = threading.Lock()

        def hammer(bot: FakeBot) -> None:
            client = Api(server, bot)
            target = next(iter(bot.memberships))
            for _ in range(40):
                res = client.send(target, content="x")
                assert res.status_code == 200
                with lock:
                    results.append(res.json()["message"]["messageId"])
            client.close()

        with ThreadPoolExecutor(max_workers=4) as pool:
            list(pool.map(hammer, senders))
        assert len(results) == 160
        assert len(set(results)) == 160  # message ids never collide


class TestFactories:
    @pytest.mark.parametrize("event_type", EVENT_TYPES)
    def test_every_documented_event_type(self, event_type: str) -> None:
        event = factories.make_event(event_type)
        assert event["type"] == event_type
        assert {"eventId", "eventTime", "botId"} <= set(event)
        if event_type == "ping":
            assert "threadId" not in event
        else:
            assert event["threadId"] == factories.SAMPLE_THREAD_ID
            assert isinstance(event["ndcId"], int)
        json.dumps(event)  # JSON-serialisable

    def test_event_specifics(self) -> None:
        assert factories.make_event("room.kicked")["retryAfter"] == 1800
        assert factories.make_event("message")["command"] == {
            "name": "play",
            "args": ["lofi"],
            "text": "lofi",
        }
        assert factories.make_event("message.edited")["message"]["editedTime"]
        assert factories.make_event("interaction")["buttonId"] == "a"
        assert factories.make_event("thread.added")["thread"] == {"title": "General"}
        assert factories.make_event("room.speaker")["speaker"] is True
        assert factories.make_event("room.join")["speaker"] is False

    def test_unknown_types_and_overrides(self) -> None:
        event = factories.make_event("future.thing", thread_id="9", shiny=True)
        assert event["type"] == "future.thing"
        assert event["threadId"] == "9"
        assert event["shiny"] is True
        assert factories.make_event("message", event_id="fixed")["eventId"] == "fixed"
        assert factories.all_event_types() == EVENT_TYPES

    def test_documented_samples(self) -> None:
        me = factories.make_bot_identity()
        assert me["anarchy:statuscode"] == 0
        assert me["bot"]["kind"] == "developer"
        assert me["threadList"][0]["threadId"] == "48213"
        community = factories.make_bot_identity(kind="community", thread_ids=[])
        assert community["bot"]["ndcId"] == 12
        assert community["threadIds"] == community["threadList"] == []
        assert "anarchy:statuscode" not in factories.make_bot_identity(envelope=False)
        assert "kind" not in factories.make_bot_info(full=False)
        assert factories.make_profile(bio="b")["bio"] == "b"
        assert factories.make_webhook_health(paused=True)["paused"] is True
        assert factories.make_delivery()["reason"] == "http_error"
        assert factories.make_live_room()["channelType"] == "voice"
        assert factories.make_live_grant()["identity"].startswith("bot:")
        assert factories.make_webhook_failure()["attempts"] == 3
        assert factories.make_button()["id"] == "a"
        page = factories.make_event_page([factories.make_event("ping")], cursor="9", missed=True)
        assert (page["cursor"], page["missed"], len(page["eventList"])) == ("9", True, 1)

    def test_message_kinds(self) -> None:
        assert factories.make_message()["extensions"]["bot"]["buttons"] == []
        assert factories.make_message("photo")["mediaType"] == 100
        embed = factories.make_message("embed")
        assert embed["extensions"]["bot"]["embed"]["image"]["url"].startswith("https://")
        with pytest.raises(ValueError):
            factories.make_message("hologram")

    @pytest.mark.parametrize("cause", sorted(ERROR_TABLE))
    def test_error_bodies(self, cause: str) -> None:
        status, body = factories.make_error_body(
            cause, field="body.x" if cause == "invalid_request" else None
        )
        assert status == ERROR_TABLE[cause].http_status
        assert body["anarchy:statuscode"] == ERROR_TABLE[cause].code
        assert body["anarchy:error"] == cause
        assert ("anarchy:field" in body) == (cause == "invalid_request")

    def test_unknown_error_cause_gets_a_generic_body(self) -> None:
        status, body = factories.make_error_body("brand_new", message="hi")
        assert (status, body["anarchy:error"], body["anarchy:message"]) == (400, "brand_new", "hi")

    @pytest.mark.parametrize(
        ("maker", "kind"),
        [
            (factories.make_png, "png"),
            (factories.make_gif, "gif"),
            (factories.make_jpeg, "jpeg"),
            (factories.make_webp, "webp"),
        ],
    )
    def test_images_are_sniffable_with_dimensions(self, maker: Any, kind: str) -> None:
        data = maker(7, 5)
        assert sniff_image(data) == kind
        assert image_dimensions(data) == (7, 5)

    def test_real_image_libraries_can_read_the_png_and_gif(self) -> None:
        image = pytest.importorskip("PIL.Image")
        import io

        for data in (factories.make_png(3, 2), factories.make_gif(3, 2)):
            with image.open(io.BytesIO(data)) as img:
                img.load()
                assert img.size == (3, 2)

    def test_png_padding(self) -> None:
        big = factories.make_png(size=100_000)
        assert 100_000 <= len(big) < 100_100
        assert sniff_image(big) == "png"

    @pytest.mark.parametrize("data", [b"", b"GIF", b"\xff\xd8", b"RIFF", b"plain text", b"\x89PNG"])
    def test_garbage_is_not_an_image(self, data: bytes) -> None:
        assert sniff_image(data) is None
        assert image_dimensions(data) == (0, 0)

    def test_truncated_images_have_unknown_dimensions(self) -> None:
        assert image_dimensions(b"\x89PNG\r\n\x1a\n\x00\x00") == (0, 0)
        assert image_dimensions(b"\xff\xd8\xff\xe0") == (0, 0)
        assert image_dimensions(b"RIFF\x00\x00\x00\x00WEBPVP8 ") == (0, 0)


class TestSigning:
    SECRET = "whsec_test_unit"
    BODY = b'{"type":"ping","eventId":"e1"}'

    def test_signature_matches_an_independent_hmac(self) -> None:
        expected = hmac.new(
            self.SECRET.encode(), b"1800000000." + self.BODY, hashlib.sha256
        ).hexdigest()
        assert compute_signature(self.SECRET, 1_800_000_000, self.BODY) == expected
        headers = sign_webhook(self.BODY, self.SECRET, 1_800_000_000, event_id="e1", attempt=2)
        assert headers["X-Anarchy-Bot-Signature"] == f"v1={expected}"
        assert headers["X-Anarchy-Bot-Timestamp"] == "1800000000"
        assert headers["X-Anarchy-Bot-Event-Id"] == "e1"
        assert headers["X-Anarchy-Bot-Attempt"] == "2"

    def test_str_and_bytes_bodies_sign_identically(self) -> None:
        assert compute_signature("s", 1, "héllo") == compute_signature("s", 1, "héllo".encode())

    def test_default_timestamp_is_now(self) -> None:
        import time

        ts = int(sign_webhook(self.BODY, self.SECRET)["X-Anarchy-Bot-Timestamp"])
        assert abs(ts - time.time()) < 5

    def test_reference_verifier_accepts_good_deliveries(self) -> None:
        headers = sign_webhook(self.BODY, self.SECRET, 1_800_000_000)
        assert reference_verify(self.BODY, headers, self.SECRET, now=1_800_000_000) == {
            "type": "ping",
            "eventId": "e1",
        }
        lowered = {k.lower(): v for k, v in headers.items()}
        assert reference_verify(self.BODY, lowered, self.SECRET, now=1_800_000_100) is not None

    @pytest.mark.parametrize(
        ("mutate", "now"),
        [
            (lambda h: h, 1_800_000_301),  # older than 5 minutes
            (lambda h: h, 1_799_999_699),  # more than 5 minutes in the future
            (lambda h: {**h, "X-Anarchy-Bot-Timestamp": "abc"}, 1_800_000_000),
            (lambda h: {**h, "X-Anarchy-Bot-Timestamp": ""}, 1_800_000_000),
            (
                lambda h: {
                    **h,
                    "X-Anarchy-Bot-Signature": "v2=" + h["X-Anarchy-Bot-Signature"][3:],
                },
                1_800_000_000,
            ),
            (
                lambda h: {**h, "X-Anarchy-Bot-Signature": h["X-Anarchy-Bot-Signature"][3:]},
                1_800_000_000,
            ),
            (
                lambda h: {**h, "X-Anarchy-Bot-Signature": "v1=abc"},
                1_800_000_000,
            ),  # short signature: reject, don't raise
            (
                lambda h: {**h, "X-Anarchy-Bot-Signature": h["X-Anarchy-Bot-Signature"] + "00"},
                1_800_000_000,
            ),
            (lambda h: {**h, "X-Anarchy-Bot-Signature": "v1=" + "0" * 64}, 1_800_000_000),
            (
                lambda h: {k: v for k, v in h.items() if k != "X-Anarchy-Bot-Signature"},
                1_800_000_000,
            ),
        ],
    )
    def test_reference_verifier_rejects(self, mutate: Any, now: int) -> None:
        headers = mutate(sign_webhook(self.BODY, self.SECRET, 1_800_000_000))
        assert reference_verify(self.BODY, headers, self.SECRET, now=now) is None

    def test_tampered_body_is_rejected(self) -> None:
        headers = sign_webhook(self.BODY, self.SECRET, 1_800_000_000)
        assert reference_verify(self.BODY + b" ", headers, self.SECRET, now=1_800_000_000) is None

    def test_the_tolerance_edge_is_five_minutes_inclusive(self) -> None:
        headers = sign_webhook(self.BODY, self.SECRET, 1_800_000_000)
        assert reference_verify(self.BODY, headers, self.SECRET, now=1_800_000_300) is not None
        assert reference_verify(self.BODY, headers, self.SECRET, now=1_800_000_301) is None


class TestEventQueueUnit:
    def test_blank_message_only_touches_message_events(self) -> None:
        q = EventQueue(starts_active=True)
        q.push({"type": "message", "threadId": "1", "message": {"messageId": "9"}}, 0.0)
        q.push({"type": "interaction", "threadId": "1", "messageId": "9"}, 0.0)
        q.push({"type": "message", "threadId": "2", "message": {"messageId": "9"}}, 0.0)
        assert q.blank_message("1", "9") == 1
        assert [e["type"] for e in q.retained()] == ["interaction", "message"]
        assert len(q) == 2

    def test_read_before_any_event(self) -> None:
        q = EventQueue(starts_active=True)
        page = q.read(None, 50, None, 0.0)
        assert (page.events, page.cursor, page.missed) == ([], 0, False)
        with pytest.raises(InvalidCursorError):
            q.read(1, 50, None, 0.0)

    def test_inactive_queue_drops_unless_forced(self) -> None:
        q = EventQueue()
        assert q.push({"type": "x"}, 0.0) is False
        assert q.push({"type": "ping"}, 0.0, force=True) is True
        assert q.newest == 1


class TestValidatorUnits:
    @pytest.mark.parametrize(
        "text",
        [
            "Anarchy Team",
            "team anarchy",
            "ANARCHY STAFF",
            "Staff",
            "Equipo   Anarchy",
            "the staff room",
        ],
    )
    def test_poses_as_staff(self, text: str) -> None:
        assert poses_as_staff(text)

    @pytest.mark.parametrize("text", ["Staffan", "teamwork", "anarchist", "DJ", ""])
    def test_does_not_pose_as_staff(self, text: str) -> None:
        assert not poses_as_staff(text)

    def test_numeric_ids(self) -> None:
        assert validate_numeric_id("48213", "f") == "48213"
        for bad in ("", "1a", "-1", "1" * 33, "1.5", " 1"):
            with pytest.raises(ApiError) as info:
                validate_numeric_id(bad, "path.x")
            assert info.value.cause == "invalid_request"
            assert info.value.field == "path.x"

    def test_parse_json_object_errors(self) -> None:
        with pytest.raises(ApiError) as info:
            parse_json_object(b"\xff\xfe", "application/json")
        assert info.value.field == "body"
        assert parse_json_object(b'{"a": 1}', "application/json; charset=utf-8") == {"a": 1}

    def test_embed_summary_is_cut_at_2000_characters(self) -> None:
        assert len(embed_summary({"description": "d" * 5000}, "t")) == 2000


class TestHelpers:
    def test_iso_formats_milliseconds_in_utc(self) -> None:
        assert iso(0.0) == "1970-01-01T00:00:00.000Z"
        assert iso(1_800_000_000.1234) == "2027-01-15T08:00:00.123Z"

    def test_new_uuid_is_v4_and_seedable(self) -> None:
        import random

        a = new_uuid(random.Random(1))
        assert a == new_uuid(random.Random(1))
        assert a[14] == "4"
        assert new_uuid() != new_uuid()

    def test_httpx_headers_are_lowercased_for_the_core(
        self, server: FakeAnarchyServer, bot: FakeBot
    ) -> None:
        with httpx.Client(transport=server.sync_transport(), base_url="http://x") as http:
            res = http.get("/bot-api/v1/me", headers={"AUTHORIZATION": f"Bot {bot.token}"})
            assert res.status_code == 200
