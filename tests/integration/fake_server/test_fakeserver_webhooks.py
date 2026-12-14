"""Webhook mode: URL rules, signed deliveries, retries, the failure pause, test pings and failures."""

from __future__ import annotations

import json
from typing import Any

import pytest
from fakeserver_helpers import Api, err, ok

from AnarchyBots.testing import FakeAnarchyServer, FakeBot, FakeClock, FakeThread, reference_verify

pytestmark = pytest.mark.integration

URL = "https://bot.example/hook"


class Receiver:
    """A scriptable webhook receiver."""

    def __init__(self, *statuses: int | BaseException) -> None:
        self.script = list(statuses)
        self.default: int | BaseException = 200
        self.calls: list[tuple[bytes, dict[str, str]]] = []

    def __call__(self, body: bytes, headers: dict[str, str]) -> int:
        self.calls.append((body, headers))
        outcome = self.script.pop(0) if self.script else self.default
        if isinstance(outcome, BaseException):
            raise outcome
        return outcome


class TestUrlRules:
    @pytest.mark.parametrize(
        ("url", "message"),
        [
            ("http://bot.example/hook", "The webhook must use https"),
            ("ftp://bot.example/hook", "The webhook must use https"),
            ("https://user:pw@bot.example/hook", "The webhook URL cannot carry credentials"),
            ("https://localhost/hook", "The webhook must point to a public address"),
            ("https://127.0.0.1/hook", "The webhook must point to a public address"),
            ("https://10.1.2.3/hook", "The webhook must point to a public address"),
            ("https://192.168.0.5/hook", "The webhook must point to a public address"),
            ("https://169.254.169.254/hook", "The webhook must point to a public address"),
            ("https://[::1]/hook", "The webhook must point to a public address"),
            ("https://intranet/hook", "The webhook must point to a public address"),
            ("https://printer.local/hook", "The webhook must point to a public address"),
            ("https://svc.internal/hook", "The webhook must point to a public address"),
            ("not a url", "Invalid webhook URL"),
            ("https:///nohost", "Invalid webhook URL"),
            ("https://bot.example:99999/hook", "Invalid webhook URL"),
        ],
    )
    def test_rejected_with_the_upstream_wording(
        self, server: FakeAnarchyServer, bot: FakeBot, url: str, message: str
    ) -> None:
        with pytest.raises(ValueError, match=message):
            server.set_webhook(bot, url)
        assert bot.webhook_url is None

    @pytest.mark.parametrize(
        "url", [URL, "https://8.8.8.8/hook", "https://bot.example:8443/a/b?x=1"]
    )
    def test_public_https_urls_are_accepted(
        self, server: FakeAnarchyServer, bot: FakeBot, url: str
    ) -> None:
        server.set_webhook(bot, url)
        assert bot.webhook_url == url

    def test_insecure_local_urls_can_be_allowed_for_tests(self, clock: FakeClock) -> None:
        server = FakeAnarchyServer(clock=clock, allow_insecure_webhooks=True)
        bot = server.create_bot()
        server.set_webhook(bot, "http://127.0.0.1:9999/hook")
        assert bot.events_mode == "webhook"


class TestDelivery:
    def test_signed_delivery_verifies_with_the_reference_verifier(
        self, server: FakeAnarchyServer, clock: FakeClock, bot: FakeBot, chat: FakeThread
    ) -> None:
        receiver = Receiver()
        server.set_webhook(bot, URL, handler=receiver)
        server.say(chat, "Ana", "!ping")
        ((body, headers),) = receiver.calls
        event = reference_verify(body, headers, bot.webhook_secret or "", now=clock.time())
        assert event is not None
        assert event["type"] == "message"
        assert headers["X-Anarchy-Bot-Event-Id"] == event["eventId"]
        assert headers["X-Anarchy-Bot-Attempt"] == "1"
        assert headers["X-Anarchy-Bot-Signature"].startswith("v1=")
        assert headers["X-Anarchy-Bot-Timestamp"].isdigit()

    def test_a_different_secret_does_not_verify(
        self, server: FakeAnarchyServer, clock: FakeClock, bot: FakeBot, chat: FakeThread
    ) -> None:
        receiver = Receiver()
        server.set_webhook(bot, URL, handler=receiver)
        server.say(chat, "Ana", "hi")
        ((body, headers),) = receiver.calls
        assert reference_verify(body, headers, "wrong-secret", now=clock.time()) is None

    def test_body_is_compact_utf8_json(
        self, server: FakeAnarchyServer, bot: FakeBot, chat: FakeThread
    ) -> None:
        receiver = Receiver()
        server.set_webhook(bot, URL, handler=receiver)
        server.say(chat, "Ana", "¿Qué tal? 日本語")
        ((body, _),) = receiver.calls
        assert " " not in body.decode().replace("¿Qué tal? 日本語", "")
        assert json.loads(body)["message"]["content"] == "¿Qué tal? 日本語"

    def test_bots_get_distinct_secrets(self, server: FakeAnarchyServer) -> None:
        secrets = {server.create_bot().webhook_secret for _ in range(30)}
        assert len(secrets) == 30

    def test_no_events_are_queued_in_webhook_mode(
        self, server: FakeAnarchyServer, bot: FakeBot, chat: FakeThread
    ) -> None:
        server.set_webhook(bot, URL, handler=Receiver())
        server.say(chat, "Ana", "hi")
        assert len(bot.queue) == 0

    def test_default_receiver_answers_200(
        self, server: FakeAnarchyServer, api: Api, bot: FakeBot, chat: FakeThread
    ) -> None:
        server.set_webhook(bot, URL)  # no handler: acts like a healthy receiver
        server.say(chat, "Ana", "hi")
        assert ok(api.get("/me"))["webhook"]["failureStreak"] == 0

    @pytest.mark.parametrize(
        ("script", "attempts", "reason", "status"),
        [
            ([500, 500, 500], 3, "http_error", 500),
            ([503, 503, 200], 3, None, 200),
            ([502, 200], 2, None, 200),
            ([404], 1, "http_error", 404),  # a 4xx is not retried
            ([401], 1, "http_error", 401),
            ([TimeoutError()], 1, "timeout", None),  # neither is a timeout
            ([ConnectionResetError()] * 3, 3, "network", None),
            ([ConnectionResetError(), 200], 2, None, 200),
        ],
    )
    def test_retry_policy(
        self,
        server: FakeAnarchyServer,
        api: Api,
        bot: FakeBot,
        chat: FakeThread,
        script: list[Any],
        attempts: int,
        reason: str | None,
        status: int | None,
    ) -> None:
        receiver = Receiver(*script)
        server.set_webhook(bot, URL, handler=receiver)
        server.say(chat, "Ana", "hi")
        assert len(receiver.calls) == attempts
        assert [h["X-Anarchy-Bot-Attempt"] for _, h in receiver.calls] == [
            str(i) for i in range(1, attempts + 1)
        ]
        webhook = ok(api.get("/me"))["webhook"]
        if reason is None:
            assert webhook["failureStreak"] == 0
            assert webhook["lastSuccessTime"] is not None
        else:
            assert webhook["failureStreak"] == 1
            assert webhook["lastFailureReason"] == reason
            (failure,) = ok(api.get("/webhook/failures"))["failureList"]
            assert (failure["reason"], failure["status"], failure["attempts"]) == (
                reason,
                status,
                attempts,
            )

    def test_every_attempt_is_signed_for_the_same_body(
        self, server: FakeAnarchyServer, clock: FakeClock, bot: FakeBot, chat: FakeThread
    ) -> None:
        receiver = Receiver(500, 500, 200)
        server.set_webhook(bot, URL, handler=receiver)
        server.say(chat, "Ana", "hi")
        bodies = {body for body, _ in receiver.calls}
        assert len(bodies) == 1
        for body, headers in receiver.calls:
            assert (
                reference_verify(body, headers, bot.webhook_secret or "", now=clock.time())
                is not None
            )
        assert (
            len({h["X-Anarchy-Bot-Event-Id"] for _, h in receiver.calls}) == 1
        )  # same eventId on retries


class TestPause:
    def _fail_ten_times(self, server: FakeAnarchyServer, bot: FakeBot, receiver: Receiver) -> None:
        receiver.default = 500
        for _ in range(10):
            server.push_event(bot, "ping")

    def test_ten_failures_in_a_row_pause_the_webhook_for_a_minute(
        self, server: FakeAnarchyServer, clock: FakeClock, api: Api, bot: FakeBot
    ) -> None:
        receiver = Receiver()
        server.set_webhook(bot, URL, handler=receiver)
        self._fail_ten_times(server, bot, receiver)
        assert len(receiver.calls) == 30  # 3 attempts each
        health = ok(api.get("/me"))["webhook"]
        assert health["paused"] is True
        assert health["failureStreak"] == 10
        # events during the pause are neither retried nor recorded
        server.push_event(bot, "ping")
        assert len(receiver.calls) == 30
        assert len(ok(api.get("/webhook/failures", params={"limit": "50"}))["failureList"]) == 10
        clock.advance(59)
        server.push_event(bot, "ping")
        assert len(receiver.calls) == 30

    def test_after_the_pause_one_probe_goes_out_and_success_ends_it(
        self, server: FakeAnarchyServer, clock: FakeClock, api: Api, bot: FakeBot
    ) -> None:
        receiver = Receiver()
        server.set_webhook(bot, URL, handler=receiver)
        self._fail_ten_times(server, bot, receiver)
        clock.advance(60)
        assert ok(api.get("/me"))["webhook"]["paused"] is False
        receiver.default = 200
        server.push_event(bot, "ping")
        assert len(receiver.calls) == 31  # a single probe
        health = ok(api.get("/me"))["webhook"]
        assert (health["paused"], health["failureStreak"]) == (False, 0)
        server.push_event(bot, "ping")
        assert len(receiver.calls) == 32  # normal delivery resumed

    def test_a_failing_probe_pauses_again(
        self, server: FakeAnarchyServer, clock: FakeClock, api: Api, bot: FakeBot
    ) -> None:
        receiver = Receiver()
        server.set_webhook(bot, URL, handler=receiver)
        self._fail_ten_times(server, bot, receiver)
        clock.advance(60)
        server.push_event(bot, "ping")
        assert len(receiver.calls) == 31  # probe: one attempt, no retries
        assert ok(api.get("/me"))["webhook"]["paused"] is True

    def test_a_success_resets_the_streak(
        self, server: FakeAnarchyServer, api: Api, bot: FakeBot
    ) -> None:
        receiver = Receiver()
        server.set_webhook(bot, URL, handler=receiver)
        receiver.default = 500
        for _ in range(9):
            server.push_event(bot, "ping")
        receiver.default = 200
        server.push_event(bot, "ping")
        receiver.default = 500
        for _ in range(9):
            server.push_event(bot, "ping")
        assert ok(api.get("/me"))["webhook"]["paused"] is False  # never 10 in a row


class TestEventsTestEndpoint:
    def test_successful_delivery(self, server: FakeAnarchyServer, api: Api, bot: FakeBot) -> None:
        receiver = Receiver()
        server.set_webhook(bot, URL, handler=receiver)
        body = ok(api.post("/events/test"))
        delivery = body["delivery"]
        assert (delivery["via"], delivery["ok"], delivery["attempts"], delivery["status"]) == (
            "webhook",
            True,
            1,
            200,
        )
        assert "reason" not in delivery
        assert isinstance(delivery["durationMs"], int)
        assert json.loads(receiver.calls[0][0])["eventId"] == body["event"]["eventId"]
        assert body["event"]["type"] == "ping"

    def test_failed_delivery_reports_the_reason(
        self, server: FakeAnarchyServer, api: Api, bot: FakeBot
    ) -> None:
        server.set_webhook(bot, URL, handler=Receiver(500, 500, 500))
        delivery = ok(api.post("/events/test"))["delivery"]
        assert delivery == {
            **delivery,
            "ok": False,
            "attempts": 3,
            "status": 500,
            "reason": "http_error",
        }

    @pytest.mark.parametrize(
        ("outcome", "reason"),
        [(TimeoutError(), "timeout"), (OSError("boom"), "network")],
    )
    def test_timeout_and_network(
        self, server: FakeAnarchyServer, api: Api, bot: FakeBot, outcome: BaseException, reason: str
    ) -> None:
        receiver = Receiver()
        receiver.default = outcome
        server.set_webhook(bot, URL, handler=receiver)
        delivery = ok(api.post("/events/test"))["delivery"]
        assert delivery["ok"] is False
        assert delivery["reason"] == reason
        assert "status" not in delivery

    def test_busy(self, server: FakeAnarchyServer, api: Api, bot: FakeBot) -> None:
        receiver = Receiver()
        server.set_webhook(bot, URL, handler=receiver)
        bot.webhook_busy = True
        delivery = ok(api.post("/events/test"))["delivery"]
        assert (delivery["ok"], delivery["reason"]) == (False, "busy")
        server.push_event(
            bot, "ping"
        )  # regular events are simply dropped while 4 deliveries are in flight
        assert receiver.calls == []

    def test_url_rejected_at_delivery_time(self, api: Api, bot: FakeBot) -> None:
        bot.webhook_url = (
            "http://insecure.example/hook"  # e.g. DNS now resolves to a private address
        )
        delivery = ok(api.post("/events/test"))["delivery"]
        assert delivery["reason"] == "url_rejected"
        assert delivery["detail"] == "The webhook must use https"

    def test_works_while_paused(self, server: FakeAnarchyServer, api: Api, bot: FakeBot) -> None:
        receiver = Receiver()
        server.set_webhook(bot, URL, handler=receiver)
        receiver.default = 500
        for _ in range(10):
            server.push_event(bot, "ping")
        assert ok(api.get("/me"))["webhook"]["paused"] is True
        receiver.default = 200
        delivery = ok(api.post("/events/test"))["delivery"]
        assert delivery["ok"] is True
        assert ok(api.get("/me"))["webhook"]["paused"] is False


class TestFailuresEndpoint:
    def test_bot_without_webhook(self, api: Api) -> None:
        body = ok(api.get("/webhook/failures"))
        assert body["webhookUrl"] is None
        assert body["failureList"] == []

    def test_newest_first_and_only_delivery_data(
        self, server: FakeAnarchyServer, clock: FakeClock, api: Api, bot: FakeBot, chat: FakeThread
    ) -> None:
        receiver = Receiver()
        receiver.default = 500
        server.set_webhook(bot, URL, handler=receiver)
        first = server.say(chat, "Ana", "first")
        clock.advance(5)
        server.push_event(bot, "ping")
        body = ok(api.get("/webhook/failures"))
        assert body["webhookUrl"] == URL
        assert [f["type"] for f in body["failureList"]] == ["ping", "message"]
        assert set(body["failureList"][0]) == {
            "eventId",
            "type",
            "threadId",
            "time",
            "reason",
            "status",
            "attempts",
        }
        assert body["failureList"][0]["threadId"] is None
        assert body["failureList"][1]["threadId"] == chat.thread_id
        assert first.content not in json.dumps(body)  # never the content of the event

    def test_limit_default_and_bounds(
        self, server: FakeAnarchyServer, api: Api, bot: FakeBot
    ) -> None:
        receiver = Receiver()
        server.set_webhook(bot, URL, handler=receiver)
        for i in range(60):
            # a 4xx is one attempt and one failure; every fifth event succeeds so 10 never fail in a row
            receiver.default = 400 if i % 5 else 200
            server.push_event(bot, "ping")
        assert len(ok(api.get("/webhook/failures"))["failureList"]) == 20
        assert len(ok(api.get("/webhook/failures", params={"limit": "3"}))["failureList"]) == 3
        assert len(ok(api.get("/webhook/failures", params={"limit": "50"}))["failureList"]) == 48
        for bad in ("0", "51", "x"):
            err(api.get("/webhook/failures", params={"limit": bad}), "invalid_request")

    def test_only_the_last_24_hours(
        self, server: FakeAnarchyServer, clock: FakeClock, api: Api, bot: FakeBot
    ) -> None:
        receiver = Receiver(500, 500, 500)
        server.set_webhook(bot, URL, handler=receiver)
        server.push_event(bot, "ping")
        assert len(ok(api.get("/webhook/failures"))["failureList"]) == 1
        clock.advance(86_401)
        assert ok(api.get("/webhook/failures"))["failureList"] == []

    def test_dropped_events_are_not_failures(
        self, server: FakeAnarchyServer, api: Api, bot: FakeBot
    ) -> None:
        receiver = Receiver()
        receiver.default = 500
        server.set_webhook(bot, URL, handler=receiver)
        for _ in range(12):  # 10 failures, then 2 dropped by the pause
            server.push_event(bot, "ping")
        assert len(ok(api.get("/webhook/failures", params={"limit": "50"}))["failureList"]) == 10
