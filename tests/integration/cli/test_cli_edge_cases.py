"""Remaining CLI branches: webhook health wording, rarer event rows, doctor variants, entry points."""

from __future__ import annotations

import json
import runpy
import sys
from typing import TYPE_CHECKING, Any

import pytest

from AnarchyBot.cli import _commands
from AnarchyBot.cli.app import _exit_status
from AnarchyBot.models import BotIdentity

if TYPE_CHECKING:
    from conftest import World  # pragma: no cover


def identity(*, webhook_url: str | None, webhook: dict[str, Any] | None) -> BotIdentity:
    bot = {
        "botId": "6f1c2b9e-3d4a-4e5f-8a7b-1c2d3e4f5a6b",
        "uid": "b0715e2c-8a3f-4c6d-9e1b-2a3c4d5e6f70",
        "name": "DJ",
        "webhookUrl": webhook_url,
        "status": 0,
        "kind": "developer",
        "eventsMode": "webhook" if webhook_url else "polling",
    }
    return BotIdentity.from_wire(
        {"bot": bot, "threadIds": [], "threadList": [], "webhook": webhook}
    )


class TestWebhookText:
    def test_no_webhook(self) -> None:
        assert _commands._webhook_text(identity(webhook_url=None, webhook=None)) == (
            "none (events by polling)"
        )

    def test_url_without_health(self) -> None:
        text = _commands._webhook_text(
            identity(webhook_url="https://h.example.org/secret", webhook=None)
        )
        assert text == "https://h.example.org/..."

    def test_health_without_url(self) -> None:
        health = {"paused": False, "failureStreak": 0}
        assert (
            _commands._webhook_text(identity(webhook_url=None, webhook=health))
            == "configured, active, failure streak 0"
        )

    def test_paused_with_a_reason(self) -> None:
        health = {"paused": True, "failureStreak": 10, "lastFailureReason": "http_error"}
        text = _commands._webhook_text(
            identity(webhook_url="https://h.example.org/x", webhook=health)
        )
        assert (
            text == "https://h.example.org/..., PAUSED, failure streak 10, last failure: http_error"
        )


class TestEventRows:
    def test_room_kicked_and_thread_added(self, world: World) -> None:
        world.run("events")
        world.server.push_event(world.bot, "room.kicked", thread=world.thread, retryAfter=1800)
        world.server.push_event(world.bot, "thread.added", thread=world.thread)
        text = world.run("events", "--after", "0").out
        assert "room.kicked" in text
        assert "retryAfter=1800" in text
        assert "thread.added" in text
        assert "title=General" in text

    def test_room_join_shows_the_user_but_not_the_nickname_by_default(self, world: World) -> None:
        world.run("events")
        world.server.push_event(
            world.bot,
            "room.join",
            thread=world.thread,
            user={"uid": "0a1b2c3d-4e5f-4a6b-8c7d-9e0f1a2b3c4d", "nickname": "Ana"},
            speaker=False,
        )
        hidden = world.run("events", "--after", "0").out
        shown = world.run("events", "--after", "0", "--show-content").out
        assert "user=0a1b2c3d" in hidden
        assert "nick=" not in hidden
        assert "nick=Ana" in shown

    def test_a_user_without_an_uid_is_tolerated(self) -> None:
        row = _commands._event_row({"type": "x", "user": {"nickname": "n"}}, show_content=False)
        assert row[1] == "x"
        assert "user=" not in row[3]

    def test_rows_always_have_four_columns(self) -> None:
        assert len(_commands._event_row({}, show_content=True)) == 4
        assert _commands._event_row({}, show_content=False)[0] == "-"


class TestDoctorVariants:
    def test_failure_streak_without_pause_is_a_warning(self, world: World) -> None:
        world.server.set_webhook(
            world.bot, "https://hooks.example.org/h", handler=lambda _b, _h: 500
        )
        for _ in range(3):
            world.server.say(world.thread, world.user, "x")
        data = json.loads(world.run("doctor", "--json").out)
        webhook = next(c for c in data["checks"] if c["name"] == "webhook")
        assert webhook["status"] == "warn"
        assert "failure(s) in a row" in webhook["detail"]
        assert data["ok"] is True

    def test_healthy_webhook(self, world: World) -> None:
        world.server.set_webhook(
            world.bot, "https://hooks.example.org/h", handler=lambda _b, _h: 200
        )
        world.server.say(world.thread, world.user, "x")
        data = json.loads(world.run("doctor", "--json").out)
        webhook = next(c for c in data["checks"] if c["name"] == "webhook")
        assert webhook["status"] == "ok"
        assert "hooks.example.org/..." in webhook["detail"]

    def test_missing_optional_extras_are_informational(
        self, world: World, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(_commands, "_module_available", lambda _name: False)
        result = world.run("doctor", "--json")
        data = json.loads(result.out)
        extras = [c for c in data["checks"] if c["name"].startswith("extra [")]
        assert extras
        assert {c["status"] for c in extras} == {"info"}
        assert 'pip install "anarchy-bot-sdk[redis]"' in " ".join(c["detail"] for c in extras)
        assert data["ok"] is True

    def test_module_probe_survives_broken_importers(self, monkeypatch: pytest.MonkeyPatch) -> None:
        import importlib.util

        def broken(_name: str) -> Any:
            raise ValueError("spec is None")

        monkeypatch.setattr(importlib.util, "find_spec", broken)
        assert _commands._module_available("anything") is False

    def test_a_bad_config_fails_the_check_but_the_other_checks_still_run(
        self, world: World
    ) -> None:
        result = world.run("doctor", "--json", "--base-url", "https://elsewhere.example.org")
        data = json.loads(result.out)
        statuses = {c["name"]: c["status"] for c in data["checks"]}
        assert result.code == 1
        assert statuses["config"] == "fail"
        assert statuses["api"] == "skip"
        assert statuses["python"] == "ok"
        assert world.server.requests == []

    def test_an_invalid_config_value_fails_the_check(self, world: World, tmp_path: Any) -> None:
        path = tmp_path / "bad.toml"
        path.write_text("[retry]\nmax_attempts = 0\n", encoding="utf-8")
        data = json.loads(world.run("doctor", "--json", "--config", str(path)).out)
        config = next(c for c in data["checks"] if c["name"] == "config")
        assert config["status"] == "fail"
        assert "max_attempts" in config["detail"]

    def test_a_malformed_token_fails_the_token_check_without_echoing_it(self, world: World) -> None:
        result = world.run("doctor", "--json", env={"ANARCHY_BOT_TOKEN": "has a space"})
        data = json.loads(result.out)
        token = next(c for c in data["checks"] if c["name"] == "token")
        assert token["status"] == "fail"
        assert "has a space" not in result.out

    def test_an_unusual_token_shape_is_only_advisory(self, world: World) -> None:
        odd = world.server.create_bot(name="Odd", token="custom-token-format-123456")
        data = json.loads(world.run("doctor", "--json", env={"ANARCHY_BOT_TOKEN": odd.token}).out)
        token = next(c for c in data["checks"] if c["name"] == "token")
        assert token["status"] == "ok"
        assert "unusual shape" in token["detail"]
        assert "custom-token-format-123456" not in json.dumps(data)

    def test_doctor_does_not_use_the_cached_identity_for_a_second_request(
        self, world: World
    ) -> None:
        world.run("doctor")
        assert [r.endpoint for r in world.server.requests] == ["GET /me"]


class TestEntryPoints:
    @pytest.mark.parametrize("module", ["AnarchyBot", "AnarchyBot.cli"])
    def test_python_dash_m(
        self, module: str, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        monkeypatch.setattr(sys, "argv", [module, "--version"])
        with pytest.raises(SystemExit) as info:
            runpy.run_module(module, run_name="__main__")
        assert info.value.code == 0
        assert "anarchy-bot-sdk" in capsys.readouterr().out

    @pytest.mark.parametrize(("code", "expected"), [(None, 0), (0, 0), (2, 2), ("message", 1)])
    def test_exit_status_normalisation(self, code: object, expected: int) -> None:
        assert _exit_status(code) == expected
