"""The argparse layer: no secret-carrying options, no echoing of values, bounded arguments."""

from __future__ import annotations

import io

import pytest
from hypothesis import given
from hypothesis import strategies as st

from AnarchyBots import __version__
from AnarchyBots.cli import main
from AnarchyBots.cli._context import find_forbidden_flag
from AnarchyBots.cli._parser import COMMAND_NAMES, build_parser, parse_arguments, version_text


def parse(*argv: str) -> tuple[int, dict[str, object], str, str]:
    out, err = io.StringIO(), io.StringIO()
    parser = build_parser(out, err)
    try:
        ns = parse_arguments(parser, list(argv))
    except SystemExit as exc:
        return int(exc.code or 0), {}, out.getvalue(), err.getvalue()
    return 0, vars(ns), out.getvalue(), err.getvalue()


class TestForbiddenFlags:
    @pytest.mark.parametrize(
        ("argv", "expected"),
        [
            (["--token", "x"], "--token"),
            (["me", "--token=abc"], "--token"),
            (["-token", "x"], "--token"),
            (["--TOKEN", "x"], "--token"),
            (["--bot-token", "x"], "--bot-token"),
            (["--secret", "x"], "--secret"),
            (["--webhook-secret=x"], "--webhook-secret"),
            (["--password", "x"], "--password"),
            (["--passwd=x"], "--passwd"),
            (["--api-key", "x"], "--api-key"),
            (["--apikey=x"], "--apikey"),
            (["--auth", "x"], "--auth"),
            (["--authorization=Bot x"], "--authorization"),
        ],
    )
    def test_detected(self, argv: list[str], expected: str) -> None:
        assert find_forbidden_flag(argv) == expected

    @pytest.mark.parametrize(
        "argv",
        [
            ["--token-env", "MY_TOKEN"],
            ["--token-env=MY_TOKEN"],
            ["me", "--prompt-token"],
            ["--tokens"],
            ["token"],
            ["events", "--types", "message"],
            [],
        ],
    )
    def test_legitimate_options_are_not_flagged(self, argv: list[str]) -> None:
        assert find_forbidden_flag(argv) is None

    def test_everything_after_a_double_dash_is_data(self) -> None:
        assert find_forbidden_flag(["me", "--", "--token"]) is None

    def test_the_parser_defines_no_option_that_takes_a_secret_value(self) -> None:
        """Secret-looking options may only be ON/OFF flags (``--prompt-secrets``) or take the NAME of an
        environment variable (``--webhook-secret-env``); none may take the secret itself."""
        parser = build_parser(io.StringIO(), io.StringIO())
        actions = list(parser._actions)
        for sub in parser._subparsers._group_actions[0].choices.values():  # type: ignore[union-attr]
            actions += sub._actions
        risky = {
            opt
            for action in actions
            for opt in action.option_strings
            if ("secret" in opt or "password" in opt or opt in {"--token", "--api-key"})
            and action.nargs != 0  # a flag takes no value
            and not opt.endswith("-env")  # the value is an environment variable NAME
        }
        assert not risky

    @given(st.text(alphabet=st.characters(blacklist_categories=["Cs"]), max_size=40))
    def test_detection_never_raises(self, text: str) -> None:
        find_forbidden_flag([text, "--", text])


class TestVersionAndHelp:
    def test_version(self) -> None:
        code, _, out, err = parse("--version")
        assert code == 0
        assert out.strip() == version_text()
        assert __version__ in out
        assert "unofficial" in out
        assert err == ""

    def test_help_goes_to_stdout(self) -> None:
        code, _, out, _ = parse("--help")
        assert code == 0
        for command in COMMAND_NAMES:
            assert command in out
        assert "never from arguments" in out

    @pytest.mark.parametrize("command", COMMAND_NAMES)
    def test_every_command_has_help(self, command: str) -> None:
        code, _, out, _ = parse(command, "--help")
        assert code == 0
        assert "usage:" in out
        assert "--json" in out  # global options are available after the command

    def test_main_without_a_command_prints_usage_and_exits_2(self) -> None:
        out, err = io.StringIO(), io.StringIO()
        assert main([], stdout=out, stderr=err, environ={}) == 2
        assert "usage:" in err.getvalue()
        assert out.getvalue() == ""


class TestGlobalOptionsAnywhere:
    @pytest.mark.parametrize(
        "argv",
        [
            ["--json", "me"],
            ["me", "--json"],
        ],
    )
    def test_json_before_or_after_the_command(self, argv: list[str]) -> None:
        code, ns, *_ = parse(*argv)
        assert code == 0
        assert ns["json"] is True
        assert ns["command"] == "me"

    def test_defaults(self) -> None:
        _, ns, *_ = parse("me")
        assert ns["json"] is False
        assert ns["no_color"] is False
        assert ns["debug"] is False
        assert ns["prompt_token"] is False
        assert ns["token_env"] == "ANARCHY_BOT_TOKEN"
        assert ns["config"] is None
        assert ns["timeout"] is None
        assert ns["base_url"] is None

    def test_values_before_the_command_survive_the_subparser(self) -> None:
        _, ns, *_ = parse("--timeout", "9", "--token-env", "X_TOKEN", "--no-color", "doctor")
        assert ns["timeout"] == 9.0
        assert ns["token_env"] == "X_TOKEN"
        assert ns["no_color"] is True

    def test_a_value_after_the_command_wins_over_the_default_only(self) -> None:
        _, ns, *_ = parse("--timeout", "9", "me", "--timeout", "3")
        assert ns["timeout"] == 3.0

    def test_options_for_one_command_are_rejected_on_another(self) -> None:
        code, _, _, err = parse("me", "--follow")
        assert code == 2
        assert "unrecognized" in err


class TestErrorsNeverEchoValues:
    @pytest.mark.parametrize(
        "argv",
        [
            ["me", "anb_test_leaky_positional_value"],
            ["anb_test_leaky_command_value"],
            ["me", "--bogus", "anb_test_leaky_option_value"],
            ["events", "--after", "anb_test_leaky_cursor_value"],
            ["events", "--types", "anb_test_leaky_types_value!"],
            ["events", "--wait", "anb_test_leaky_int_value"],
            ["me", "--timeout", "anb_test_leaky_float_value"],
        ],
    )
    def test_secret_shaped_values_are_scrubbed_from_usage_errors(self, argv: list[str]) -> None:
        code, _, out, err = parse(*argv)
        assert code == 2
        assert "anb_test_leaky" not in out + err

    def test_unrecognised_arguments_hide_their_values_entirely(self) -> None:
        _, _, _, err = parse("me", "--bogus", "some-private-text")
        assert "unrecognized arguments (values hidden)" in err
        assert "some-private-text" not in err

    def test_abbreviations_are_not_accepted(self) -> None:
        code, _, _, err = parse("me", "--js")
        assert code == 2
        assert "unrecognized" in err
        code, _, _, _ = parse("--token-e", "X", "me")
        assert code == 2


class TestBounds:
    @pytest.mark.parametrize(
        "argv",
        [
            ["events", "--wait", "26"],
            ["events", "--wait", "-1"],
            ["events", "--wait", "x"],
            ["events", "--limit", "0"],
            ["events", "--limit", "101"],
            ["webhook-failures", "--limit", "51"],
            ["webhook-failures", "--limit", "0"],
            ["events", "--after", "-5"],
            ["events", "--after", "1" * 21],
            ["events", "--types", ""],
            ["events", "--types", "a," * 25],
            ["events", "--types", "x" * 65],
            ["events", "--count", "0"],
            ["me", "--timeout", "0"],
            ["me", "--timeout", "nan"],
            ["me", "--timeout", "4000"],
        ],
    )
    def test_out_of_range_is_a_usage_error(self, argv: list[str]) -> None:
        code, *_ = parse(*argv)
        assert code == 2

    @pytest.mark.parametrize(
        "argv",
        [
            ["events", "--wait", "0"],
            ["events", "--wait", "25"],
            ["events", "--limit", "100"],
            ["webhook-failures", "--limit", "50"],
            ["events", "--after", "0"],
            ["events", "--types", "message, interaction"],
            ["me", "--timeout", "0.5"],
        ],
    )
    def test_boundaries_are_accepted(self, argv: list[str]) -> None:
        code, *_ = parse(*argv)
        assert code == 0

    def test_types_are_split_and_trimmed(self) -> None:
        _, ns, *_ = parse("events", "--types", "message, interaction ,ping")
        assert ns["types"] == ["message", "interaction", "ping"]


def test_empty_messages_print_nothing() -> None:
    out, err = io.StringIO(), io.StringIO()
    parser = build_parser(out, err)
    parser._print_message("")
    assert out.getvalue() == err.getvalue() == ""
