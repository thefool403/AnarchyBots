"""``anarchy-bot events`` (polling) against the fake API."""

from __future__ import annotations

import json
from typing import TYPE_CHECKING

import pytest

if TYPE_CHECKING:
    from conftest import World  # pragma: no cover

#: RIGHT-TO-LEFT OVERRIDE, built from its code point (never written literally in source)
RLO = chr(0x202E)


def events_requests(world: World) -> list[str]:
    return [r.endpoint for r in world.server.requests if r.endpoint.startswith("GET /events")]


class TestSinglePage:
    def test_first_call_wakes_the_queue_and_explains_it(self, world: World) -> None:
        result = world.run("events")
        assert result.code == 0
        assert "No events." in result.out
        assert "--after 0" in result.out  # the hint about the queue semantics
        assert "cursor: 0  missed: no" in result.out

    def test_after_zero_lists_everything_kept(self, world: World) -> None:
        world.run("events")  # wakes the queue
        world.server.say(world.thread, world.user, "!ping")
        world.server.say(world.thread, world.user, "plain text")
        result = world.run("events", "--after", "0")
        assert result.code == 0
        assert result.out.count("message") >= 2
        assert "cmd=ping" in result.out
        assert "cursor: 2" in result.out

    def test_chat_text_and_nicknames_are_hidden_by_default(self, world: World) -> None:
        world.run("events")
        world.server.say(world.thread, world.user, "my password is hunter2")
        hidden = world.run("events", "--after", "0")
        hidden_json = world.run("events", "--after", "0", "--json")
        shown = world.run("events", "--after", "0", "--show-content")
        assert "hunter2" not in hidden.both
        assert "hunter2" not in hidden_json.both
        assert "Ana" not in hidden.out
        assert "hunter2" in shown.out
        assert "nick=Ana" in shown.out

    def test_hostile_chat_text_cannot_inject_terminal_control_sequences(self, world: World) -> None:
        world.run("events")
        world.server.say(world.thread, world.user, "\x1b[2J\x1b]0;pwned\x07 " + RLO + "drowssap")
        shown = world.run("events", "--after", "0", "--show-content")
        assert shown.code == 0
        assert "\x1b" not in shown.out
        assert "\x07" not in shown.out
        assert RLO not in shown.out
        assert "\\x1b" in shown.out

    def test_json_page_structure(self, world: World) -> None:
        world.run("events")
        world.server.say(world.thread, world.user, "!ping")
        data = json.loads(world.run("events", "--after", "0", "--json").out)
        assert set(data) == {"events", "cursor", "missed"}
        assert data["missed"] is False
        event = data["events"][0]
        assert event["type"] == "message"
        assert event["command"] == {"name": "ping"}  # args/text pruned
        assert "content" not in event["message"]
        assert "nickname" not in event["message"]["author"]

    def test_types_filter_and_limit(self, world: World) -> None:
        world.run("events")
        sent = world.server.say(world.thread, world.user, "hi")
        assert sent.message_id
        world.server.push_event(world.bot, "ping")
        only_ping = json.loads(world.run("events", "--after", "0", "--types", "ping", "--json").out)
        assert [e["type"] for e in only_ping["events"]] == ["ping"]
        one = json.loads(world.run("events", "--after", "0", "--limit", "1", "--json").out)
        assert len(one["events"]) == 1
        request = world.server.requests_to("GET /events")[-1]
        assert request.query["limit"] == "1"

    def test_unknown_event_types_never_leak_their_payload(self, world: World) -> None:
        world.run("events")
        world.server.push_event(
            world.bot, "future.thing", thread=world.thread, secretish="do-not-print-me", content="x"
        )
        data = json.loads(world.run("events", "--after", "0", "--json").out)
        unknown = data["events"][0]
        assert unknown["type"] == "future.thing"
        assert "secretish" not in unknown
        assert "content" not in unknown
        text = world.run("events", "--after", "0")
        assert "future.thing" in text.out
        assert "do-not-print-me" not in text.both

    def test_interaction_and_room_events_render(self, world: World) -> None:
        world.run("events")
        sent = world.server.requests  # keep the fake busy with a bot message with a button
        assert sent is not None
        client = world.factory()
        from AnarchyBots.auth import SecretToken
        from AnarchyBots.config import ClientConfig

        with client(SecretToken(world.bot.token), ClientConfig(), []) as bot:
            message = bot.send_message(
                world.thread.thread_id, "Vote?", buttons=[{"id": "yes", "label": "Yes"}]
            )
        world.server.press_button(world.thread, message.message_id, "yes", world.user)
        text = world.run("events", "--after", "0")
        assert "interaction" in text.out
        assert "button=yes" in text.out
        assert "nick=" not in text.out

    def test_invalid_cursor_is_a_friendly_error(self, world: World) -> None:
        world.run("events")
        result = world.run("events", "--after", "999")
        assert result.code == 1
        assert "invalid_cursor" in result.err

    def test_webhook_bot_gets_a_clear_explanation(self, world: World) -> None:
        world.server.set_webhook(world.bot, "https://hooks.example.org/h")
        result = world.run("events")
        assert result.code == 1
        assert "webhook_mode" in result.err
        assert "exclusive" in result.err
        assert "webhook-failures" in result.err

    def test_rejected_token(self, world: World) -> None:
        result = world.run("events", env={"ANARCHY_BOT_TOKEN": "anb_test_nopenopenopenope"})
        assert result.code == 1
        assert "invalid_token" in result.err
        assert "anb_test_nopenopenopenope" not in result.both

    def test_long_poll_wait_is_sent_and_the_total_timeout_follows_it(self, world: World) -> None:
        result = world.run("events", "--wait", "3", "--timeout", "1")
        assert result.code == 0, result.err
        request = world.server.requests_to("GET /events")[-1]
        assert request.query["wait"] == "3"

    def test_missed_events_warn(self, world: World) -> None:
        world.run("events")
        world.server.say(world.thread, world.user, "hi")
        world.server.fail_next(
            "GET",
            "/events",
            status=200,
            body={
                "anarchy:statuscode": 0,
                "anarchy:timestamp": "2027-01-15T08:00:00.000Z",
                "anarchy:duration": "1",
                "eventList": [],
                "cursor": "5",
                "missed": True,
            },
        )
        result = world.run("events", "--after", "0")
        assert result.code == 0
        assert "missed: yes" in result.out
        assert "missed=true" in result.err


class TestUsage:
    @pytest.mark.parametrize(
        "argv",
        [
            ("events", "--wait", "26"),
            ("events", "--wait", "-1"),
            ("events", "--limit", "0"),
            ("events", "--limit", "101"),
            ("events", "--after", "abc"),
            ("events", "--after", "-1"),
            ("events", "--types", "Bad Type!"),
            ("events", "--types", ","),
            ("events", "--count", "3"),
        ],
    )
    def test_bad_arguments_exit_2_and_send_nothing(
        self, world: World, argv: tuple[str, ...]
    ) -> None:
        result = world.run(*argv)
        assert result.code == 2
        assert world.server.requests == []


class TestFollow:
    def test_count_stops_the_stream(self, world: World) -> None:
        world.server.say(world.thread, world.user, "one")
        world.server.say(world.thread, world.user, "two")
        world.server.say(world.thread, world.user, "three")
        # the fake queue only keeps events once it is awake
        world.run("events")
        for text in ("a", "b", "c"):
            world.server.say(world.thread, world.user, text)
        result = world.run("events", "--follow", "--count", "2", "--after", "0")
        assert result.code == 0, result.err
        lines = [line for line in result.out.splitlines() if "message" in line]
        assert len(lines) == 2

    def test_json_lines(self, world: World) -> None:
        world.run("events")
        world.server.say(world.thread, world.user, "!ping")
        world.server.say(world.thread, world.user, "!pong")
        result = world.run("events", "--follow", "--count", "2", "--after", "0", "--json")
        assert result.code == 0, result.err
        objects = [json.loads(line) for line in result.out.splitlines()]
        assert [o["command"]["name"] for o in objects] == ["ping", "pong"]
        assert all("content" not in o["message"] for o in objects)

    def test_follow_does_not_persist_a_cursor(self, world: World) -> None:
        world.run("events")
        world.server.say(world.thread, world.user, "x")
        assert world.run("events", "--follow", "--count", "1", "--after", "0").code == 0
        # a second run starting from the beginning sees the same event again
        again = world.run("events", "--follow", "--count", "1", "--after", "0")
        assert again.code == 0
        assert "message" in again.out

    def test_terminal_errors_end_the_follow_with_exit_1(self, world: World) -> None:
        world.server.set_webhook(world.bot, "https://hooks.example.org/h")
        result = world.run("events", "--follow", "--count", "1")
        assert result.code == 1
        assert "webhook_mode" in result.err


class TestHostileFieldsInFollowMode:
    """--follow prints rows directly (no table pass), so every field must be sanitised at the source."""

    def test_control_sequences_in_command_names_titles_and_ids_never_reach_the_terminal(
        self, world: World
    ) -> None:
        world.run("events")
        world.server.push_event(
            world.bot,
            "message",
            thread=world.thread,
            trigger="command\x1b[31m",
            command={"name": "\x1b]0;pwned\x07" + RLO + "cmd", "args": [], "text": ""},
            message={
                "messageId": "9\x1b[2J",
                "content": "x",
                "createdTime": "2027-01-15T08:00:00.000Z",
                "mentions": [],
                "author": {
                    "uid": "0a1b2c3d-4e5f-4a6b-8c7d-9e0f1a2b3c4d",
                    "nickname": "\x1b[1mbold",
                },
            },
        )
        world.server.push_event(
            world.bot,
            "interaction",
            thread=world.thread,
            messageId="1",
            buttonId="b\x1b[0m",
            label="l",
            user={"uid": "0a1b2c3d-4e5f-4a6b-8c7d-9e0f1a2b3c4d", "nickname": "n"},
        )
        world.server.push_event(world.bot, "thread.added", thread=world.thread)
        for flags in ((), ("--show-content",)):
            result = world.run("events", "--follow", "--count", "3", "--after", "0", *flags)
            assert result.code == 0, result.err
            assert "\x1b" not in result.out
            assert "\x07" not in result.out
            assert RLO not in result.out
            # the hostile fields were really rendered - as visible escapes, not dropped
            assert "cmd=\\x1b]0;pwned\\x07\\u202ecmd" in result.out
            assert "msg=9\\x1b[2J" in result.out
            assert "button=b\\x1b[0m" in result.out
