"""The ``serve`` console: log toggles, line format, counters, scrubbing, and the setup guide text."""

from __future__ import annotations

import io
import sys
from datetime import datetime
from types import SimpleNamespace
from typing import Any

import pytest

from AnarchyBots.transport.hooks import ErrorInfo, RequestInfo, ResponseInfo
from AnarchyBots.webhook.receiver import WebhookResult
from AnarchyBots.webhook.serve import (
    DELIVERY_HINTS,
    LOG_CATEGORIES,
    ServeConsole,
    describe_missing_setup,
    render_guide,
)

NOW = datetime(2026, 12, 12, 23, 50, 1)  # noqa: DTZ001 - a fixed, naive clock reading is all the console needs


def make(**kwargs: Any) -> tuple[ServeConsole, list[str]]:
    lines: list[str] = []
    return ServeConsole(out=lines.append, clock=lambda: NOW, **kwargs), lines


def request(endpoint: str = "/threads/48213/messages", method: str = "POST") -> RequestInfo:
    return RequestInfo(
        request_id="r1",
        method=method,
        endpoint=endpoint,
        url="https://example.invalid/x",
        attempt=1,
        safety="unsafe",
        headers={},
        body_size=12,
    )


class TestLogLines:
    def test_a_line_has_the_time_a_tag_and_the_text(self) -> None:
        console, lines = make()
        console.log("webhook", "hello")
        console.log("events", "world")
        assert lines == ["23:50:01  WEBHOOK hello", "23:50:01  EVENT   world"]

    def test_a_console_can_start_with_every_log_off_and_rejects_unknown_kinds(self) -> None:
        with pytest.raises(ValueError, match="subset"):
            ServeConsole(logs=("webhook", "everything"))

    def test_say_is_always_shown_even_with_every_log_off(self) -> None:
        console, lines = make(logs=())
        console.say("setup step")
        console.log("webhook", "hidden")
        assert lines == ["setup step"]

    def test_tunnel_messages_are_never_switched_off(self) -> None:
        console, lines = make(logs=())
        console.tunnel_log("warning", "ngrok is slow")
        assert lines == ["[tunnel warning] ngrok is slow"]


class TestToggles:
    @pytest.mark.parametrize(
        ("spec", "on"),
        [
            ("off", set()),
            ("none", set()),
            ("on", set(LOG_CATEGORIES)),
            ("all", set(LOG_CATEGORIES)),
            ("", set(LOG_CATEGORIES)),
            ("api", {"api"}),
            ("webhook,events", {"webhook", "events"}),
            ("webhook events", {"webhook", "events"}),
        ],
    )
    def test_accepted_specs(self, spec: str, on: set[str]) -> None:
        console, lines = make()
        console.set_logs(spec)
        for category in LOG_CATEGORIES:
            console.log(category, "x")
        assert len(lines) == len(on)
        assert {tag.lower() for line in lines for tag in line.split()[1:2]} == {
            c if c != "events" else "event" for c in on
        }

    def test_one_kind_can_be_switched_off_and_on_without_touching_the_others(self) -> None:
        console, lines = make()
        console.set_logs("api off")
        console.log("api", "a")
        console.log("webhook", "w")
        assert [line.split()[1] for line in lines] == ["WEBHOOK"]
        console.set_logs("api on")
        console.log("api", "a")
        assert lines[-1].split()[1] == "API"

    def test_unknown_words_are_refused_with_the_accepted_ones_listed(self) -> None:
        console, _ = make()
        with pytest.raises(ValueError, match="unknown log setting") as excinfo:
            console.set_logs("verbose")
        assert "webhook, events, api" in str(excinfo.value)
        with pytest.raises(ValueError, match="unknown log setting"):
            console.set_logs("api maybe")

    def test_state_text_tells_what_is_on(self) -> None:
        console, _ = make()
        assert "all on" in console.logs_state()
        console.set_logs("off")
        assert "all OFF" in console.logs_state()
        assert "logs on` to turn" in console.logs_state()
        console.set_logs("webhook")
        assert console.logs_state() == "logs on: webhook | off: events, api"


class TestWebhookLines:
    def test_accepted_delivery(self) -> None:
        console, lines = make()
        result = WebhookResult(
            status=200, action="accepted", event_id="7c8d9e0f-1a2b-4c3d-8e4f-000000000001"
        )
        console.on_webhook("POST", "/hook", result, 3.4)
        assert lines == ["23:50:01  WEBHOOK <- POST /hook 200 accepted id=7c8d9e0f (3 ms)"]
        assert console.counts["webhook_accepted"] == 1

    def test_rejected_delivery_shows_the_internal_reason(self) -> None:
        console, lines = make()
        result = WebhookResult(status=401, action="rejected", reason="bad_signature")
        console.on_webhook("POST", "/hook", result, 0.2)
        assert "401 rejected reason=bad_signature" in lines[0]
        assert console.counts["webhook_rejected"] == 1

    def test_control_characters_in_the_path_cannot_reach_the_terminal(self) -> None:
        console, lines = make()
        console.on_webhook(
            "POST", "/hook\x1b[31m" + chr(0x202E), WebhookResult(status=401, action="rejected"), 1
        )
        assert "\x1b" not in lines[0]
        assert chr(0x202E) not in lines[0]


class TestEventLines:
    def event(self, **extra: Any) -> Any:
        message = SimpleNamespace(content="my secret chat text")
        return SimpleNamespace(
            type="message",
            thread_id="48213",
            command=SimpleNamespace(name="ping"),
            message=message,
            **extra,
        )

    def test_chat_text_is_hidden_by_default(self) -> None:
        console, lines = make()
        console.on_event(self.event())
        assert lines == ["23:50:01  EVENT   handled message thread=48213 cmd=ping"]
        assert "secret" not in lines[0]
        assert console.counts["events"] == 1

    def test_chat_text_is_shown_only_when_asked(self) -> None:
        console, lines = make(show_content=True)
        console.on_event(self.event())
        assert "text=my secret chat text" in lines[0]

    def test_unknown_shapes_do_not_break_the_log(self) -> None:
        console, lines = make()
        console.on_event(SimpleNamespace())
        assert lines[0].endswith("handled event")


class TestApiLines:
    def test_a_response_line_and_counters(self) -> None:
        console, lines = make()
        hooks = console.transport_hooks
        hooks.on_response[0](
            ResponseInfo(request=request(), http_status=200, headers={}, duration=0.084)
        )
        hooks.on_response[0](
            ResponseInfo(
                request=request(),
                http_status=429,
                headers={},
                duration=0.01,
                will_retry=True,
                retry_delay=2.0,
            )
        )
        assert lines[0] == "23:50:01  API     -> POST /threads/48213/messages 200 (84 ms)"
        assert "429 (10 ms) - retrying in 2.0 s" in lines[1]
        assert console.counts["api_ok"] == 1
        assert console.counts["api_failed"] == 1

    def test_the_method_is_not_repeated_when_the_endpoint_label_already_has_it(self) -> None:
        console, lines = make()
        info = ResponseInfo(
            request=request("POST /events/test"), http_status=200, headers={}, duration=0.0
        )
        console.transport_hooks.on_response[0](info)
        assert lines[0] == "23:50:01  API     -> POST /events/test 200 (0 ms)"

    def test_an_error_line_never_shows_more_than_the_redacted_message(self) -> None:
        console, lines = make()
        info = ErrorInfo(
            request=request(),
            error=RuntimeError("x"),
            error_type="NetworkError",
            message="connection reset",
            duration=0.1,
            will_retry=True,
            reason="network",
        )
        console.transport_hooks.on_error[0](info)
        assert "FAILED NetworkError: connection reset - will retry" in lines[0]


class TestStatusAndScrubbing:
    def test_status_lines_count_everything(self) -> None:
        console, _ = make()
        console.on_webhook("POST", "/hook", WebhookResult(status=200, action="accepted"), 1)
        console.on_webhook("POST", "/hook", WebhookResult(status=200, action="duplicate"), 1)
        console.on_webhook("POST", "/hook", WebhookResult(status=401, action="rejected"), 1)
        text = "\n".join(console.status_lines())
        assert "1 accepted, 1 duplicates, 1 rejected, 0 failed" in text
        assert "uptime" in text

    def test_the_default_output_scrubs_registered_secrets(
        self, capsys: pytest.CaptureFixture[str]
    ) -> None:
        console = ServeConsole(secrets=["whsec_this_is_a_secret_value"])
        console.add_secret("another-secret-value")
        console.say("see whsec_this_is_a_secret_value and another-secret-value")
        out = capsys.readouterr().out
        assert "whsec_this_is_a_secret_value" not in out
        assert "another-secret-value" not in out
        assert "***" in out


class TestGuide:
    def guide(self, **kwargs: Any) -> str:
        defaults: dict[str, Any] = {
            "local_url": "http://127.0.0.1:8080/hook",
            "public_url": "https://abcd.ngrok-free.app/hook",
            "tunnel_name": "ngrok",
        }
        return "\n".join(render_guide(**{**defaults, **kwargs}))

    def test_the_public_url_and_the_numbered_steps_are_always_shown(self) -> None:
        text = self.guide(inspector_url="http://127.0.0.1:4040")
        assert "https://abcd.ngrok-free.app/hook" in text
        for step in (
            "1. Open the Anarchy app",
            "2. The webhook secret",
            "3. Type  test",
            "4. Done.",
        ):
            assert step in text
        assert "[ok] Local server listening on http://127.0.0.1:8080/hook" in text
        assert "[ok] Public tunnel online (ngrok)" in text
        assert "http://127.0.0.1:4040" in text

    def test_without_a_tunnel_the_guide_explains_how_to_get_a_public_url(self) -> None:
        text = self.guide(public_url=None, tunnel_name=None)
        assert "No tunnel" in text
        assert "reachable from the internet over https" in text
        assert "YOUR PUBLIC WEBHOOK URL" not in text

    def test_it_says_whether_keyboard_commands_are_available(self) -> None:
        assert "Type  help" in self.guide()
        assert "No keyboard input attached" in self.guide(interactive=False)


class TestMissingSetupHelp:
    def lines(self, tunnel: bool = True) -> str:
        missing = [("Bot token", "ANARCHY_BOT_TOKEN"), ("ngrok authtoken", "NGROK_AUTHTOKEN")]
        return "\n".join(describe_missing_setup(missing, tunnel=tunnel))

    def test_every_missing_item_is_named_with_its_variable_and_where_to_get_it(self) -> None:
        text = self.lines()
        assert "Bot token  (variable ANARCHY_BOT_TOKEN)" in text
        assert "ngrok authtoken  (variable NGROK_AUTHTOKEN)" in text
        assert "https://dashboard.ngrok.com/get-started/your-authtoken" in text

    def test_the_commands_for_every_kind_of_device_are_shown(self) -> None:
        text = self.lines()
        assert '$env:ANARCHY_BOT_TOKEN = "paste-here"' in text
        assert "set ANARCHY_BOT_TOKEN=paste-here" in text
        assert 'export ANARCHY_BOT_TOKEN="paste-here"' in text
        assert "Termux" in text
        assert "--prompt-secrets" in text

    def test_ngrok_notes_only_appear_when_ngrok_was_chosen(self) -> None:
        assert "downloads the ngrok program" in self.lines(tunnel=True)
        assert "downloads the ngrok program" not in self.lines(tunnel=False)


def test_delivery_hints_cover_every_documented_failure_reason() -> None:
    assert set(DELIVERY_HINTS) == {"http_error", "timeout", "network", "busy", "url_rejected"}


class Terminal(io.StringIO):
    def isatty(self) -> bool:
        return True


class TestCommunityAndUpdates:
    def guide(self, **kwargs: Any) -> str:
        defaults: dict[str, Any] = {
            "local_url": "http://127.0.0.1:8080/hook",
            "public_url": "https://abcd.ngrok-free.app/hook",
            "tunnel_name": "ngrok",
        }
        return "\n".join(render_guide(**{**defaults, **kwargs}))

    def test_the_discord_link_is_always_in_the_banner(self) -> None:
        assert "Questions or ideas? Join our Discord: https://discord.gg/MMsv3MesK" in self.guide()
        assert "Join our Discord" in self.guide(public_url=None, tunnel_name=None)

    def test_a_given_link_and_update_notice_are_shown(self) -> None:
        text = self.guide(
            community_url="https://discord.gg/Other1",
            update_notice="Update available: 0.3.0 -> 0.3.1.",
        )
        assert "https://discord.gg/Other1" in text
        assert "Update available: 0.3.0 -> 0.3.1." in text

    def test_no_update_line_by_default(self) -> None:
        assert "Update available" not in self.guide()

    def test_the_lookup_only_happens_on_a_terminal(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from AnarchyBots import _updates
        from AnarchyBots.webhook import serve

        monkeypatch.setattr(
            _updates, "latest_release", lambda _env, **_kw: _updates.Release("99.0.0")
        )
        monkeypatch.setattr(sys, "stderr", io.StringIO())
        assert serve._update_notice() is None
        monkeypatch.setattr(sys, "stderr", Terminal())
        assert "Update available" in (serve._update_notice() or "")
        monkeypatch.setattr(_updates, "latest_release", lambda _env, **_kw: None)
        assert serve._update_notice() is None
