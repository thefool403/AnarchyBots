"""``me`` / ``threads`` / ``capabilities`` / ``webhook-failures`` / ``doctor`` against the fake API."""

from __future__ import annotations

import json
from typing import TYPE_CHECKING

import pytest

if TYPE_CHECKING:
    from conftest import World  # pragma: no cover

#: RIGHT-TO-LEFT OVERRIDE, built from its code point (never written literally in source)
RLO = chr(0x202E)


def methods(world: World) -> list[str]:
    return [r.endpoint for r in world.server.requests]


class TestMe:
    def test_text_output(self, world: World) -> None:
        result = world.run("me")
        assert result.code == 0, result.err
        assert "DJ" in result.out
        assert world.bot.bot_id in result.out
        assert "developer" in result.out
        assert "polling" in result.out
        assert "none (events by polling)" in result.out
        assert result.err == ""
        assert methods(world) == ["GET /me"]

    def test_json_output_is_valid_and_complete(self, world: World) -> None:
        result = world.run("me", "--json")
        assert result.code == 0
        data = json.loads(result.out)
        assert data["bot"]["botId"] == world.bot.bot_id
        assert data["bot"]["kind"] == "developer"
        assert data["threadIds"] == [world.thread.thread_id]
        assert data["threadList"][0]["title"] == "General"

    def test_json_flag_before_or_after_the_command(self, world: World) -> None:
        before = world.run("--json", "me")
        after = world.run("me", "--json")
        assert before.code == after.code == 0
        assert json.loads(before.out) == json.loads(after.out)

    def test_webhook_url_is_masked_because_routes_can_hold_a_secret_token(
        self, world: World
    ) -> None:
        world.server.set_webhook(world.bot, "https://hooks.example.org/bots/SECRET-ROUTE-TOKEN?k=v")
        text = world.run("me")
        data = json.loads(world.run("me", "--json").out)
        assert "SECRET-ROUTE-TOKEN" not in text.both
        assert data["bot"]["webhookUrl"] == "https://hooks.example.org/..."
        assert "hooks.example.org" in text.out
        assert "SECRET-ROUTE-TOKEN" not in json.dumps(data)

    def test_community_bot(self, world: World) -> None:
        community = world.server.create_bot(kind="community", name="Radio")
        world.server.add_bot_to_thread(community, world.thread)
        result = world.run("me", env={"ANARCHY_BOT_TOKEN": community.token})
        assert result.code == 0
        assert "community" in result.out


class TestThreads:
    def test_table(self, world: World) -> None:
        result = world.run("threads")
        assert result.code == 0
        assert world.thread.thread_id in result.out
        assert "General" in result.out
        assert "THREAD" in result.out

    def test_empty(self, world: World) -> None:
        lonely = world.server.create_bot(name="Lonely")
        result = world.run("threads", env={"ANARCHY_BOT_TOKEN": lonely.token})
        assert result.code == 0
        assert "not in any chat" in result.out

    def test_json(self, world: World) -> None:
        data = json.loads(world.run("threads", "--json").out)
        assert [t["threadId"] for t in data] == [world.thread.thread_id]

    def test_hostile_title_cannot_inject_terminal_escapes(self, world: World) -> None:
        evil = world.server.add_thread(title="pwn\x1b]0;owned\x07" + RLO + "evil")
        world.server.add_bot_to_thread(world.bot, evil)
        text = world.run("threads").out
        assert "\x1b" not in text
        assert "\x07" not in text
        assert RLO not in text
        assert "\\x1b" in text
        assert "\\u202e" in text


class TestCapabilities:
    def test_developer(self, world: World) -> None:
        result = world.run("capabilities", "--json")
        data = json.loads(result.out)
        assert result.code == 0
        assert data["is_developer"] is True
        assert data["can_join_live_rooms"] is False
        assert data["receives_all_chat_messages"] is True
        assert methods(world) == ["GET /me"]

    def test_community_text(self, world: World) -> None:
        community = world.server.create_bot(kind="community", name="Radio")
        result = world.run("capabilities", env={"ANARCHY_BOT_TOKEN": community.token})
        assert result.code == 0
        assert "can_join_live_rooms" in result.out
        assert "True" in result.out


class TestWebhookFailures:
    def test_without_webhook(self, world: World) -> None:
        result = world.run("webhook-failures")
        assert result.code == 0
        assert "none (the bot receives events by polling)" in result.out
        assert "No failed deliveries" in result.out
        assert methods(world) == ["GET /webhook/failures"]

    def test_lists_failed_deliveries_and_masks_the_url(self, world: World) -> None:
        def broken(_body: bytes, _headers: object) -> int:
            return 500

        world.server.set_webhook(
            world.bot, "https://hooks.example.org/secret-route", handler=broken
        )
        world.server.say(world.thread, world.user, "hello")
        text = world.run("webhook-failures")
        data = json.loads(world.run("webhook-failures", "--json", "--limit", "5").out)
        assert text.code == 0
        assert "secret-route" not in text.both
        assert "secret-route" not in json.dumps(data)
        assert data["webhookUrl"] == "https://hooks.example.org/..."
        assert data["failureList"], "the failed delivery must be listed"
        assert data["failureList"][0]["reason"] == "http_error"
        assert "http_error" in text.out


class TestDoctor:
    def test_all_checks_pass_with_one_read_only_request(self, world: World) -> None:
        result = world.run("doctor")
        assert result.code == 0, result.out + result.err
        assert "All required checks passed." in result.out
        # the whole point: doctor must never mutate anything
        assert methods(world) == ["GET /me"]
        for line in ("python", "sdk", "config", "token", "api"):
            assert line in result.out

    def test_json(self, world: World) -> None:
        result = world.run("doctor", "--json")
        data = json.loads(result.out)
        assert data["ok"] is True
        statuses = {c["name"]: c["status"] for c in data["checks"]}
        assert statuses["token"] == "ok"
        assert statuses["api"] == "ok"
        assert all(c["status"] in {"ok", "warn", "fail", "info", "skip"} for c in data["checks"])

    def test_missing_token_fails_offline_without_any_request(self, world: World) -> None:
        result = world.run("doctor", env={})
        assert result.code == 1
        assert "FAIL" in result.out
        assert "ANARCHY_BOT_TOKEN" in result.out
        assert "skipped" in result.out
        assert world.server.requests == []

    def test_rejected_token(self, world: World) -> None:
        result = world.run("doctor", env={"ANARCHY_BOT_TOKEN": "anb_test_wrongwrongwrongwrong"})
        assert result.code == 1
        assert "invalid_token" in result.out
        assert "anb_test_wrongwrongwrongwrong" not in result.both

    def test_webhook_paused_is_a_warning_not_a_failure(self, world: World) -> None:
        def broken(_body: bytes, _headers: object) -> int:
            return 500

        world.server.set_webhook(world.bot, "https://hooks.example.org/h", handler=broken)
        for _ in range(12):
            world.server.say(world.thread, world.user, "x")
        result = world.run("doctor", "--json")
        data = json.loads(result.out)
        webhook = next(c for c in data["checks"] if c["name"] == "webhook")
        assert webhook["status"] in {"warn", "ok"}
        assert result.code == 0

    def test_bot_without_chats_warns(self, world: World) -> None:
        lonely = world.server.create_bot(name="Lonely")
        data = json.loads(
            world.run("doctor", "--json", env={"ANARCHY_BOT_TOKEN": lonely.token}).out
        )
        chats = next(c for c in data["checks"] if c["name"] == "chats")
        assert chats["status"] == "warn"
        assert data["ok"] is True

    @pytest.mark.parametrize(
        ("skew", "expected"),
        [(5, "ok"), (120, "warn"), (4000, "warn")],
    )
    def test_clock_skew_against_the_server_date_header(
        self, world: World, skew: int, expected: str
    ) -> None:
        import httpx

        from AnarchyBots.utils.time import utcnow

        real = world.server.sync_transport()

        def with_date(request: httpx.Request) -> httpx.Response:
            response = real.handle_request(request)
            from datetime import timedelta
            from email.utils import format_datetime

            response.headers["Date"] = format_datetime(
                utcnow() - timedelta(seconds=skew), usegmt=True
            )
            return response

        factory = world.factory(transport=httpx.MockTransport(with_date))
        data = json.loads(world.run("doctor", "--json", factory=factory).out)
        clock = next(c for c in data["checks"] if c["name"] == "clock skew")
        assert clock["status"] == expected

    def test_clock_skew_with_unparseable_date_is_skipped(self, world: World) -> None:
        import httpx

        real = world.server.sync_transport()

        def bad_date(request: httpx.Request) -> httpx.Response:
            response = real.handle_request(request)
            response.headers["Date"] = "not a date"
            return response

        factory = world.factory(transport=httpx.MockTransport(bad_date))
        data = json.loads(world.run("doctor", "--json", factory=factory).out)
        clock = next(c for c in data["checks"] if c["name"] == "clock skew")
        assert clock["status"] == "skip"

    def test_large_skew_fails_for_webhook_bots(self, world: World) -> None:
        import httpx

        from AnarchyBots.utils.time import utcnow

        world.server.set_webhook(world.bot, "https://hooks.example.org/h")
        real = world.server.sync_transport()

        def skewed(request: httpx.Request) -> httpx.Response:
            from datetime import timedelta
            from email.utils import format_datetime

            response = real.handle_request(request)
            response.headers["Date"] = format_datetime(utcnow() - timedelta(hours=2), usegmt=True)
            return response

        factory = world.factory(transport=httpx.MockTransport(skewed))
        result = world.run("doctor", "--json", factory=factory)
        data = json.loads(result.out)
        clock = next(c for c in data["checks"] if c["name"] == "clock skew")
        assert clock["status"] == "fail"
        assert result.code == 1


class TestErrors:
    def test_invalid_token_message_and_exit_code(self, world: World) -> None:
        result = world.run("me", env={"ANARCHY_BOT_TOKEN": "anb_test_nopenopenopenope"})
        assert result.code == 1
        assert "error:" in result.err
        assert "invalid_token" in result.err
        assert "hint:" in result.err
        assert "anb_test_nopenopenopenope" not in result.both
        assert "Traceback" not in result.both

    def test_json_mode_reports_errors_as_json_on_stderr(self, world: World) -> None:
        result = world.run("me", "--json", env={"ANARCHY_BOT_TOKEN": "anb_test_nopenopenopenope"})
        assert result.code == 1
        assert result.out == ""
        err = json.loads(result.err.strip().splitlines()[-1])["error"]
        assert err["cause"] == "invalid_token"
        assert err["httpStatus"] == 401

    def test_rate_limited_has_a_friendly_message(self, world: World) -> None:
        world.server.fail_next(
            "GET",
            "/me",
            status=429,
            cause="rate_limited",
            headers={"Retry-After": "7", "X-RateLimit-Rule": "bot-read"},
        )
        result = world.run("me")
        assert result.code == 1
        assert "rate limited" in result.err
        assert "bot-read" in result.err
        assert "retry after 7" in result.err

    def test_service_unavailable_hint(self, world: World) -> None:
        world.server.fail_next("GET", "/me", status=503, headers={"Retry-After": "1"})
        result = world.run("me")
        assert result.code == 1
        assert "try again in a few seconds" in result.err

    @pytest.mark.parametrize("kind", ["connect", "dns", "tls"])
    def test_network_failures(self, world: World, kind: str) -> None:
        world.server.fail_next("GET", "/me", drop=kind)
        result = world.run("me")
        assert result.code == 1
        assert "could not reach the API" in result.err

    def test_timeout(self, world: World) -> None:
        world.server.fail_next("GET", "/me", drop="timeout")
        result = world.run("me")
        assert result.code == 1
        assert "timed out" in result.err

    def test_protocol_error_from_garbage(self, world: World) -> None:
        world.server.fail_next("GET", "/me", status=200, body="<html>nope</html>")
        result = world.run("me")
        assert result.code == 1
        assert "error:" in result.err

    def test_debug_adds_a_redacted_traceback(self, world: World) -> None:
        result = world.run("me", "--debug", env={"ANARCHY_BOT_TOKEN": "anb_test_nopenopenopenope"})
        assert result.code == 1
        assert "Traceback" in result.err
        assert "anb_test_nopenopenopenope" not in result.both
