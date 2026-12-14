"""GET /events (cursors, long polling, retention) and how platform actions turn into events."""

from __future__ import annotations

import asyncio
import re
import uuid
from typing import Any

import httpx
import pytest
from fakeserver_helpers import Api, err, ok

from AnarchyBots.testing import FakeAnarchyServer, FakeBot, FakeClock, FakeThread
from AnarchyBots.testing._spec import EVENT_TYPES

pytestmark = pytest.mark.integration


def poll(api: Api, **params: Any) -> dict[str, Any]:
    return ok(api.get("/events", params={k: str(v) for k, v in params.items()}))


def types_of(page: dict[str, Any]) -> list[str]:
    return [e["type"] for e in page["eventList"]]


class TestCursors:
    def test_first_call_is_empty_and_starts_at_newest(self, api: Api) -> None:
        page = poll(api)
        assert page["eventList"] == []
        assert page["cursor"] == "0"
        assert page["missed"] is False

    def test_without_after_you_start_at_the_newest(
        self, server: FakeAnarchyServer, api: Api, chat: FakeThread
    ) -> None:
        for i in range(3):
            server.say(chat, "Ana", f"m{i}")
        page = poll(api)
        assert page["eventList"] == []
        assert page["cursor"] == "3"

    def test_after_zero_is_everything_kept(
        self, server: FakeAnarchyServer, api: Api, chat: FakeThread
    ) -> None:
        for i in range(3):
            server.say(chat, "Ana", f"m{i}")
        page = poll(api, after=0)
        assert [e["message"]["content"] for e in page["eventList"]] == ["m0", "m1", "m2"]
        assert page["cursor"] == "3"
        assert poll(api, after=page["cursor"])["eventList"] == []

    def test_continuing_from_a_cursor_loses_and_repeats_nothing(
        self, server: FakeAnarchyServer, api: Api, chat: FakeThread
    ) -> None:
        seen: list[str] = []
        cursor = poll(api)["cursor"]
        for i in range(5):
            server.say(chat, "Ana", f"m{i}")
            page = poll(api, after=cursor)
            seen += [e["message"]["content"] for e in page["eventList"]]
            cursor = page["cursor"]
        assert seen == [f"m{i}" for i in range(5)]

    def test_after_ahead_of_the_queue_is_invalid_cursor(self, api: Api) -> None:
        body = err(api.get("/events", params={"after": "99"}), "invalid_cursor", status=400)
        assert body["anarchy:statuscode"] == 3250
        # recovery: call again without ``after``
        assert poll(api)["cursor"] == "0"

    def test_page_limits(self, server: FakeAnarchyServer, api: Api, chat: FakeThread) -> None:
        for _ in range(120):
            server.push_event(api_bot(server), "ping")
        assert len(poll(api, after=0)["eventList"]) == 50  # default page
        assert len(poll(api, after=0, limit=100)["eventList"]) == 100
        page = poll(api, after=0, limit=2)
        assert len(page["eventList"]) == 2
        assert page["cursor"] == "2"

    @pytest.mark.parametrize(
        ("params", "field"),
        [
            ({"limit": "0"}, "query.limit"),
            ({"limit": "101"}, "query.limit"),
            ({"limit": "ten"}, "query.limit"),
            ({"wait": "26"}, "query.wait"),
            ({"wait": "-1"}, "query.wait"),
            ({"wait": "1.5"}, "query.wait"),
            ({"after": "abc"}, "query.after"),
            ({"after": "-1"}, "query.after"),
        ],
    )
    def test_bad_query_parameters(self, api: Api, params: dict[str, str], field: str) -> None:
        assert err(api.get("/events", params=params), "invalid_request")["anarchy:field"] == field

    def test_types_filter_and_cursor_progress(
        self, server: FakeAnarchyServer, api: Api, chat: FakeThread, bot: FakeBot
    ) -> None:
        server.say(chat, "Ana", "one")
        server.push_event(bot, "ping")
        server.say(chat, "Ana", "two")
        only_ping = poll(api, after=0, types="ping")
        assert types_of(only_ping) == ["ping"]
        assert only_ping["cursor"] == "3"
        first = poll(api, after=0, types="message", limit=1)
        assert [e["message"]["content"] for e in first["eventList"]] == ["one"]
        assert first["cursor"] == "2"  # skipped the ping, stopped before "two"
        second = poll(api, after=first["cursor"], types="message", limit=1)
        assert [e["message"]["content"] for e in second["eventList"]] == ["two"]

    def test_unknown_types_in_the_filter_are_fine(self, api: Api) -> None:
        assert poll(api, after=0, types="does.not.exist,message")["eventList"] == []


def api_bot(server: FakeAnarchyServer) -> FakeBot:
    return next(iter(server.bots.values()))


class TestQueueLifecycle:
    def test_events_are_kept_only_after_the_first_poll(self, clock: FakeClock) -> None:
        server = FakeAnarchyServer(clock=clock, seed=3)
        chat = server.add_thread()
        bot = server.create_bot()
        server.add_bot_to_thread(bot, chat)  # thread.added: dropped, nobody polls yet
        server.say(chat, "Ana", "lost")
        client = Api(server, bot)
        assert poll(client, after=0)["eventList"] == []  # this call wakes the queue
        server.say(chat, "Ana", "kept")
        page = poll(client, after=0)
        assert [e["message"]["content"] for e in page["eventList"]] == ["kept"]
        client.close()

    def test_queue_starts_active_option(self, clock: FakeClock) -> None:
        server = FakeAnarchyServer(clock=clock, queue_starts_active=True)
        chat = server.add_thread()
        bot = server.create_bot()
        server.add_bot_to_thread(bot, chat)
        client = Api(server, bot)
        assert types_of(poll(client, after=0)) == ["thread.added"]
        client.close()

    def test_a_queue_nobody_reads_for_a_day_stops_filling_and_reports_missed(
        self, server: FakeAnarchyServer, clock: FakeClock, api: Api, chat: FakeThread
    ) -> None:
        poll(api)  # records a poll
        clock.advance(86_401)
        server.say(chat, "Ana", "dropped")  # the queue went to sleep
        page = poll(api, after=0)
        assert page["eventList"] == []
        assert page["missed"] is True
        server.say(chat, "Ana", "after wake")
        page = poll(api, after=page["cursor"])
        assert len(page["eventList"]) == 1
        assert page["missed"] is False

    def test_events_expire_after_24_hours(
        self, server: FakeAnarchyServer, clock: FakeClock, api: Api, chat: FakeThread
    ) -> None:
        poll(api)
        server.say(chat, "Ana", "old")
        clock.advance(43_200)
        poll(api)  # keeps the queue awake
        clock.advance(43_201)
        page = poll(api, after=0)
        assert page["eventList"] == []
        assert page["missed"] is True
        assert page["cursor"] == "1"
        assert poll(api, after="1")["missed"] is False

    def test_cap_of_1000_events_drops_the_oldest(
        self, server: FakeAnarchyServer, api: Api, bot: FakeBot
    ) -> None:
        for _ in range(1005):
            server.push_event(bot, "ping")
        assert len(bot.queue) == 1000
        page = poll(api, after=0, limit=100)
        assert page["missed"] is True
        assert page["cursor"] == "105"
        assert poll(api, after=5, limit=100)["missed"] is False

    def test_webhook_bots_cannot_poll(
        self, server: FakeAnarchyServer, api: Api, bot: FakeBot
    ) -> None:
        server.set_webhook(bot, "https://bot.example/hook")
        body = err(api.get("/events"), "webhook_mode", status=409)
        assert body["anarchy:statuscode"] == 3252
        assert ok(api.get("/me"))["bot"]["eventsMode"] == "webhook"
        server.clear_webhook(bot)
        poll(api)

    def test_bots_have_independent_queues(
        self, server: FakeAnarchyServer, chat: FakeThread
    ) -> None:
        bots = [server.create_bot(name=f"b{i}") for i in range(5)]
        for b in bots:
            server.add_bot_to_thread(b, chat)
            b.wake_queue()
        server.say(chat, "Ana", "hello")
        apis = [Api(server, b) for b in bots]
        pages = [poll(a, after=0) for a in apis]
        assert {p["eventList"][0]["botId"] for p in pages} == {b.bot_id for b in bots}
        assert len({p["eventList"][0]["eventId"] for p in pages}) == 5
        for a in apis:
            a.close()


class TestLongPolling:
    def test_empty_wait_lasts_the_whole_wait(self, clock: FakeClock, api: Api) -> None:
        start = clock.monotonic()
        page = poll(api, wait=25)
        assert page["eventList"] == []
        assert clock.monotonic() - start == pytest.approx(25, abs=0.05)

    def test_event_arriving_during_the_wait_ends_it(
        self, server: FakeAnarchyServer, chat: FakeThread
    ) -> None:
        class PushOnFirstSleep(FakeClock):
            action: Any = None

            def sleep_sync(self, delay: float) -> None:
                if self.action is not None:
                    action, self.action = self.action, None
                    action()
                super().sleep_sync(delay)

        clock = PushOnFirstSleep()
        srv = FakeAnarchyServer(clock=clock, seed=1)
        thread = srv.add_thread()
        b = srv.create_bot()
        srv.add_bot_to_thread(b, thread)
        b.wake_queue()
        client = Api(srv, b)
        clock.action = lambda: srv.say(thread, "Ana", "!ping")
        start = clock.monotonic()
        page = poll(client, wait=25)
        assert types_of(page) == ["message"]
        assert clock.monotonic() - start < 1
        client.close()

    def test_wait_zero_returns_immediately(self, clock: FakeClock, api: Api) -> None:
        start = clock.monotonic()
        poll(api, wait=0)
        assert clock.monotonic() == start

    def test_a_server_full_of_waiters_answers_empty_at_once(
        self, server: FakeAnarchyServer, clock: FakeClock, api: Api
    ) -> None:
        server.waiters_full = True
        start = clock.monotonic()
        page = poll(api, wait=25)
        assert page["eventList"] == []
        assert clock.monotonic() == start  # "empty in under a second": the SDK must pause itself

    def test_long_poll_scale_shortens_the_wait(self, clock: FakeClock) -> None:
        server = FakeAnarchyServer(clock=clock, long_poll_scale=0.1, queue_starts_active=True)
        bot = server.create_bot()
        client = Api(server, bot)
        poll(client, wait=20)
        assert clock.monotonic() == pytest.approx(2.0, abs=0.05)
        client.close()

    async def test_async_long_poll_wakes_up_on_an_event(
        self, server: FakeAnarchyServer, bot: FakeBot, chat: FakeThread
    ) -> None:
        async with httpx.AsyncClient(
            transport=server.async_transport(),
            base_url=server.base_url,
            headers={"Authorization": f"Bot {bot.token}"},
        ) as http:
            task = asyncio.create_task(http.get("/bot-api/v1/events", params={"wait": "25"}))
            for _ in range(5):
                await asyncio.sleep(0)
            assert not task.done()
            server.say(chat, "Ana", "hello")
            res = await task
            assert [e["type"] for e in res.json()["eventList"]] == ["message"]

    async def test_async_long_poll_times_out_empty(
        self, server: FakeAnarchyServer, clock: FakeClock, bot: FakeBot
    ) -> None:
        async with httpx.AsyncClient(
            transport=server.async_transport(),
            base_url=server.base_url,
            headers={"Authorization": f"Bot {bot.token}"},
        ) as http:
            start = clock.monotonic()
            res = await http.get("/bot-api/v1/events", params={"wait": "3"})
            assert res.json()["eventList"] == []
            assert clock.monotonic() - start == pytest.approx(3, abs=0.05)

    async def test_many_concurrent_waiters(self, server: FakeAnarchyServer) -> None:
        bots = []
        chats = []
        for i in range(10):  # a chat holds at most 5 bots, so spread them out
            b = server.create_bot(name=f"w{i}")
            room = server.add_thread(title=f"room{i}")
            server.add_bot_to_thread(b, room)
            b.wake_queue()
            bots.append(b)
            chats.append(room)

        async def waiter(b: FakeBot) -> int:
            async with httpx.AsyncClient(
                transport=server.async_transport(),
                base_url=server.base_url,
                headers={"Authorization": f"Bot {b.token}"},
            ) as http:
                res = await http.get("/bot-api/v1/events", params={"wait": "25"})
                return len(res.json()["eventList"])

        tasks = [asyncio.create_task(waiter(b)) for b in bots]
        for _ in range(5):
            await asyncio.sleep(0)
        for room in chats:
            server.say(room, "Ana", "wake everyone")
        assert await asyncio.gather(*tasks) == [1] * 10


UUID_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$")


class TestEventGeneration:
    def test_common_fields_on_every_event(
        self, server: FakeAnarchyServer, api: Api, chat: FakeThread, bot: FakeBot
    ) -> None:
        server.say(chat, "Ana", "hi")
        (event,) = poll(api, after=0)["eventList"]
        assert UUID_RE.match(event["eventId"])
        assert event["botId"] == bot.bot_id
        assert event["threadId"] == chat.thread_id
        assert isinstance(event["ndcId"], int)
        assert event["eventTime"].endswith("Z")

    def test_message_event_shape(
        self, server: FakeAnarchyServer, api: Api, chat: FakeThread
    ) -> None:
        ana = server.create_user("Ana", role=101, level=7)
        sent = server.say(chat, ana, "!play lofi")
        (event,) = poll(api, after=0)["eventList"]
        assert event["type"] == "message"
        assert event["message"] == {
            "messageId": sent.message_id,
            "content": "!play lofi",
            "createdTime": event["message"]["createdTime"],
            "mentions": [],
            "author": {"uid": ana.uid, "nickname": "Ana", "role": 101, "level": 7},
        }
        assert event["trigger"] == "command"
        assert event["command"] == {"name": "play", "args": ["lofi"], "text": "lofi"}

    @pytest.mark.parametrize(
        ("text", "command"),
        [
            ("!play lofi", {"name": "play", "args": ["lofi"], "text": "lofi"}),
            ("!ping", {"name": "ping", "args": [], "text": ""}),
            (
                "!say  hello   big world ",
                {"name": "say", "args": ["hello", "big", "world"], "text": "hello   big world"},
            ),
            ("!Play", {"name": "Play", "args": [], "text": ""}),
            ("!a-b x", {"name": "a-b", "args": ["x"], "text": "x"}),
            ("!ñandú sí", {"name": "ñandú", "args": ["sí"], "text": "sí"}),
        ],
    )
    def test_command_is_the_prefix_followed_by_a_letter(
        self,
        server: FakeAnarchyServer,
        api: Api,
        chat: FakeThread,
        text: str,
        command: dict[str, Any],
    ) -> None:
        server.say(chat, "Ana", text)
        (event,) = poll(api, after=0)["eventList"]
        assert event["trigger"] == "command"
        assert event["command"] == command

    @pytest.mark.parametrize("text", ["!!!", "! hi", "!", "!1", "!_x", "hello !ping", "/ping", ""])
    def test_not_a_command(
        self, server: FakeAnarchyServer, api: Api, chat: FakeThread, text: str
    ) -> None:
        server.say(chat, "Ana", text)
        (event,) = poll(api, after=0)["eventList"]
        assert event["trigger"] is None
        assert "command" not in event

    def test_commands_follow_the_bots_own_prefix(
        self, server: FakeAnarchyServer, api: Api, chat: FakeThread
    ) -> None:
        ok(api.patch("/me", json={"commandPrefix": "$"}))
        server.say(chat, "Ana", "!ping")
        server.say(chat, "Ana", "$ping")
        first, second = poll(api, after=0)["eventList"]
        assert first["trigger"] is None
        assert second["command"]["name"] == "ping"

    def test_mention_and_reply_triggers(
        self, server: FakeAnarchyServer, api: Api, bot: FakeBot, chat: FakeThread
    ) -> None:
        mine = api.send(chat.thread_id, content="question?").json()["message"]
        server.say(chat, "Ana", "hey bot", mentions=[bot.bot_id])
        server.say(chat, "Ana", "an answer", reply_to=mine["messageId"])
        server.say(chat, "Ana", "!ping", reply_to=mine["messageId"])
        events = poll(api, after=0)["eventList"]
        assert [e["trigger"] for e in events] == ["mention", "reply", "command"]  # command wins
        assert events[1]["message"]["replyMessageId"] == mine["messageId"]

    def test_developer_bots_receive_every_text_but_not_bots_messages(
        self, server: FakeAnarchyServer, api: Api, chat: FakeThread
    ) -> None:
        api.send(chat.thread_id, content="a bot talking to itself")
        server.say(chat, "Ana", "plain")
        assert [e["message"]["content"] for e in poll(api, after=0)["eventList"]] == ["plain"]

    def test_community_bot_receives_only_what_is_directed_at_it(
        self,
        server: FakeAnarchyServer,
        community_bot: FakeBot,
        community_api: Api,
        chat: FakeThread,
    ) -> None:
        mine = community_api.send(chat.thread_id, content="hi").json()["message"]
        server.say(chat, "Ana", "plain chatter")
        server.say(chat, "Ana", "!play lofi")
        server.say(chat, "Ana", "@radio hi", mentions=[community_bot.uid])
        server.say(chat, "Ana", "thanks", reply_to=mine["messageId"])
        events = poll(community_api, after=0)["eventList"]
        assert [e["trigger"] for e in events] == ["command", "mention", "reply"]

    def test_community_bot_with_read_all_gets_trigger_null(
        self,
        server: FakeAnarchyServer,
        community_bot: FakeBot,
        community_api: Api,
        chat: FakeThread,
    ) -> None:
        community_bot.read_all_messages = True
        server.say(chat, "Ana", "plain chatter")
        (event,) = poll(community_api, after=0)["eventList"]
        assert event["trigger"] is None

    def test_edit_event(self, server: FakeAnarchyServer, api: Api, chat: FakeThread) -> None:
        sent = server.say(chat, "Ana", "!ping")
        server.edit_user_message(chat, sent.message_id, "!pong")
        first, second = poll(api, after=0)["eventList"]
        assert second["type"] == "message.edited"
        assert second["message"]["content"] == "!pong"
        assert second["message"]["editedTime"]
        assert second["command"]["name"] == "pong"
        assert first["message"]["messageId"] == second["message"]["messageId"]

    def test_edit_event_requires_the_bot_to_have_been_in_the_chat(
        self, server: FakeAnarchyServer, clock: FakeClock, chat: FakeThread
    ) -> None:
        sent = server.say(chat, "Ana", "early")
        clock.advance(2)
        late = server.create_bot(name="late")
        server.add_bot_to_thread(late, chat)
        late.wake_queue()
        server.edit_user_message(chat, sent.message_id, "edited")
        client = Api(server, late)
        assert poll(client, after=0)["eventList"] == []
        client.close()

    def test_room_only_community_bot_gets_messages_but_never_edits(
        self, server: FakeAnarchyServer, community_bot: FakeBot, community_api: Api
    ) -> None:
        room = server.add_live_room()
        ok(community_api.post(f"/live-rooms/{room.thread_id}/join"))
        sent = server.say(room.thread_id, "Ana", "!play")
        server.edit_user_message(room.thread_id, sent.message_id, "!play again")
        assert types_of(poll(community_api, after=0)) == ["room.ready", "message"]

    def test_delete_blanks_the_queued_event_and_notifies_readers(
        self, server: FakeAnarchyServer, api: Api, chat: FakeThread
    ) -> None:
        sent = server.say(chat, "Ana", "oops")
        assert server.delete_user_message(chat, sent.message_id) is True
        assert server.delete_user_message(chat, sent.message_id) is False  # once per message
        page = poll(api, after=0)
        assert types_of(page) == ["message.deleted"]
        assert page["eventList"][0]["messageId"] == sent.message_id
        assert page["cursor"] == "2"  # the blanked event still occupied cursor 1

    def test_message_deleted_only_reaches_bots_that_read_everything(
        self,
        server: FakeAnarchyServer,
        community_bot: FakeBot,
        community_api: Api,
        chat: FakeThread,
    ) -> None:
        sent = server.say(chat, "Ana", "!play lofi")
        server.delete_user_message(chat, sent.message_id)
        assert types_of(poll(community_api, after=0)) == []

    def test_interaction_goes_to_the_owner_of_the_message_only(
        self, server: FakeAnarchyServer, api: Api, bot: FakeBot, chat: FakeThread
    ) -> None:
        other = server.create_bot(name="other")
        server.add_bot_to_thread(other, chat)
        other.wake_queue()
        sent = api.send(chat.thread_id, content="?", buttons=[{"id": "yes", "label": "Sí"}]).json()[
            "message"
        ]
        ana = server.create_user("Ana", role=101)
        event = server.press_button(chat, sent["messageId"], "yes", ana)
        (got,) = poll(api, after=0)["eventList"]
        assert got == event
        assert got["type"] == "interaction"
        assert (got["buttonId"], got["label"], got["messageId"]) == ("yes", "Sí", sent["messageId"])
        assert got["user"] == {
            "uid": ana.uid,
            "nickname": "Ana",
        }  # no role: privileged actions must fail closed
        other_client = Api(server, other)
        assert poll(other_client, after=0)["eventList"] == []
        other_client.close()

    def test_pressing_a_removed_button_is_refused(
        self, server: FakeAnarchyServer, api: Api, chat: FakeThread
    ) -> None:
        sent = api.send(
            chat.thread_id,
            content="?",
            buttons=[{"id": "a", "label": "A"}, {"id": "b", "label": "B"}],
        ).json()["message"]
        ok(
            api.patch(
                f"/threads/{chat.thread_id}/messages/{sent['messageId']}",
                json={"removeButtons": ["a"]},
            )
        )
        with pytest.raises(LookupError):
            server.press_button(chat, sent["messageId"], "a", "Ana")
        assert server.press_button(chat, sent["messageId"], "b", "Ana")["buttonId"] == "b"
        ok(api.delete(f"/threads/{chat.thread_id}/messages/{sent['messageId']}"))
        with pytest.raises(LookupError):
            server.press_button(chat, sent["messageId"], "b", "Ana")

    def test_thread_added_and_removed(self, server: FakeAnarchyServer, chat: FakeThread) -> None:
        fresh = server.create_bot(name="fresh")
        fresh.wake_queue()
        client = Api(server, fresh)
        server.add_bot_to_thread(fresh, chat)
        server.remove_bot_from_thread(fresh, chat)
        added, removed = poll(client, after=0)["eventList"]
        assert added["type"] == "thread.added"
        assert added["thread"] == {"title": "General"}
        assert added["threadId"] == chat.thread_id
        assert removed["type"] == "thread.removed"
        assert "thread" not in removed
        client.close()

    def test_unknown_event_types_flow_through(
        self, server: FakeAnarchyServer, api: Api, bot: FakeBot
    ) -> None:
        server.push_event(bot, "future.thing", extra={"a": 1})
        (event,) = poll(api, after=0)["eventList"]
        assert event["type"] == "future.thing"
        assert event["extra"] == {"a": 1}
        assert UUID_RE.match(event["eventId"])

    def test_complete_event_dicts_get_missing_common_fields(
        self, server: FakeAnarchyServer, api: Api, bot: FakeBot
    ) -> None:
        server.push_event(bot, {"type": "custom"})
        (event,) = poll(api, after=0)["eventList"]
        assert event["botId"] == bot.bot_id
        assert "eventId" in event
        assert "eventTime" in event

    def test_ping_event_has_no_chat_fields(
        self, server: FakeAnarchyServer, api: Api, bot: FakeBot
    ) -> None:
        server.push_event(bot, "ping")
        (event,) = poll(api, after=0)["eventList"]
        assert "threadId" not in event
        assert "ndcId" not in event

    def test_all_documented_types_can_be_pushed(
        self, server: FakeAnarchyServer, api: Api, bot: FakeBot, chat: FakeThread
    ) -> None:
        for event_type in EVENT_TYPES:
            server.push_event(bot, event_type, thread=chat if event_type != "ping" else None)
        assert types_of(poll(api, after=0, limit=100)) == list(EVENT_TYPES)

    def test_event_ids_are_unique(self, server: FakeAnarchyServer, api: Api, bot: FakeBot) -> None:
        for _ in range(50):
            server.push_event(bot, "ping")
        ids = [e["eventId"] for e in poll(api, after=0)["eventList"]]
        assert len(set(ids)) == len(ids) == 50
        assert all(uuid.UUID(i).version == 4 for i in ids)


class TestEventsTest:
    def test_ping_waits_in_the_queue(self, api: Api) -> None:
        body = ok(api.post("/events/test"))
        assert body["event"]["type"] == "ping"
        assert body["delivery"]["via"] == "queue"
        assert body["delivery"]["ok"] is True
        assert body["delivery"]["attempts"] == 1
        page = poll(api, after=0)
        assert page["eventList"] == [body["event"]]

    def test_ping_is_kept_even_if_the_queue_was_asleep(self, clock: FakeClock) -> None:
        server = FakeAnarchyServer(clock=clock)
        bot = server.create_bot()
        client = Api(server, bot)
        ok(client.post("/events/test"))
        assert types_of(poll(client, after=0)) == ["ping"]
        client.close()
