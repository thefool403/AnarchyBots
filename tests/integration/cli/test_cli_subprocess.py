"""Real processes: ``python -m AnarchyBots``, ``python -m AnarchyBots.cli`` and the console script."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

from AnarchyBots import __version__

SECRET = "anb_test_subprocess_secret_value"


def run(*cmd: str, env_extra: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
    env = {k: v for k, v in os.environ.items() if not k.startswith("ANARCHY_")}
    env["PYTHONIOENCODING"] = "utf-8"
    env.update(env_extra or {})
    return subprocess.run(  # noqa: S603 - fixed argv, the interpreter under test
        [*cmd],
        capture_output=True,
        text=True,
        encoding="utf-8",
        env=env,
        timeout=60,
        check=False,
    )


def test_python_dash_m_anarchy_bot_version() -> None:
    result = run(sys.executable, "-m", "AnarchyBots", "--version")
    assert result.returncode == 0, result.stderr
    assert __version__ in result.stdout
    assert "unofficial" in result.stdout
    assert result.stderr == ""


def test_python_dash_m_anarchy_bot_cli_version() -> None:
    result = run(sys.executable, "-m", "AnarchyBots.cli", "--version")
    assert result.returncode == 0, result.stderr
    assert __version__ in result.stdout


def test_console_script_version() -> None:
    script = Path(sys.executable).parent / ("anarchy-bot.exe" if os.name == "nt" else "anarchy-bot")
    if not script.exists():
        pytest.skip("the anarchy-bot console script is not installed in this environment")
    result = run(str(script), "--version")
    assert result.returncode == 0, result.stderr
    assert __version__ in result.stdout


def test_help_lists_the_commands() -> None:
    result = run(sys.executable, "-m", "AnarchyBots", "--help")
    assert result.returncode == 0
    for command in (
        "doctor",
        "me",
        "threads",
        "events",
        "webhook-test",
        "webhook-failures",
        "validate-config",
        "capabilities",
    ):
        assert command in result.stdout


def test_missing_token_exits_2_without_touching_the_network() -> None:
    result = run(sys.executable, "-m", "AnarchyBots", "me")
    assert result.returncode == 2
    assert "ANARCHY_BOT_TOKEN" in result.stderr
    assert result.stdout == ""


def test_a_token_argument_is_refused_and_never_echoed() -> None:
    result = run(sys.executable, "-m", "AnarchyBots", "me", "--token", SECRET)
    assert result.returncode == 2
    assert SECRET not in result.stdout + result.stderr
    assert "not accepted" in result.stderr


def test_validate_config_needs_no_network_or_token(tmp_path: Path) -> None:
    config = tmp_path / "bot.toml"
    config.write_text("[retry]\nmax_attempts = 2\n", encoding="utf-8")
    result = run(sys.executable, "-m", "AnarchyBots", "validate-config", str(config))
    assert result.returncode == 0, result.stderr
    assert "The configuration is valid." in result.stdout


def test_starting_the_cli_does_not_import_pydantic_or_httpx() -> None:
    code = (
        "import sys; from AnarchyBots.cli import main; "
        "assert main(['--version']) == 0; "
        "bad = [m for m in ('pydantic', 'httpx') if m in sys.modules]; "
        "print('LOADED', bad)"
    )
    result = run(sys.executable, "-c", code)
    assert result.returncode == 0, result.stderr
    assert "LOADED []" in result.stdout, result.stdout
