"""``anarchy-bot serve``: secrets, the ngrok choice, setup guidance and wiring (server and tunnel are stubs)."""

# ruff: noqa: PT018

from __future__ import annotations

import io
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any

import pytest

from AnarchyBots.cli import main

if TYPE_CHECKING:
    from AnarchyBots.webhook.serve import ServeConsole

TOKEN = "anb_test_stubstubstubstub"
SECRET = "whsec_test_synthetic_0123456789"
NGROK = "2abcDEFghiJKLmnoPQRstuVWXyz_0123456789abcdefghijkl"
ALL = {"ANARCHY_BOT_TOKEN": TOKEN, "ANARCHY_WEBHOOK_SECRET": SECRET, "NGROK_AUTHTOKEN": NGROK}


class Terminal(io.StringIO):
    """A stdin that claims to be a keyboard."""

    def isatty(self) -> bool:
        return True


class StubBot:
    def __init__(self) -> None:
        self.closed = False

    async def __aenter__(self) -> StubBot:
        return self

    async def __aexit__(self, *_exc: object) -> None:
        self.closed = True


class Harness:
    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.served: list[dict[str, Any]] = []
        self.tunnels: list[dict[str, Any]] = []
        self.factory_calls: list[tuple[Any, ...]] = []
        self.bot = StubBot()
        self.raises: BaseException | None = None

        async def fake_serve(bot: Any, **kwargs: Any) -> None:
            self.served.append({"bot": bot, **kwargs})
            if self.raises is not None:
                raise self.raises

        def fake_tunnel(**options: Any) -> Any:
            self.tunnels.append(options)
            return SimpleNamespace(name="ngrok", options=options)

        monkeypatch.setattr("AnarchyBots.cli._commands.serve_webhook", fake_serve)
        monkeypatch.setattr("AnarchyBots.cli._commands._make_ngrok_tunnel", fake_tunnel)

    def run(
        self,
        *argv: str,
        environ: dict[str, str] | None = None,
        stdin: io.StringIO | None = None,
        prompt: Any = None,
    ) -> tuple[int, str, str]:
        out, err = io.StringIO(), io.StringIO()

        def factory(*args: Any) -> StubBot:
            self.factory_calls.append(args)
            return self.bot

        code = main(
            ["serve", *argv],
            stdout=out,
            stderr=err,
            stdin=stdin if stdin is not None else io.StringIO(),
            environ=ALL if environ is None else environ,
            prompt_secret=prompt,
            async_client_factory=factory,  # type: ignore[arg-type]
        )
        return code, out.getvalue(), err.getvalue()


@pytest.fixture
def cli(monkeypatch: pytest.MonkeyPatch) -> Harness:
    return Harness(monkeypatch)


class TestMissingSetupIsExplainedAllAtOnce:
    def test_nothing_set_lists_every_item_with_how_to_get_and_set_it(self, cli: Harness) -> None:
        code, out, err = cli.run("--tunnel", "ngrok", environ={})
        assert code == 2
        assert out == ""
        assert "SETUP REQUIRED" in err
        for label, env in (
            ("Bot token", "ANARCHY_BOT_TOKEN"),
            ("Webhook secret", "ANARCHY_WEBHOOK_SECRET"),
            ("ngrok authtoken", "NGROK_AUTHTOKEN"),
        ):
            assert f"{label}  (variable {env})" in err
        assert "PowerShell" in err and "Termux" in err and "--prompt-secrets" in err
        assert "dashboard.ngrok.com" in err
        assert cli.served == []

    def test_only_what_is_missing_is_listed(self, cli: Harness) -> None:
        env = {k: v for k, v in ALL.items() if k != "NGROK_AUTHTOKEN"}
        code, _, err = cli.run("--tunnel", "ngrok", environ=env)
        assert code == 2
        assert "ngrok authtoken  (variable NGROK_AUTHTOKEN)" in err
        assert "Bot token  (variable" not in err
        assert "Webhook secret  (variable" not in err

    def test_without_a_tunnel_the_ngrok_token_is_not_needed(self, cli: Harness) -> None:
        env = {k: v for k, v in ALL.items() if k != "NGROK_AUTHTOKEN"}
        code, _, _ = cli.run("--tunnel", "none", environ=env)
        assert code == 0
        assert cli.served[0]["tunnel"] is None
        assert cli.tunnels == []

    def test_custom_variable_names_are_used_and_validated(self, cli: Harness) -> None:
        env = {"MY_BOT": TOKEN, "MY_HOOK": SECRET, "MY_NGROK": NGROK}
        code, _, _ = cli.run(
            "--tunnel", "ngrok", "--token-env", "MY_BOT", "--webhook-secret-env", "MY_HOOK",
            "--ngrok-token-env", "MY_NGROK", environ=env,
        )  # fmt: skip
        assert code == 0
        code, _, err = cli.run("--webhook-secret-env", "not a name", environ=ALL)
        assert code == 2
        assert "NAME" in err


class TestSecretsNeverLeak:
    def test_no_output_contains_a_secret_on_success_or_failure(self, cli: Harness) -> None:
        for argv, env in (
            (["--tunnel", "ngrok"], ALL),
            (["--tunnel", "ngrok"], {"ANARCHY_BOT_TOKEN": TOKEN}),
            (["--tunnel", "none", "--logs", "bogus"], ALL),
        ):
            _, out, err = cli.run(*argv, environ=env)
            for secret in (TOKEN, SECRET, NGROK):
                assert secret not in out + err

    @pytest.mark.parametrize(
        "flag",
        [
            "--ngrok-token=hunter2hunter2",
            "--ngrok-authtoken=hunter2hunter2",
            "--authtoken=hunter2hunter2",
            "--webhook-secret=hunter2hunter2",
        ],
    )
    def test_secret_flags_are_refused_and_never_echoed(self, cli: Harness, flag: str) -> None:
        code, _, err = cli.run(flag)
        assert code == 2
        assert "hunter2hunter2" not in err
        assert "never be passed as command-line arguments" in err
        assert "NGROK_AUTHTOKEN" in err
        assert cli.served == []


class TestPromptSecrets:
    def test_hidden_prompts_fill_in_missing_secrets_on_a_terminal(self, cli: Harness) -> None:
        asked: list[str] = []
        answers = {"Bot token": TOKEN, "Webhook secret": SECRET, "ngrok authtoken": NGROK}

        def prompt(question: str) -> str:
            asked.append(question)
            return next(v for k, v in answers.items() if question.startswith(k))

        code, _, _ = cli.run(
            "--tunnel", "ngrok", "--prompt-secrets", environ={}, stdin=Terminal(), prompt=prompt
        )
        assert code == 0
        assert asked == [
            "Bot token (input hidden): ",
            "Webhook secret (input hidden): ",
            "ngrok authtoken (input hidden): ",
        ]
        assert cli.served[0]["secrets"] == [SECRET]
        assert cli.tunnels[0]["authtoken"] == NGROK

    def test_without_a_terminal_prompting_is_impossible_so_the_help_is_shown(
        self, cli: Harness
    ) -> None:
        code, _, err = cli.run("--tunnel", "none", "--prompt-secrets", environ={})
        assert code == 2
        assert "SETUP REQUIRED" in err

    def test_the_environment_wins_over_the_prompt(self, cli: Harness) -> None:
        def prompt(question: str) -> str:
            raise AssertionError(f"should not ask: {question}")

        code, _, _ = cli.run(
            "--tunnel", "none", "--prompt-secrets", stdin=Terminal(), prompt=prompt
        )
        assert code == 0


class TestChoosingTheTunnel:
    def test_on_a_terminal_the_user_is_asked_and_one_means_ngrok(self, cli: Harness) -> None:
        code, _, err = cli.run(stdin=Terminal("1\n"))
        assert code == 0
        assert "How should Anarchy reach this device?" in err
        assert "1) ngrok" in err and "2) none" in err
        assert cli.served[0]["tunnel"] is not None

    def test_enter_alone_defaults_to_ngrok(self, cli: Harness) -> None:
        cli.run(stdin=Terminal("\n"))
        assert cli.served[0]["tunnel"] is not None

    def test_two_means_my_own_public_url(self, cli: Harness) -> None:
        cli.run(stdin=Terminal("2\n"))
        assert cli.served[0]["tunnel"] is None

    def test_without_a_terminal_there_is_no_question_and_no_tunnel(self, cli: Harness) -> None:
        code, _, err = cli.run()
        assert code == 0
        assert "How should Anarchy" not in err
        assert cli.served[0]["tunnel"] is None

    def test_the_flag_skips_the_question(self, cli: Harness) -> None:
        _, _, err = cli.run("--tunnel", "ngrok", stdin=Terminal("2\n"))
        assert "How should Anarchy" not in err
        assert cli.served[0]["tunnel"] is not None


class TestWiring:
    def test_everything_reaches_the_server_and_the_tunnel(self, cli: Harness) -> None:
        stdin = io.StringIO()
        code, _, _ = cli.run(
            "--tunnel", "ngrok", "--port", "9100", "--host", "127.0.0.1", "--path", "/anarchy",
            "--ngrok-domain", "my-bot.ngrok-free.app", "--ngrok-region", "eu", "--ngrok-bin", "C:/tools/ngrok.exe",
            stdin=stdin,
        )  # fmt: skip
        assert code == 0
        call = cli.served[0]
        assert (call["host"], call["port"], call["path"]) == ("127.0.0.1", 9100, "/anarchy")
        assert call["secrets"] == [SECRET]
        assert call["command_input"] is stdin
        assert call["bot"] is cli.bot and cli.bot.closed
        options = cli.tunnels[0]
        assert options["authtoken"] == NGROK
        assert (options["domain"], options["region"], options["ngrok_path"]) == (
            "my-bot.ngrok-free.app",
            "eu",
            "C:/tools/ngrok.exe",
        )
        assert callable(options["on_log"])
        # the client got the console's request hooks, so API calls show up in the log
        token, _config, hooks = cli.factory_calls[0]
        assert token.reveal() == TOKEN
        assert len(hooks) == 1 and hooks[0].on_response

    def test_the_defaults(self, cli: Harness) -> None:
        cli.run("--tunnel", "none")
        call = cli.served[0]
        assert (call["host"], call["port"], call["path"]) == ("127.0.0.1", 8080, "/hook")
        console: ServeConsole = call["console"]
        assert "all on" in console.logs_state()
        assert console.show_content is False

    def test_log_options(self, cli: Harness) -> None:
        cli.run("--tunnel", "none", "--logs", "api", "--show-content")
        console: ServeConsole = cli.served[0]["console"]
        assert console.logs_state() == "logs on: api | off: webhook, events"
        assert console.show_content is True
        cli.run("--tunnel", "none", "--logs", "none")
        assert "all OFF" in cli.served[1]["console"].logs_state()

    def test_the_console_scrubs_the_secrets(
        self, cli: Harness, capsys: pytest.CaptureFixture[str]
    ) -> None:
        cli.run("--tunnel", "none")
        cli.served[0]["console"].say(f"oops {TOKEN} {SECRET}")
        out = capsys.readouterr()
        assert TOKEN not in out.out + out.err
        assert SECRET not in out.out + out.err


class TestRefusals:
    def test_bad_log_names(self, cli: Harness) -> None:
        code, _, err = cli.run("--tunnel", "none", "--logs", "everything")
        assert code == 2
        assert "--logs: unknown log setting" in err
        assert cli.served == []

    @pytest.mark.parametrize("path", ["hook", "/ho ok", "/{route}"])
    def test_bad_paths(self, cli: Harness, path: str) -> None:
        code, _, err = cli.run("--tunnel", "none", "--path", path)
        assert code == 2
        assert "--path must start with /" in err

    def test_json_mode_is_not_supported(self, cli: Harness) -> None:
        out, err = io.StringIO(), io.StringIO()
        code = main(
            ["--json", "serve", "--tunnel", "none"],
            stdout=out,
            stderr=err,
            stdin=io.StringIO(),
            environ=ALL,
        )
        assert code == 2
        assert "no --json output" in err.getvalue()

    def test_a_bad_ngrok_setting_is_a_clear_error(
        self, cli: Harness, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.undo()  # use the real tunnel factory: only its validation runs, nothing starts
        out, err = io.StringIO(), io.StringIO()
        code = main(
            ["serve", "--tunnel", "ngrok", "--ngrok-domain", "not a domain"],
            stdout=out, stderr=err, stdin=io.StringIO(), environ=ALL,
        )  # fmt: skip
        assert code != 0
        assert "host name" in err.getvalue()
        assert NGROK not in err.getvalue()


class TestInterrupt:
    def test_ctrl_c_is_a_clean_stop(self, cli: Harness) -> None:
        cli.raises = KeyboardInterrupt()
        code, _, err = cli.run("--tunnel", "none")
        assert code == 0
        assert "stopped (Ctrl-C)" in err
        assert cli.bot.closed


def test_help_describes_the_command_and_its_options() -> None:
    out = io.StringIO()
    assert (
        main(["serve", "--help"], stdout=out, stderr=io.StringIO(), stdin=io.StringIO(), environ={})
        == 0
    )
    text = out.getvalue()
    for word in (
        "--tunnel",
        "--port",
        "--ngrok-domain",
        "--prompt-secrets",
        "--logs",
        "--show-content",
        "NGROK_AUTHTOKEN",
    ):
        assert word in text
