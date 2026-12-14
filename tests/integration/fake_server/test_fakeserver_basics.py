"""Authentication, envelope, routing and generic request validation of the fake API."""

from __future__ import annotations

import re
from typing import TYPE_CHECKING

import httpx
import pytest
from fakeserver_helpers import Api, err, ok

from AnarchyBots.testing._spec import ERROR_TABLE

if TYPE_CHECKING:
    from AnarchyBots.testing import FakeAnarchyServer, FakeBot, FakeThread

pytestmark = pytest.mark.integration

ISO_RE = re.compile(r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\.\d{3}Z$")


class TestAuthentication:
    def test_missing_header_is_invalid_token(self, server: FakeAnarchyServer, bot: FakeBot) -> None:
        anon = Api(server, None)
        body = err(anon.get("/me"), "invalid_token", status=401)
        assert body["anarchy:statuscode"] == 401
        assert body["anarchy:message"] == "Invalid bot token"
        anon.close()

    @pytest.mark.parametrize("header", ["Bearer abc", "Bot", "Bot ", "Basic Zm9v", "bot"])
    def test_wrong_scheme_or_empty_token(self, server: FakeAnarchyServer, header: str) -> None:
        anon = Api(server, None)
        res = anon.get("/me", headers={"Authorization": header})
        err(res, "invalid_token", status=401)
        anon.close()

    def test_unknown_token(self, server: FakeAnarchyServer) -> None:
        api = Api(server, None, token="anb_test_nope")
        err(api.get("/me"), "invalid_token", status=401)
        api.close()

    def test_scheme_is_case_insensitive(self, server: FakeAnarchyServer, bot: FakeBot) -> None:
        anon = Api(server, None)
        res = anon.get("/me", headers={"Authorization": f"bot {bot.token}"})
        ok(res)
        anon.close()

    def test_revoked_bot_token_stops_working(
        self, server: FakeAnarchyServer, bot: FakeBot, api: Api
    ) -> None:
        ok(api.get("/me"))
        server.revoke(bot)
        err(api.get("/me"), "invalid_token", status=401)

    def test_rotating_the_token_invalidates_the_old_one(
        self, server: FakeAnarchyServer, bot: FakeBot, api: Api
    ) -> None:
        old = bot.token
        new = server.rotate_token(bot)
        assert new != old
        err(api.get("/me"), "invalid_token")  # api still holds the old token
        fresh = Api(server, bot)
        ok(fresh.get("/me"))
        fresh.close()

    def test_tokens_are_isolated_between_bots(
        self, server: FakeAnarchyServer, chat: FakeThread
    ) -> None:
        bots = [server.create_bot(name=f"bot{i}") for i in range(20)]
        assert len({b.token for b in bots}) == 20
        for b in bots:
            client = Api(server, b)
            assert ok(client.get("/me"))["bot"]["botId"] == b.bot_id
            client.close()

    def test_repr_never_shows_the_token(self, bot: FakeBot) -> None:
        assert bot.token not in repr(bot)
        assert bot.webhook_secret is not None
        assert bot.webhook_secret not in repr(bot)


class TestEnvelope:
    def test_success_envelope(self, api: Api) -> None:
        body = ok(api.get("/me"))
        assert ISO_RE.match(body["anarchy:timestamp"])
        assert isinstance(body["anarchy:duration"], str)
        assert body["anarchy:duration"].isdigit()
        assert "anarchy:error" not in body

    def test_error_envelope(self, api: Api) -> None:
        res = api.get("/threads/99999")
        body = err(res, "chat_not_found", status=404)
        assert body["anarchy:statuscode"] == 3206
        assert body["anarchy:message"] == "Chat not found"
        assert ISO_RE.match(body["anarchy:timestamp"])
        assert "anarchy:field" not in body

    def test_content_type_is_json(self, api: Api) -> None:
        assert api.get("/me").headers["content-type"].startswith("application/json")

    @pytest.mark.parametrize("cause", sorted(ERROR_TABLE))
    def test_every_documented_cause_has_its_status_code_and_message(
        self, server: FakeAnarchyServer, api: Api, cause: str
    ) -> None:
        server.fail_next(cause=cause)
        res = api.get("/me")
        row = ERROR_TABLE[cause]
        body = err(res, cause, status=row.http_status)
        assert body["anarchy:statuscode"] == row.code
        assert body["anarchy:message"] == row.message
        if row.http_status == 503:
            assert res.headers["retry-after"] == "1"

    def test_same_status_code_different_causes(self) -> None:
        """Upstream: ``room_not_found``/``room_kicked``/``too_many_rooms`` all use 3216."""
        codes = {
            c: ERROR_TABLE[c].code for c in ("room_not_found", "room_kicked", "too_many_rooms")
        }
        assert set(codes.values()) == {3216}


class TestRoutingAndValidation:
    def test_unknown_route_is_not_found(self, api: Api) -> None:
        err(api.get("/nope"), "not_found", status=404)

    def test_wrong_method_is_not_found(self, api: Api) -> None:
        err(api.delete("/me"), "not_found", status=404)

    def test_outside_the_api_prefix(self, server: FakeAnarchyServer, bot: FakeBot) -> None:
        resp = server.handle("GET", "/me", {"authorization": f"Bot {bot.token}"})
        assert resp.status == 404
        assert resp.json()["anarchy:error"] == "not_found"

    def test_trailing_slash_is_a_different_route(self, api: Api) -> None:
        err(api.get("/me/"), "not_found")

    def test_non_numeric_thread_id(self, api: Api) -> None:
        body = err(api.get("/threads/abc"), "invalid_request", status=400)
        assert body["anarchy:field"] == "path.threadId"

    def test_encoded_path_traversal_is_rejected(self, api: Api) -> None:
        err(api.get("/threads/1%2F..%2Fme"), "invalid_request")

    def test_json_endpoints_need_a_json_content_type(self, api: Api) -> None:
        body = err(api.patch("/me", content=b"{}"), "invalid_request")
        assert body["anarchy:field"] == "header.content-type"

    def test_malformed_json_names_the_body(self, api: Api) -> None:
        res = api.patch("/me", content=b'{"name":', headers={"Content-Type": "application/json"})
        assert err(res, "invalid_request")["anarchy:field"] == "body"

    def test_json_body_must_be_an_object(self, api: Api) -> None:
        assert err(api.patch("/me", json=[1, 2]), "invalid_request")["anarchy:field"] == "body"

    def test_json_over_one_megabyte(self, api: Api) -> None:
        res = api.patch("/me", json={"bio": "x" * (1024 * 1024 + 10)})
        err(res, "payload_too_large", status=413)

    def test_unknown_body_fields_are_ignored(self, api: Api) -> None:
        body = ok(api.patch("/me", json={"somethingNew": True}))
        assert "profile" in body

    def test_duration_is_a_digit_string_even_when_slow(self, api: Api) -> None:
        for _ in range(3):
            assert ok(api.get("/me"))["anarchy:duration"].isdigit()


class TestHttpTransports:
    def test_sync_and_async_transports_share_state(
        self, server: FakeAnarchyServer, bot: FakeBot
    ) -> None:
        import asyncio

        async def run() -> str:
            async with httpx.AsyncClient(
                transport=server.async_transport(),
                base_url=server.base_url,
                headers={"Authorization": f"Bot {bot.token}"},
            ) as http:
                res = await http.patch("/bot-api/v1/me", json={"name": "Async name"})
                return str(res.json()["bot"]["name"])

        assert asyncio.run(run()) == "Async name"
        sync = Api(server, bot)
        assert ok(sync.get("/me"))["bot"]["name"] == "Async name"
        sync.close()

    def test_query_string_and_binary_body_reach_the_core(
        self, server: FakeAnarchyServer, api: Api
    ) -> None:
        api.get("/events", params={"after": "0", "limit": "5", "types": "message,ping"})
        last = server.last_request
        assert last is not None
        assert last.query == {"after": "0", "limit": "5", "types": "message,ping"}
        assert last.endpoint == "GET /events"
