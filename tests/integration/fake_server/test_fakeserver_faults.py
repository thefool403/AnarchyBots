"""Rate-limit emulation, failure injection and request recording."""

from __future__ import annotations

import socket
import ssl
from typing import Any, ClassVar

import httpx
import pytest
from fakeserver_helpers import Api, err, ok

from AnarchyBots.testing import FakeAnarchyServer, FakeBot, FakeClock, FakeThread, RuleSpec
from AnarchyBots.testing._spec import RATE_RULES, ROUTE_RULES
from AnarchyBots.testing.core import _ROUTES

pytestmark = pytest.mark.integration


class TestRateTableMatchesTheDocs:
    """The upstream "Limits" table, row by row (the fake keeps its own independent copy)."""

    EXPECTED: ClassVar[dict[str, tuple[int, float, int, int]]] = {
        "bot-api-ip": (60, 0.1, 20_000, 3600),
        "bot-read": (10, 1.0, 1200, 3600),
        "bot-events": (10, 0.5, 7200, 3600),
        "bot-send": (5, 1.0, 300, 3600),
        "bot-thread": (3, 2.0, 60, 600),
        "bot-edit": (5, 2.0, 300, 3600),
        "bot-test": (2, 30.0, 20, 3600),
        "bot-profile": (5, 6.0, 300, 3600),
        "bot-icon": (3, 60.0, 10, 3600),
        "bot-media": (5, 6.0, 100, 3600),
        "bot-live": (10, 3.0, 300, 3600),
    }

    def test_numbers(self) -> None:
        got = {n: (r.burst, r.refill_interval, r.cap, r.window) for n, r in RATE_RULES.items()}
        assert got == self.EXPECTED

    def test_every_route_has_its_rules_and_every_rule_is_used(self) -> None:
        templates = {f"{m} {r.template}" for r in _ROUTES for m in r.methods}
        assert set(ROUTE_RULES) == templates
        used = {rule for rules in ROUTE_RULES.values() for rule in rules}
        assert used == set(RATE_RULES) - {"bot-api-ip"}

    def test_route_to_rule_mapping(self) -> None:
        assert ROUTE_RULES["POST /threads/:threadId/messages"] == ("bot-send", "bot-thread")
        assert ROUTE_RULES["PATCH /threads/:threadId/messages/:messageId"] == (
            "bot-edit",
            "bot-thread",
        )
        assert ROUTE_RULES["DELETE /threads/:threadId/messages/:messageId"] == (
            "bot-edit",
            "bot-thread",
        )
        assert ROUTE_RULES["GET /webhook/failures"] == ("bot-events",)
        assert ROUTE_RULES["PUT /me/cover"] == ("bot-icon",)
        assert ROUTE_RULES["POST /me/gallery"] == ("bot-icon",)


class TestRateLimitEmulation:
    def test_burst_then_429_with_headers(
        self, server: FakeAnarchyServer, clock: FakeClock, api: Api
    ) -> None:
        server.enable_rate_limits()
        for _ in range(10):
            ok(api.get("/me"))
        res = api.get("/me")
        body = err(res, "rate_limited", status=429)
        assert body["anarchy:statuscode"] == 2105
        assert res.headers["retry-after"] == "1"
        assert res.headers["x-ratelimit-rule"] == "bot-read"
        clock.advance(1)
        ok(api.get("/me"))
        err(api.get("/me"), "rate_limited")

    def test_retry_after_reflects_the_refill_rate(
        self, server: FakeAnarchyServer, api: Api
    ) -> None:
        server.enable_rate_limits()
        for _ in range(2):
            ok(api.post("/events/test"))
        res = api.post("/events/test")  # bot-test: burst 2, one token per 30 s
        assert res.status_code == 429
        assert res.headers["x-ratelimit-rule"] == "bot-test"
        assert int(res.headers["retry-after"]) == 30

    def test_ip_rule_is_per_address_and_charged_first(
        self, server: FakeAnarchyServer, bot: FakeBot
    ) -> None:
        server.enable_rate_limits({"bot-api-ip": RuleSpec("bot-api-ip", 2, 10.0, 100, 3600.0)})
        first = httpx.Client(
            transport=server.sync_transport(client_address="10.0.0.1"), base_url="http://x"
        )
        second = httpx.Client(
            transport=server.sync_transport(client_address="10.0.0.2"), base_url="http://x"
        )
        headers = {"Authorization": f"Bot {bot.token}"}
        url = "/bot-api/v1/me"
        assert first.get(url, headers=headers).status_code == 200
        assert (
            first.get(url, headers={"Authorization": "Bot wrong"}).status_code == 401
        )  # charges the IP too
        refused = first.get(url, headers=headers)
        assert refused.status_code == 429
        assert refused.headers["x-ratelimit-rule"] == "bot-api-ip"
        assert int(refused.headers["retry-after"]) == 10
        assert (
            second.get(url, headers=headers).status_code == 200
        )  # another address, another bucket
        first.close()
        second.close()

    def test_unknown_routes_are_charged_to_the_ip_only(
        self, server: FakeAnarchyServer, api: Api
    ) -> None:
        server.enable_rate_limits({"bot-api-ip": RuleSpec("bot-api-ip", 3, 60.0, 100, 3600.0)})
        for _ in range(3):
            err(api.get("/nope"), "not_found")
        assert api.get("/me").headers["x-ratelimit-rule"] == "bot-api-ip"

    def test_limits_are_per_bot(
        self, server: FakeAnarchyServer, api: Api, chat: FakeThread
    ) -> None:
        server.enable_rate_limits()
        other = server.create_bot(name="other")
        server.add_bot_to_thread(other, chat)
        other_api = Api(server, other)
        for _ in range(10):
            ok(api.get("/me"))
        err(api.get("/me"), "rate_limited")
        ok(other_api.get("/me"))
        other_api.close()

    def test_thread_rule_is_per_chat(
        self, server: FakeAnarchyServer, api: Api, bot: FakeBot, chat: FakeThread
    ) -> None:
        server.enable_rate_limits()
        second = server.add_thread(title="second")
        server.add_bot_to_thread(bot, second)
        for _ in range(3):
            ok(api.send(chat.thread_id, content="x"))
        refused = api.send(chat.thread_id, content="x")
        assert refused.status_code == 429
        assert refused.headers["x-ratelimit-rule"] == "bot-thread"
        ok(api.send(second.thread_id, content="other chat is fine"))

    def test_send_rule_covers_all_chats(
        self, server: FakeAnarchyServer, api: Api, bot: FakeBot
    ) -> None:
        server.enable_rate_limits()
        chats = [server.add_thread(title=f"c{i}") for i in range(6)]
        for c in chats:
            server.add_bot_to_thread(bot, c)
        for c in chats[:5]:
            ok(api.send(c.thread_id, content="x"))
        refused = api.send(chats[5].thread_id, content="x")
        assert refused.headers["x-ratelimit-rule"] == "bot-send"

    def test_window_cap(self, server: FakeAnarchyServer, clock: FakeClock, api: Api) -> None:
        server.enable_rate_limits({"bot-read": RuleSpec("bot-read", 100, 0.001, 3, 10.0)})
        for _ in range(3):
            ok(api.get("/me"))
        res = api.get("/me")
        assert res.status_code == 429
        assert int(res.headers["retry-after"]) == 10
        clock.advance(10)
        ok(api.get("/me"))

    def test_requests_are_charged_before_any_work(
        self, server: FakeAnarchyServer, api: Api, chat: FakeThread
    ) -> None:
        server.enable_rate_limits()
        for _ in range(3):  # bot-thread: a burst of 3 per chat
            err(
                api.send(chat.thread_id, content=""), "invalid_content"
            )  # refused, but still charged
        err(api.send(chat.thread_id, content="valid now"), "rate_limited")

    def test_failed_lookups_are_charged_too(self, server: FakeAnarchyServer, api: Api) -> None:
        server.enable_rate_limits()
        for _ in range(10):
            err(api.get("/threads/99999"), "chat_not_found")
        err(api.get("/threads/99999"), "rate_limited")

    def test_a_long_poll_is_charged_once(self, server: FakeAnarchyServer, api: Api) -> None:
        server.enable_rate_limits({"bot-events": RuleSpec("bot-events", 3, 1000.0, 100, 3600.0)})
        api.get("/events", params={"wait": "5"})  # waits 5 s but costs one token
        ok(api.get("/events"))
        ok(api.get("/events"))
        err(api.get("/events"), "rate_limited")

    def test_disable(self, server: FakeAnarchyServer, api: Api) -> None:
        server.enable_rate_limits()
        for _ in range(11):
            api.get("/me")
        server.disable_rate_limits()
        ok(api.get("/me"))

    def test_off_by_default(self, api: Api) -> None:
        for _ in range(100):
            assert api.get("/me").status_code == 200


class TestFailureInjection:
    def test_default_is_a_503_that_asks_to_retry(self, server: FakeAnarchyServer, api: Api) -> None:
        server.fail_next()
        res = api.get("/me")
        body = err(res, "unavailable", status=503)
        assert res.headers["retry-after"] == "1"
        assert body["anarchy:message"] == "The service is restarting, try again in a few seconds"
        ok(api.get("/me"))  # only the next request failed

    def test_times_method_and_path_filters(
        self, server: FakeAnarchyServer, api: Api, chat: FakeThread
    ) -> None:
        server.fail_next("POST", "/threads/*/messages", times=2, status=500)
        ok(api.get("/me"))  # other routes are untouched
        for _ in range(2):
            err(api.send(chat.thread_id, content="x"), "internal", status=500)
        ok(api.send(chat.thread_id, content="x"))
        assert len(chat.messages) == 1  # the injected failures happened *before* processing

    def test_status_without_cause_maps_to_the_documented_error(
        self, server: FakeAnarchyServer, api: Api
    ) -> None:
        for status, cause in [
            (401, "invalid_token"),
            (429, "rate_limited"),
            (500, "internal"),
            (502, "internal"),
        ]:
            server.fail_next(status=status)
            res = api.get("/me")
            assert res.status_code == status
            assert res.json()["anarchy:error"] == cause

    def test_rate_limited_injection_with_headers(self, server: FakeAnarchyServer, api: Api) -> None:
        server.fail_next(status=429, headers={"Retry-After": "7", "X-RateLimit-Rule": "bot-send"})
        res = api.get("/me")
        assert (res.status_code, res.headers["retry-after"], res.headers["x-ratelimit-rule"]) == (
            429,
            "7",
            "bot-send",
        )

    def test_response_lost_after_the_message_was_stored(
        self, server: FakeAnarchyServer, api: Api, chat: FakeThread
    ) -> None:
        """The classic uncertain-delivery case: the server posted, the client never heard back."""
        server.fail_next("POST", "/threads/*/messages", drop_response=True)
        headers = {"Idempotency-Key": "retry-me"}
        with pytest.raises(httpx.ReadError):
            api.post(
                f"/threads/{chat.thread_id}/messages", json={"content": "once"}, headers=headers
            )
        assert len(chat.messages) == 1  # it WAS posted
        retry = api.post(
            f"/threads/{chat.thread_id}/messages", json={"content": "once"}, headers=headers
        )
        assert (
            retry.headers["idempotent-replayed"] == "true"
        )  # the same key returns the first message
        assert len(chat.messages) == 1
        # a retry without a key would have posted twice
        server.fail_next("POST", "/threads/*/messages", drop_response=True)
        with pytest.raises(httpx.ReadError):
            api.send(chat.thread_id, content="no key")
        api.send(chat.thread_id, content="no key")
        assert len(chat.messages) == 3

    def test_process_first_with_a_503_answer(
        self, server: FakeAnarchyServer, api: Api, chat: FakeThread
    ) -> None:
        server.fail_next("POST", "/threads/*/messages", status=503, process_first=True)
        err(api.send(chat.thread_id, content="stored anyway"), "unavailable")
        assert [m.content for m in chat.messages.values()] == [
            "stored anyway"
        ]  # "after a 503 the message may already be stored"

    @pytest.mark.parametrize(
        ("kind", "exception", "processed"),
        [
            ("reset", httpx.ReadError, True),
            ("timeout", httpx.ReadTimeout, True),
            ("protocol", httpx.RemoteProtocolError, True),
            ("connect", httpx.ConnectError, False),
            ("connect_timeout", httpx.ConnectTimeout, False),
            ("pool", httpx.PoolTimeout, False),
            ("tls", httpx.ConnectError, False),
            ("dns", httpx.ConnectError, False),
        ],
    )
    def test_connection_failures(
        self,
        server: FakeAnarchyServer,
        api: Api,
        chat: FakeThread,
        kind: str,
        exception: type[Exception],
        processed: bool,
    ) -> None:
        server.fail_next("POST", "/threads/*/messages", drop=kind, process_first=True)
        with pytest.raises(exception):
            api.send(chat.thread_id, content="x")
        assert len(chat.messages) == (
            1 if processed else 0
        )  # pre-send failures never reach the server

    def test_tls_and_dns_failures_carry_their_causes(
        self, server: FakeAnarchyServer, api: Api
    ) -> None:
        server.fail_next(drop="tls")
        with pytest.raises(httpx.ConnectError) as tls:
            api.get("/me")
        assert isinstance(tls.value.__cause__, ssl.SSLCertVerificationError)
        server.fail_next(drop="dns")
        with pytest.raises(httpx.ConnectError) as dns:
            api.get("/me")
        assert isinstance(dns.value.__cause__, socket.gaierror)

    def test_unknown_drop_kind(self, server: FakeAnarchyServer) -> None:
        with pytest.raises(ValueError, match="unknown drop kind"):
            server.fail_next(drop="meteor")

    @pytest.mark.parametrize(
        ("kwargs", "ctype"),
        [
            ({"body": "<html>Bad gateway</html>", "status": 502}, "text/html"),
            ({"body": b"", "status": 502}, "text/html"),
            (
                {
                    "body": '{"anarchy:statuscode": 0, "trunc',
                    "status": 200,
                    "content_type": "application/json",
                },
                "application/json",
            ),
            ({"body": "plain", "status": 200, "content_type": "text/plain"}, "text/plain"),
        ],
    )
    def test_raw_bodies_for_protocol_error_tests(
        self, server: FakeAnarchyServer, api: Api, kwargs: dict[str, Any], ctype: str
    ) -> None:
        server.fail_next(**kwargs)
        res = api.get("/me")
        assert res.status_code == kwargs["status"]
        assert res.headers["content-type"] == ctype
        assert res.content == (
            kwargs["body"].encode() if isinstance(kwargs["body"], str) else kwargs["body"]
        )

    def test_dict_bodies_are_sent_as_json(self, server: FakeAnarchyServer, api: Api) -> None:
        server.fail_next(
            status=200, body={"anarchy:statuscode": 3250, "anarchy:error": "invalid_cursor"}
        )
        res = api.get("/me")
        assert res.status_code == 200  # a successful HTTP status carrying an API-level error
        assert res.json()["anarchy:error"] == "invalid_cursor"

    def test_delay_uses_the_servers_clock(
        self, server: FakeAnarchyServer, clock: FakeClock, api: Api
    ) -> None:
        server.fail_next(delay=2.5, status=503)
        api.get("/me")
        assert clock.sleeps == [2.5]

    async def test_delay_in_async_mode(
        self, server: FakeAnarchyServer, clock: FakeClock, bot: FakeBot
    ) -> None:
        server.fail_next(delay=4.0, drop="timeout")
        async with httpx.AsyncClient(
            transport=server.async_transport(),
            base_url=server.base_url,
            headers={"Authorization": f"Bot {bot.token}"},
        ) as http:
            with pytest.raises(httpx.ReadTimeout):
                await http.get("/bot-api/v1/me")
        assert clock.sleeps == [4.0]

    def test_injection_handle_counts_hits_and_clear_failures(
        self, server: FakeAnarchyServer, api: Api
    ) -> None:
        injection = server.fail_next(times=5)
        for _ in range(2):
            api.get("/me")
        assert injection.hits == 2
        server.clear_failures()
        ok(api.get("/me"))

    def test_injections_apply_in_order(self, server: FakeAnarchyServer, api: Api) -> None:
        server.fail_next(status=500)
        server.fail_next(status=503)
        assert [
            api.get("/me").status_code,
            api.get("/me").status_code,
            api.get("/me").status_code,
        ] == [500, 503, 200]


class TestRecording:
    def test_requests_are_recorded_with_endpoint_templates(
        self, server: FakeAnarchyServer, api: Api, bot: FakeBot, chat: FakeThread
    ) -> None:
        api.get("/me")
        api.send(chat.thread_id, content="hi")
        api.get("/nope")
        me, send, nope = server.requests
        assert (me.endpoint, me.status, me.bot_id) == ("GET /me", 200, bot.bot_id)
        assert send.endpoint == "POST /threads/:threadId/messages"
        assert send.path == f"/bot-api/v1/threads/{chat.thread_id}/messages"
        assert send.json() == {"content": "hi"}
        assert send.headers["authorization"] == f"Bot {bot.token}"
        assert send.headers["content-type"] == "application/json"
        assert (nope.endpoint, nope.status) == ("GET /bot-api/v1/nope", 404)
        assert server.last_request is nope
        assert [r.endpoint for r in server.requests_to("GET /me")] == ["GET /me"]

    def test_repr_hides_the_bearer_token(
        self, server: FakeAnarchyServer, api: Api, bot: FakeBot
    ) -> None:
        api.get("/me")
        text = repr(server.requests[0])
        assert bot.token not in text
        assert text == "RecordedRequest(GET /bot-api/v1/me -> 200)"

    def test_dropped_connections_are_recorded_with_status_zero(
        self, server: FakeAnarchyServer, api: Api
    ) -> None:
        server.fail_next(drop="reset")
        with pytest.raises(httpx.ReadError):
            api.get("/me")
        assert server.requests[-1].status == 0

    def test_binary_bodies_are_recorded_verbatim(self, server: FakeAnarchyServer, api: Api) -> None:
        from AnarchyBots.testing.factories import make_png

        png = make_png()
        api.media(png)
        assert server.requests_to("POST /media")[0].body == png

    def test_clear_and_cap(self, clock: FakeClock) -> None:
        server = FakeAnarchyServer(clock=clock, max_recorded=3)
        bot = server.create_bot()
        client = Api(server, bot)
        for _ in range(5):
            client.get("/me")
        assert len(server.requests) == 3
        server.clear_requests()
        assert server.requests == []
        client.close()

    def test_recording_can_be_disabled_for_benchmarks(self, clock: FakeClock) -> None:
        server = FakeAnarchyServer(clock=clock, max_recorded=0)
        bot = server.create_bot()
        client = Api(server, bot)
        client.get("/me")
        assert server.requests == []
        assert server.last_request is None
        client.close()
