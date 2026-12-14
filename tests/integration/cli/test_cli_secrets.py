"""Secrets must never reach stdout/stderr: success paths, error paths, hostile servers, --debug."""

from __future__ import annotations

import json
from typing import TYPE_CHECKING

import pytest

if TYPE_CHECKING:
    from conftest import World  # pragma: no cover

SUCCESS_COMMANDS = [
    ("me",),
    ("me", "--json"),
    ("threads",),
    ("threads", "--json"),
    ("capabilities",),
    ("capabilities", "--json"),
    ("doctor",),
    ("doctor", "--json"),
    ("events",),
    ("events", "--after", "0"),
    ("events", "--after", "0", "--show-content"),
    ("events", "--after", "0", "--json", "--show-content"),
    ("webhook-test", "--yes"),
    ("webhook-test", "--yes", "--json"),
    ("webhook-failures",),
    ("webhook-failures", "--json"),
]


def secrets(world: World) -> list[str]:
    return [world.bot.token, world.bot.webhook_secret]


class TestSuccessPaths:
    @pytest.mark.parametrize("argv", SUCCESS_COMMANDS, ids=[" ".join(a) for a in SUCCESS_COMMANDS])
    def test_no_secret_is_printed(self, world: World, argv: tuple[str, ...]) -> None:
        world.run("events")  # wake the queue
        world.server.say(world.thread, world.user, "!ping")
        result = world.run(*argv)
        assert result.code in {0, 1}
        for secret in secrets(world):
            assert secret not in result.both
        assert f"Bot {world.bot.token}" not in result.both

    def test_a_token_pasted_into_chat_is_scrubbed_even_with_show_content(
        self, world: World
    ) -> None:
        world.run("events")
        world.server.say(world.thread, world.user, f"oops my token is {world.bot.token} sorry")
        shown = world.run("events", "--after", "0", "--show-content")
        as_json = world.run("events", "--after", "0", "--show-content", "--json")
        assert world.bot.token not in shown.both
        assert world.bot.token not in as_json.both
        assert "***" in shown.out

    def test_a_different_token_shape_in_chat_is_scrubbed_too(self, world: World) -> None:
        world.run("events")
        world.server.say(
            world.thread, world.user, "Authorization: Bot anb_somethingelse_0123456789"
        )
        shown = world.run("events", "--after", "0", "--show-content")
        assert "anb_somethingelse_0123456789" not in shown.both


class TestErrorPaths:
    @pytest.mark.parametrize("flag", [(), ("--json",), ("--debug",), ("--json", "--debug")])
    def test_a_server_that_echoes_the_token_in_its_error_is_scrubbed(
        self, world: World, flag: tuple[str, ...]
    ) -> None:
        token = world.bot.token
        world.server.fail_next(
            "GET",
            "/me",
            status=400,
            body={
                "anarchy:statuscode": 400,
                "anarchy:timestamp": "2027-01-15T08:00:00.000Z",
                "anarchy:duration": "1",
                "anarchy:message": f"your token {token} is bad; Authorization: Bot {token}",
                "anarchy:error": "invalid_request",
                "anarchy:field": f"headers.{token}",
            },
        )
        result = world.run("me", *flag)
        assert result.code == 1
        assert token not in result.both
        assert f"Bot {token}" not in result.both

    def test_signatures_and_jwts_in_server_text_are_scrubbed(self, world: World) -> None:
        sig = "v1=" + "ab" * 32
        jwt = "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiJ4In0.c2lnbmF0dXJl"
        world.server.fail_next(
            "GET",
            "/me",
            status=400,
            body={
                "anarchy:statuscode": 400,
                "anarchy:timestamp": "2027-01-15T08:00:00.000Z",
                "anarchy:duration": "1",
                "anarchy:message": f"sig {sig} grant {jwt}",
                "anarchy:error": "invalid_request",
            },
        )
        result = world.run("me")
        assert sig not in result.both
        assert jwt not in result.both

    def test_wrong_token_is_not_echoed_in_any_mode(self, world: World) -> None:
        wrong = "anb_test_thisIsTheWrongTokenXXXXXXXX"
        for argv in (
            ("me",),
            ("me", "--json"),
            ("me", "--debug"),
            ("doctor",),
            ("events",),
            ("webhook-test", "--yes"),
        ):
            result = world.run(*argv, env={"ANARCHY_BOT_TOKEN": wrong})
            assert wrong not in result.both, argv

    def test_token_in_argv_is_rejected_and_never_echoed(self, world: World) -> None:
        for argv in (
            ("me", "--token", "anb_test_argv_secret_value"),
            ("me", "--token=anb_test_argv_secret_value"),
            ("--secret", "anb_test_argv_secret_value", "me"),
            ("me", "--password=anb_test_argv_secret_value"),
            ("me", "--webhook-secret", "anb_test_argv_secret_value"),
        ):
            result = world.run(*argv)
            assert result.code == 2, argv
            assert "anb_test_argv_secret_value" not in result.both, argv
            assert world.server.requests == []

    def test_a_secret_pasted_as_an_unknown_positional_is_not_echoed(self, world: World) -> None:
        result = world.run("me", "anb_test_positional_secret_value")
        assert result.code == 2
        assert "anb_test_positional_secret_value" not in result.both

    def test_a_secret_pasted_as_a_command_name_is_not_echoed(self, world: World) -> None:
        result = world.run("anb_test_command_secret_value")
        assert result.code == 2
        assert "anb_test_command_secret_value" not in result.both

    def test_unexpected_internal_errors_do_not_leak(self, world: World) -> None:
        token = world.bot.token

        class Exploding:
            def __enter__(self) -> Exploding:
                return self

            def __exit__(self, *_a: object) -> None:
                return None

            def me(self) -> None:
                raise RuntimeError(f"internal failure with {token} inside")

        result = world.run("me", factory=lambda *_a: Exploding(), env={"ANARCHY_BOT_TOKEN": token})
        assert result.code == 1
        assert token not in result.both
        assert "looks like a bug" in result.err
        assert "Traceback" not in result.err
        debug = world.run("me", "--debug", factory=lambda *_a: Exploding())
        assert token not in debug.both
        assert "Traceback" in debug.err

    def test_json_errors_stay_valid_json_after_scrubbing(self, world: World) -> None:
        token = world.bot.token
        world.server.fail_next(
            "GET",
            "/me",
            status=400,
            body={
                "anarchy:statuscode": 400,
                "anarchy:timestamp": "2027-01-15T08:00:00.000Z",
                "anarchy:duration": "1",
                "anarchy:message": f'quote " and {token}',
                "anarchy:error": "invalid_request",
            },
        )
        result = world.run("me", "--json")
        payload = json.loads(result.err.strip().splitlines()[-1])
        assert payload["error"]["cause"] == "invalid_request"
        assert token not in result.err
