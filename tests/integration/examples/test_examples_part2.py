"""The second half of the runnable examples really run (``--demo``, in-process fake server) and stay safe.

Each example is executed end to end against ``FakeAnarchyServer`` (no network). Besides "exits 0" the tests
assert what the example is supposed to *show* and that no token / webhook secret reaches the output. Real
mode is explicit: without ``--demo`` the examples refuse to run unless the operator supplied what they need
(token from the environment, an explicit chat/room, ``--yes`` / ``--apply`` for anything with an effect).
"""

from __future__ import annotations

import asyncio
import importlib.util
import inspect
import os
import re
import subprocess
import sys
import time
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pytest

if TYPE_CHECKING:
    from types import ModuleType

ROOT = Path(__file__).resolve().parents[3]
EXAMPLES = ROOT / "examples"

SECRET_PATTERN = re.compile(r"anb_[A-Za-z0-9_]+|whsec_[A-Za-z0-9_]+|Bot\s+anb_")

# What each example must visibly demonstrate (substrings of its stdout).
EXPECTED_OUTPUT: dict[str, list[str]] = {
    "command_bot.py": [
        "Demo bot: Pong!",
        "Please wait 5.0 s",
        "2 + 3 = 5",
        "Argument 'a' must be a whole number.",
        "You are not allowed to use this command.",
        "Warning for bob: spam",
        "Commands:",
    ],
    "interactive_buttons.py": [
        "staff press refused: True",
        "closed in place: True",
        "fallback message sent: True",
    ],
    "poll_bot.py": ["tally: [0, 2, 0]", "non-owner refused: True", "Poll closed: Best colour?"],
    "embed_bot.py": [
        "local validation caught: field='title' limit=256",
        "(https only)",
        "POST /media requests: 2",
        "Match finished",
    ],
    "image_upload_bot.py": [
        "distinct URLs: 2",
        "Rejected locally: UnsupportedMediaTypeError",
        "Rejected locally: MediaTooLargeError",
        "I never fetch or forward URLs from chat",
        "svg/huge/url rejected without any request: True",
    ],
    "profile_manager.py": [
        "accent changed, background untouched: True",
        "background=None clears it: True",
        "7. restored:",
        "bot-icon",
    ],
    "moderation_assistant.py": [
        "You are not allowed to use this command.",
        "[mod] warning 1 for Ana",
        "ledger after message.deleted: flagged=0 warnings=1 account(s)",
        "Deleted 1 of my own warning(s).",
    ],
    "community_live_bot.py": [
        "joined room 48213: READY",
        "playing: PLAYING",
        "KICKED; rejoin allowed in about 30 minutes",
        "rejoin refused locally (no request sent): RejoinCooldownError",
        "ENDED > DISCONNECTED",
        "developer bot refused locally: CapabilityError",
    ],
    "local_audio_player.py": [
        "Joined the room. Library: intro, outro, theme",
        "Unknown track.",
        "player state while paused: paused",
        "path from chat refused: True",
        "Now: theme. Next: outro.",
        "Left the room.",
    ],
    "redis_rate_limits.py": [
        "separate local limiters: sends that waited=0",
        "shared Redis backend",
    ],
    "ngrok_webhook_bot.py": [
        "YOUR PUBLIC WEBHOOK URL",
        "https://demo.example.test/hook",
        "<- POST /hook 200 accepted",
        "EVENT   handled message",
        "-> POST /threads/",
        "webhooks: 2 accepted",
        "logs on: webhook, events | off: api",
        "bot replies: [",
        "Stopped.",
    ],
}


def load_example(relative: str, monkeypatch: pytest.MonkeyPatch) -> ModuleType:
    path = EXAMPLES / relative
    monkeypatch.syspath_prepend(str(EXAMPLES))
    name = "example_part2_" + re.sub(r"\W", "_", relative)
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(
        sys.modules, name, module
    )  # dataclasses / typing need the module registered
    spec.loader.exec_module(module)
    return module


def run_main(module: ModuleType, argv: list[str]) -> int:
    result: Any = module.main(argv)
    if inspect.iscoroutine(result):
        result = asyncio.run(result)
    return int(result or 0)


@pytest.mark.parametrize("relative", sorted(EXPECTED_OUTPUT))
def test_demo_runs_and_shows_what_it_promises(
    relative: str, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    for name in ("ANARCHY_BOT_TOKEN", "ANARCHY_THREAD_ID", "ANARCHY_REDIS_URL"):
        monkeypatch.delenv(
            name, raising=False
        )  # the demo must not need (or pick up) real credentials
    module = load_example(relative, monkeypatch)
    started = time.monotonic()
    code = run_main(module, ["--demo"])
    elapsed = time.monotonic() - started
    out = capsys.readouterr()
    text = out.out + out.err

    assert code == 0, text
    assert elapsed < 30, f"{relative} took {elapsed:.1f}s"
    for expected in EXPECTED_OUTPUT[relative]:
        assert expected in text, f"{relative}: missing {expected!r} in:\n{text}"
    assert SECRET_PATTERN.search(text) is None, f"{relative} printed something token-like"
    assert "Traceback" not in text


def test_every_example_of_part_two_is_covered() -> None:
    expected = {
        "command_bot.py",
        "interactive_buttons.py",
        "poll_bot.py",
        "embed_bot.py",
        "image_upload_bot.py",
        "profile_manager.py",
        "moderation_assistant.py",
        "community_live_bot.py",
        "local_audio_player.py",
        "redis_rate_limits.py",
        "ngrok_webhook_bot.py",
    }
    assert set(EXPECTED_OUTPUT) == expected
    for name in expected:
        source = (EXAMPLES / name).read_text(encoding="utf-8")
        assert source.lstrip().startswith('"""'), f"{name} needs a header docstring"
        assert "--demo" in source, f"{name} documents how to run with --demo"
        assert "--token" not in source.replace("no --token", ""), f"{name} must not define --token"
        assert "anb_" not in re.sub(r"ANARCHY_BOT_TOKEN=anb_\.\.\.", "", source), (
            f"{name} hard-codes a token-like string"
        )


# --------------------------------------------------------------------------- real mode is explicit
def run_real(
    script: str, *args: str, env_extra: dict[str, str] | None = None
) -> subprocess.CompletedProcess[str]:
    env = {k: v for k, v in os.environ.items() if not k.startswith("ANARCHY_")}
    env["PYTHONIOENCODING"] = "utf-8"
    env.update(env_extra or {})
    return subprocess.run(  # noqa: S603 - our own interpreter and example files
        [sys.executable, str(EXAMPLES / script), *args],
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
        cwd=ROOT,
        env=env,
    )


@pytest.mark.parametrize(
    "script",
    [
        "command_bot.py",
        "interactive_buttons.py",
        "poll_bot.py",
        "embed_bot.py",
        "image_upload_bot.py",
        "moderation_assistant.py",
    ],
)
def test_real_mode_without_a_token_in_the_environment_refuses_and_never_asks_for_it_on_the_command_line(
    script: str,
) -> None:
    proc = run_real(script)
    assert proc.returncode != 0
    assert "ANARCHY_BOT_TOKEN" in proc.stderr + proc.stdout
    assert "Traceback" not in proc.stderr


def test_profile_manager_is_a_dry_run_unless_asked_to_apply() -> None:
    proc = run_real("profile_manager.py")  # no token, no --apply: must not even need one
    assert proc.returncode == 0, proc.stderr
    assert "Dry run: nothing was sent" in proc.stdout
    applying = run_real(
        "profile_manager.py", "--apply"
    )  # applying needs the token from the environment
    assert applying.returncode != 0
    assert "ANARCHY_BOT_TOKEN" in applying.stderr + applying.stdout


@pytest.mark.parametrize("script", ["community_live_bot.py", "local_audio_player.py"])
def test_live_examples_need_an_explicit_room_and_confirmation_in_real_mode(script: str) -> None:
    proc = run_real(script, env_extra={"ANARCHY_BOT_TOKEN": "anb_test_not_a_real_token"})
    assert proc.returncode != 0
    assert "--room-id" in proc.stderr + proc.stdout
    assert "--yes" in proc.stderr + proc.stdout
    assert "anb_test_not_a_real_token" not in proc.stdout + proc.stderr  # a token is never echoed


def test_redis_example_needs_the_url_from_the_environment_and_confirmation() -> None:
    proc = run_real("redis_rate_limits.py", "--yes")
    assert proc.returncode != 0
    assert "ANARCHY_REDIS_URL" in proc.stderr + proc.stdout
    secret_url = "redis://user:hunter2@redis.invalid:6379/0"
    confirmed = run_real(
        "redis_rate_limits.py",
        env_extra={
            "ANARCHY_REDIS_URL": secret_url,
            "ANARCHY_BOT_TOKEN": "anb_test_not_a_real_token",
        },
    )
    assert confirmed.returncode != 0  # no --yes: refuses before connecting anywhere
    assert "--yes" in confirmed.stderr + confirmed.stdout
    assert "hunter2" not in confirmed.stdout + confirmed.stderr
