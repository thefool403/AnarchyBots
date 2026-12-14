"""``anarchy-bot webhook-test``: the one command with an external effect needs explicit consent."""

from __future__ import annotations

import json
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from conftest import World  # pragma: no cover


def posts(world: World) -> list[str]:
    return [r.endpoint for r in world.server.requests if r.endpoint == "POST /events/test"]


class TestConsent:
    def test_refuses_without_yes_when_not_interactive(self, world: World) -> None:
        result = world.run("webhook-test")
        assert result.code == 2
        assert "pass --yes" in result.err
        assert posts(world) == []
        assert world.server.requests == []  # nothing at all was sent

    def test_the_notice_says_what_will_happen_before_anything_is_sent(self, world: World) -> None:
        result = world.run("webhook-test")
        assert "POST /events/test" in result.err
        assert "ping" in result.err
        assert "polling queue" in result.err
        assert "bot-test" in result.err

    def test_yes_sends_exactly_one_request(self, world: World) -> None:
        result = world.run("webhook-test", "--yes")
        assert result.code == 0, result.err
        assert posts(world) == ["POST /events/test"]
        assert "OK" in result.out
        assert "queue" in result.out

    def test_interactive_yes(self, world: World) -> None:
        questions: list[str] = []

        def confirm(question: str) -> bool:
            questions.append(question)
            return True

        result = world.run("webhook-test", tty=True, confirm=confirm)
        assert result.code == 0, result.err
        assert questions == ["Send the test event?"]
        assert len(posts(world)) == 1

    def test_interactive_no(self, world: World) -> None:
        result = world.run("webhook-test", tty=True, confirm=lambda _q: False)
        assert result.code == 2
        assert posts(world) == []

    def test_default_prompt_reads_stdin(self, world: World) -> None:
        result = world.run("webhook-test", tty=True, stdin="y\n")
        assert result.code == 0, result.err
        assert "Send the test event? [y/N]" in result.err
        assert len(posts(world)) == 1

    def test_default_prompt_defaults_to_no(self, world: World) -> None:
        result = world.run("webhook-test", tty=True, stdin="\n")
        assert result.code == 2
        assert posts(world) == []

    def test_a_confirm_callback_is_ignored_when_stdin_is_not_a_terminal(self, world: World) -> None:
        # piping `yes |` must not count as consent: only --yes or a real terminal does
        result = world.run("webhook-test", confirm=lambda _q: True, stdin="y\n")
        assert result.code == 2
        assert posts(world) == []

    def test_bad_configuration_is_reported_before_asking_anything(self, world: World) -> None:
        asked: list[str] = []
        result = world.run(
            "webhook-test",
            "--base-url",
            "https://elsewhere.example.org",
            tty=True,
            confirm=lambda q: asked.append(q) or True,
        )
        assert result.code == 2
        assert asked == []
        assert world.server.requests == []

    def test_missing_token_is_a_usage_error_and_sends_nothing(self, world: World) -> None:
        result = world.run("webhook-test", "--yes", env={})
        assert result.code == 2
        assert world.server.requests == []


class TestOutcomes:
    def test_successful_webhook_delivery(self, world: World) -> None:
        world.server.set_webhook(
            world.bot, "https://hooks.example.org/h", handler=lambda _b, _h: 200
        )
        result = world.run("webhook-test", "--yes")
        assert result.code == 0, result.err
        assert "webhook" in result.out
        assert "OK" in result.out

    def test_http_error_from_your_server(self, world: World) -> None:
        world.server.set_webhook(
            world.bot, "https://hooks.example.org/h", handler=lambda _b, _h: 500
        )
        result = world.run("webhook-test", "--yes")
        assert result.code == 1
        assert "FAILED" in result.out
        assert "http_error" in result.out
        assert "500" in result.out
        assert "hint:" in result.err
        assert "HTTP error" in result.err

    def test_timeout(self, world: World) -> None:
        def slow(_body: bytes, _headers: object) -> int:
            raise TimeoutError

        world.server.set_webhook(world.bot, "https://hooks.example.org/h", handler=slow)
        result = world.run("webhook-test", "--yes")
        assert result.code == 1
        assert "timeout" in result.out
        assert "5 s" in result.err

    def test_network_failure(self, world: World) -> None:
        def down(_body: bytes, _headers: object) -> int:
            raise OSError

        world.server.set_webhook(world.bot, "https://hooks.example.org/h", handler=down)
        result = world.run("webhook-test", "--yes")
        assert result.code == 1
        assert "network" in result.out

    def test_json_output_and_failure_exit_code(self, world: World) -> None:
        world.server.set_webhook(
            world.bot, "https://hooks.example.org/h", handler=lambda _b, _h: 500
        )
        result = world.run("webhook-test", "--yes", "--json")
        data = json.loads(result.out)
        assert result.code == 1
        assert data["delivery"]["ok"] is False
        assert data["delivery"]["reason"] == "http_error"
        assert data["event"]["type"] == "ping"

    def test_json_success(self, world: World) -> None:
        data = json.loads(world.run("webhook-test", "--yes", "--json").out)
        assert data["delivery"]["ok"] is True
        assert data["delivery"]["via"] == "queue"

    def test_the_ping_is_visible_in_the_queue_when_there_is_no_webhook(self, world: World) -> None:
        world.run("events")  # wake the queue
        assert world.run("webhook-test", "--yes").code == 0
        page = json.loads(world.run("events", "--after", "0", "--json").out)
        assert [e["type"] for e in page["events"]] == ["ping"]

    def test_api_error_is_reported(self, world: World) -> None:
        result = world.run(
            "webhook-test", "--yes", env={"ANARCHY_BOT_TOKEN": "anb_test_nopenopenopenope"}
        )
        assert result.code == 1
        assert "invalid_token" in result.err
