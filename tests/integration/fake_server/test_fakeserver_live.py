"""Community live rooms: discovery, LiveKit grants, limits, kicks and room events."""

from __future__ import annotations

import base64
import json
import re
from typing import Any

import pytest
from fakeserver_helpers import Api, err, ok

from AnarchyBots.testing import FakeAnarchyServer, FakeBot, FakeClock, FakeRoom, FakeThread

pytestmark = pytest.mark.integration


def events(api: Api, **params: str) -> list[dict[str, Any]]:
    items: list[dict[str, Any]] = ok(
        api.get("/events", params={"after": "0", "limit": "100", **params})
    )["eventList"]
    return items


def jwt_payload(token: str) -> dict[str, Any]:
    part = token.split(".")[1]
    payload: dict[str, Any] = json.loads(base64.urlsafe_b64decode(part + "=" * (-len(part) % 4)))
    return payload


@pytest.fixture
def room(server: FakeAnarchyServer) -> FakeRoom:
    return server.add_live_room(ndc_id=12, title="Música")


class TestCommunityOnly:
    @pytest.mark.parametrize(
        ("method", "path"),
        [
            ("GET", "/live-rooms"),
            ("POST", "/live-rooms/123/join"),
            ("POST", "/live-rooms/123/leave"),
        ],
    )
    def test_developer_bots_are_refused(self, api: Api, method: str, path: str) -> None:
        body = err(api.request(method, path), "not_community_bot", status=403)
        assert body["anarchy:statuscode"] == 3215


class TestDiscovery:
    def test_lists_live_rooms_of_the_bots_community(
        self, server: FakeAnarchyServer, community_api: Api, room: FakeRoom
    ) -> None:
        server.add_live_room(ndc_id=99, title="Elsewhere")
        video = server.add_live_room(ndc_id=12, title="Cine", channel_type="video")
        ended = server.add_live_room(ndc_id=12, title="Over")
        server.end_room(ended)
        rooms = ok(community_api.get("/live-rooms"))["roomList"]
        assert sorted(r["threadId"] for r in rooms) == sorted([room.thread_id, video.thread_id])
        by_id = {r["threadId"]: r for r in rooms}
        assert by_id[room.thread_id] == {
            "threadId": room.thread_id,
            "title": "Música",
            "channelType": "voice",
            "participantCount": 0,
            "joined": False,
        }
        assert by_id[video.thread_id]["channelType"] == "video"

    def test_participants_and_joined_flag(
        self, server: FakeAnarchyServer, community_api: Api, room: FakeRoom
    ) -> None:
        server.user_join_room(room, "Ana")
        server.user_join_room(room, "Bea", speaker=True)
        ok(community_api.post(f"/live-rooms/{room.thread_id}/join"))
        (listed,) = ok(community_api.get("/live-rooms"))["roomList"]
        assert listed["participantCount"] == 2  # the bot itself is not counted
        assert listed["joined"] is True


class TestJoinAndLeave:
    def test_grant_shape(self, community_bot: FakeBot, community_api: Api, room: FakeRoom) -> None:
        grant = ok(community_api.post(f"/live-rooms/{room.thread_id}/join"))
        assert grant["url"].startswith("wss://")
        assert re.fullmatch(rf"bot:{community_bot.bot_id}:[0-9a-f]{{12}}", grant["identity"])
        payload = jwt_payload(grant["token"])
        assert payload["sub"] == grant["identity"]
        assert payload["exp"] - payload["nbf"] == 60  # the grant lasts 60 s
        assert payload["video"]["room"] == room.thread_id
        assert payload["video"]["canPublish"] is False  # the bot joins unable to publish
        assert payload["video"]["canSubscribe"] is False  # and hears nobody
        assert payload["video"]["canPublishData"] is False

    def test_each_join_gets_a_fresh_token_but_the_same_room_slot(
        self, community_bot: FakeBot, community_api: Api, room: FakeRoom
    ) -> None:
        first = ok(community_api.post(f"/live-rooms/{room.thread_id}/join"))
        second = ok(community_api.post(f"/live-rooms/{room.thread_id}/join"))
        assert first["token"] != second["token"]
        assert len(community_bot.joined_rooms) == 1

    def test_ready_event_arrives_after_joining(self, community_api: Api, room: FakeRoom) -> None:
        ok(community_api.post(f"/live-rooms/{room.thread_id}/join"))
        (ready,) = [e for e in events(community_api) if e["type"] == "room.ready"]
        assert ready["threadId"] == room.thread_id

    def test_ready_can_be_delayed(self, clock: FakeClock) -> None:
        server = FakeAnarchyServer(clock=clock, room_ready_delay=3.0, queue_starts_active=True)
        room = server.add_live_room()
        bot = server.create_bot(kind="community", ndc_id=12)
        client = Api(server, bot)
        ok(client.post(f"/live-rooms/{room.thread_id}/join"))
        assert [e["type"] for e in events(client)] == []
        clock.advance(3)
        assert [e["type"] for e in events(client)] == ["room.ready"]
        client.close()

    def test_rejoining_does_not_repeat_ready(self, community_api: Api, room: FakeRoom) -> None:
        for _ in range(3):
            ok(community_api.post(f"/live-rooms/{room.thread_id}/join"))
        assert [e["type"] for e in events(community_api)].count("room.ready") == 1

    def test_unknown_chat_is_not_a_room(self, community_api: Api) -> None:
        body = err(community_api.post("/live-rooms/99999/join"), "room_not_found", status=404)
        assert body["anarchy:statuscode"] == 3216

    def test_an_ordinary_chat_is_not_a_room(self, chat: FakeThread, community_api: Api) -> None:
        err(community_api.post(f"/live-rooms/{chat.thread_id}/join"), "room_not_found")

    def test_rooms_of_another_community_are_not_found(
        self, server: FakeAnarchyServer, community_api: Api
    ) -> None:
        foreign = server.add_live_room(ndc_id=77)
        err(community_api.post(f"/live-rooms/{foreign.thread_id}/join"), "room_not_found")

    def test_three_rooms_at_a_time(self, server: FakeAnarchyServer, community_api: Api) -> None:
        rooms = [server.add_live_room(title=f"r{i}") for i in range(4)]
        for r in rooms[:3]:
            ok(community_api.post(f"/live-rooms/{r.thread_id}/join"))
        body = err(
            community_api.post(f"/live-rooms/{rooms[3].thread_id}/join"),
            "too_many_rooms",
            status=403,
        )
        assert (
            body["anarchy:statuscode"] == 3216
        )  # same code as room_not_found: branch on the cause
        ok(
            community_api.post(f"/live-rooms/{rooms[0].thread_id}/join")
        )  # re-join of a held room is fine
        ok(community_api.post(f"/live-rooms/{rooms[0].thread_id}/leave"))
        ok(community_api.post(f"/live-rooms/{rooms[3].thread_id}/join"))

    def test_leave(self, community_bot: FakeBot, community_api: Api, room: FakeRoom) -> None:
        ok(community_api.post(f"/live-rooms/{room.thread_id}/join"))
        body = ok(community_api.post(f"/live-rooms/{room.thread_id}/leave"))
        assert set(body) == {"anarchy:statuscode", "anarchy:timestamp", "anarchy:duration"}
        assert community_bot.joined_rooms == {}
        assert room.thread_id not in community_bot.memberships  # room-only presence is gone
        ok(community_api.post(f"/live-rooms/{room.thread_id}/leave"))  # leaving twice is harmless

    def test_live_unavailable(self, clock: FakeClock) -> None:
        server = FakeAnarchyServer(clock=clock, live_available=False)
        room = server.add_live_room()
        client = Api(server, server.create_bot(kind="community", ndc_id=12))
        res = client.post(f"/live-rooms/{room.thread_id}/join")
        err(res, "live_unavailable", status=503)
        assert res.headers["retry-after"] == "1"
        client.close()

    def test_bad_ids(self, community_api: Api) -> None:
        err(community_api.post("/live-rooms/abc/join"), "invalid_request")
        err(community_api.post("/live-rooms/abc/leave"), "invalid_request")


class TestKicks:
    def test_kick_event_and_thirty_minute_cooldown(
        self,
        server: FakeAnarchyServer,
        clock: FakeClock,
        community_bot: FakeBot,
        community_api: Api,
        room: FakeRoom,
    ) -> None:
        ok(community_api.post(f"/live-rooms/{room.thread_id}/join"))
        server.kick_bot(community_bot, room)
        kicked = [e for e in events(community_api) if e["type"] == "room.kicked"]
        assert [k["retryAfter"] for k in kicked] == [1800]
        assert community_bot.joined_rooms == {}
        body = err(
            community_api.post(f"/live-rooms/{room.thread_id}/join"), "room_kicked", status=403
        )
        assert body["anarchy:statuscode"] == 3216
        clock.advance(1799)
        err(community_api.post(f"/live-rooms/{room.thread_id}/join"), "room_kicked")
        clock.advance(1)
        ok(community_api.post(f"/live-rooms/{room.thread_id}/join"))

    def test_the_cooldown_is_per_room(
        self, server: FakeAnarchyServer, community_bot: FakeBot, community_api: Api, room: FakeRoom
    ) -> None:
        other = server.add_live_room(title="other")
        ok(community_api.post(f"/live-rooms/{room.thread_id}/join"))
        server.kick_bot(community_bot, room)
        ok(community_api.post(f"/live-rooms/{other.thread_id}/join"))

    def test_kicking_a_bot_that_is_not_there_does_nothing(
        self, server: FakeAnarchyServer, community_bot: FakeBot, community_api: Api, room: FakeRoom
    ) -> None:
        server.kick_bot(community_bot, room)
        assert [e["type"] for e in events(community_api)] == []
        ok(community_api.post(f"/live-rooms/{room.thread_id}/join"))


class TestRoomEvents:
    def test_only_joined_bots_receive_room_events(
        self, server: FakeAnarchyServer, community_api: Api, room: FakeRoom
    ) -> None:
        bystander = server.create_bot(kind="community", ndc_id=12, name="bystander")
        bystander.wake_queue()
        by_api = Api(server, bystander)
        ok(community_api.post(f"/live-rooms/{room.thread_id}/join"))
        ana = server.create_user("Ana")
        server.user_join_room(room, ana)
        server.user_speaker(room, ana, True)
        server.user_leave_room(room, ana)
        got = events(community_api)
        assert [e["type"] for e in got] == ["room.ready", "room.join", "room.speaker", "room.leave"]
        assert got[1]["user"] == {"uid": ana.uid, "nickname": "Ana"}
        assert got[1]["speaker"] is False
        assert got[2]["speaker"] is True
        assert "speaker" not in got[3]
        assert events(by_api) == []
        by_api.close()

    def test_burst_of_20_then_one_per_second_but_never_room_end(
        self, server: FakeAnarchyServer, clock: FakeClock, community_api: Api, room: FakeRoom
    ) -> None:
        ok(community_api.post(f"/live-rooms/{room.thread_id}/join"))  # room.ready uses one slot
        for i in range(40):
            server.user_join_room(room, f"user{i}")
        kept = [e for e in events(community_api) if e["type"] == "room.join"]
        assert len(kept) == 19  # 20 in a row, one of which was room.ready
        clock.advance(1)
        server.user_join_room(room, "late")
        assert len([e for e in events(community_api) if e["type"] == "room.join"]) == 20
        server.end_room(room)  # room.end is never dropped
        assert [e["type"] for e in events(community_api)][-1] == "room.end"

    def test_room_end_removes_everyone_and_the_room_disappears(
        self, server: FakeAnarchyServer, community_bot: FakeBot, community_api: Api, room: FakeRoom
    ) -> None:
        ok(community_api.post(f"/live-rooms/{room.thread_id}/join"))
        server.end_room(room)
        assert community_bot.joined_rooms == {}
        assert ok(community_api.get("/live-rooms"))["roomList"] == []
        err(community_api.post(f"/live-rooms/{room.thread_id}/join"), "room_not_found")

    def test_messages_in_the_room_chat_reach_the_bot_if_directed(
        self, server: FakeAnarchyServer, community_api: Api, room: FakeRoom
    ) -> None:
        ok(community_api.post(f"/live-rooms/{room.thread_id}/join"))
        server.say(room.thread_id, "Ana", "chatter")
        server.say(room.thread_id, "Ana", "!play lofi")
        types = [(e["type"], e.get("trigger")) for e in events(community_api)]
        assert types == [("room.ready", None), ("message", "command")]
