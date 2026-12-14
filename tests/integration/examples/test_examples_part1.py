"""The first half of the runnable examples really run (``--demo``, in-process fake server) and stay safe.

Every example listed here is executed end to end against ``FakeAnarchyServer`` (no network). Besides
"exits 0" the tests assert what the example is supposed to *show* (replies, status codes, isolation) and that
no token / webhook secret ever reaches the output.
"""

from __future__ import annotations

import asyncio
import importlib.util
import inspect
import re
import subprocess
import sys
import time
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pytest
import yaml

from AnarchyBots import AsyncAnarchyClient
from AnarchyBots.testing import FakeAnarchyServer, FakeClock

if TYPE_CHECKING:
    from types import ModuleType

ROOT = Path(__file__).resolve().parents[3]
EXAMPLES = ROOT / "examples"

SECRET_PATTERN = re.compile(r"anb_[A-Za-z0-9_]+|whsec_[A-Za-z0-9_]+")

IN_PROCESS = [
    "basic_sync_bot.py",
    "basic_async_bot.py",
    "polling_echo_bot.py",
    "webhook_echo_bot.py",
    "multi_bot_polling.py",
    "testing_custom_bot.py",
    "multi_bot_webhook/app.py",
    "isolated_docker_worker/worker.py",
]

# What each example must visibly demonstrate (substrings of its stdout).
EXPECTED_OUTPUT: dict[str, list[str]] = {
    "basic_sync_bot.py": ["sent message", "read it back", "deleted: True"],
    "basic_async_bot.py": ["embed + 2 buttons", "stored text"],
    "polling_echo_bot.py": ["Demo bot: pong", "Demo bot: hello anarchy", "Demo bot: pong, Ana"],
    "webhook_echo_bot.py": [
        "genuine delivery -> 200",
        "forged signature -> 401",
        "tampered body    -> 401",
        "stale timestamp  -> 401",
        "duplicate replay -> 200",
        "oversized body   -> 413",
        "pong (via webhook)",
    ],
    "multi_bot_polling.py": [
        "alpha: ['pong from alpha']",
        "beta: ['pong from beta']",
        "gamma: ['pong from gamma']",
        "broken   failed",
        "manager shut down",
    ],
    "testing_custom_bot.py": ["5/5 checks passed"],
    "multi_bot_webhook/app.py": [
        "alpha: genuine delivery on its own route -> 200",
        "alpha's signed delivery sent to beta's route -> 401",
        "unknown route -> 404",
        "dynamic tenant, rotated secret  -> 200",
        "manager shut down cleanly",
    ],
    "isolated_docker_worker/worker.py": ["worker replies: ['pong']", "exit code: 0"],
}


def load_example(relative: str, monkeypatch: pytest.MonkeyPatch) -> ModuleType:
    path = EXAMPLES / relative
    monkeypatch.syspath_prepend(str(EXAMPLES))
    monkeypatch.syspath_prepend(str(path.parent))
    name = "example_" + re.sub(r"\W", "_", relative)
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


@pytest.mark.parametrize("relative", IN_PROCESS)
def test_demo_runs_and_shows_what_it_promises(
    relative: str, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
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


def test_graceful_shutdown_handles_a_real_signal_and_drains_the_handler() -> None:
    # A real signal is delivered to the process, so run it as a subprocess (never in the test runner).
    proc = subprocess.run(  # noqa: S603 - our own interpreter and example file
        [sys.executable, str(EXAMPLES / "graceful_shutdown.py"), "--demo"],
        capture_output=True,
        text=True,
        timeout=40,
        check=False,
        cwd=ROOT,
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    for expected in (
        "handler is running; sending myself",
        "signal received: shutting down",
        "in-flight handlers completed: ['!slow job']",
        "background task cancelled: True",
        "clean exit",
    ):
        assert expected in proc.stdout, proc.stdout
    assert SECRET_PATTERN.search(proc.stdout + proc.stderr) is None


# --------------------------------------------------------------------------- real mode is explicit
POSTING_EXAMPLES = [
    "basic_sync_bot.py",
    "basic_async_bot.py",
    "polling_echo_bot.py",
    "webhook_echo_bot.py",
]


@pytest.mark.parametrize("relative", POSTING_EXAMPLES)
def test_real_mode_demands_an_explicit_chat_and_a_token_before_any_request(
    relative: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("ANARCHY_THREAD_ID", raising=False)
    monkeypatch.delenv("ANARCHY_BOT_TOKEN", raising=False)
    monkeypatch.delenv("ANARCHY_WEBHOOK_SECRET", raising=False)
    module = load_example(relative, monkeypatch)

    if relative == "webhook_echo_bot.py":  # checks the secret first, then the chat
        with pytest.raises(SystemExit) as no_secret:
            run_main(module, [])
        assert "ANARCHY_WEBHOOK_SECRET" in str(no_secret.value)
        monkeypatch.setenv("ANARCHY_WEBHOOK_SECRET", "whsec_not_real")
        pytest.importorskip("uvicorn")

    with pytest.raises(SystemExit) as no_thread:
        run_main(module, [])
    assert "--thread-id" in str(no_thread.value)  # it refuses to act without an explicit chat

    with pytest.raises(SystemExit) as no_token:
        run_main(module, ["--thread-id", "48213"])
    assert "ANARCHY_BOT_TOKEN" in str(no_token.value)  # and names the variable, never a value
    assert "anb_" not in str(no_token.value)


def test_no_example_accepts_a_token_on_the_command_line() -> None:
    offenders = [
        path.name
        for path in EXAMPLES.rglob("*.py")
        if re.search(
            r"""add_argument\(\s*["']--(token|secret|password)""", path.read_text(encoding="utf-8")
        )
    ]
    assert offenders == []


# ------------------------------------------------------------------------------ the pytest pattern
@pytest.fixture
def world() -> tuple[FakeAnarchyServer, Any, Any, Any]:
    """The fixture from the docstring of examples/testing_custom_bot.py."""
    server = FakeAnarchyServer(seed=1, queue_starts_active=True, long_poll_scale=0.01)
    thread = server.add_thread(thread_id="48213")
    bot = server.create_bot(name="Test bot")
    server.add_bot_to_thread(bot, thread)
    return server, bot, thread, server.create_user("Ana")


async def test_documented_pytest_pattern_works(
    world: tuple[FakeAnarchyServer, Any, Any, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    module = load_example("testing_custom_bot.py", monkeypatch)
    server, fake, thread, ana = world
    async with AsyncAnarchyClient(
        fake.token, httpx_transport=server.async_transport(), clock=FakeClock()
    ) as client:
        module.PingBot(client, thread.thread_id).attach()
        server.say(thread, ana, "!ping")
        await client.start_polling(after="0")
        for _ in range(200):
            if any(m.author_kind == "bot" for m in thread.messages.values()):
                break
            await asyncio.sleep(0.01)
        await client.stop_polling()
    replies = [m.content for m in thread.messages.values() if m.author_kind == "bot"]
    assert replies == ["pong"]


# ----------------------------------------------------------------- docker worker files and helpers
DOCKER = EXAMPLES / "isolated_docker_worker"


def test_docker_files_follow_the_isolation_checklist() -> None:
    dockerfile = (DOCKER / "Dockerfile").read_text(encoding="utf-8")
    assert re.search(r"^USER bot$", dockerfile, re.MULTILINE), "must not run as root"
    assert "HEALTHCHECK" in dockerfile
    assert "--healthcheck" in dockerfile
    assert re.search(r'^ENTRYPOINT \["python"', dockerfile, re.MULTILINE), (
        "exec form so SIGTERM arrives"
    )
    assert not re.search(r"(?i)anb_[A-Za-z0-9]{6,}|whsec_[A-Za-z0-9]{6,}", dockerfile)

    compose = yaml.safe_load((DOCKER / "compose.yaml").read_text(encoding="utf-8"))
    services = compose["services"]
    assert len(services) >= 2
    tokens = set()
    for name, service in services.items():
        assert service["read_only"] is True, name
        assert service["cap_drop"] == ["ALL"], name
        assert "no-new-privileges:true" in service["security_opt"], name
        assert service["init"] is True, name
        assert service["stop_grace_period"], name
        env = service["environment"]
        assert "ANARCHY_BOT_TOKEN" not in env, (
            "tokens go through Docker secrets, not environment values"
        )
        assert env["ANARCHY_BOT_TOKEN_FILE"].startswith("/run/secrets/")
        tokens.add(env["ANARCHY_BOT_TOKEN_FILE"])
        assert any(str(v).startswith(f"{name}-data:") for v in service["volumes"]), (
            "own cursor volume"
        )
    assert len(tokens) == len(services), "every bot has its own secret"

    ignore = (DOCKER / ".dockerignore").read_text(encoding="utf-8")
    assert "secrets/" in ignore
    assert ".env" in ignore


def test_worker_healthcheck_and_secret_reading(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    worker = load_example("isolated_docker_worker/worker.py", monkeypatch)
    health = tmp_path / "healthy"
    assert worker.healthcheck(health) == 1  # missing
    health.write_text(str(time.time()), encoding="utf-8")
    assert worker.healthcheck(health) == 0  # fresh
    health.write_text(str(time.time() - 3600), encoding="utf-8")
    assert worker.healthcheck(health) == 1  # stale
    health.write_text("garbage", encoding="utf-8")
    assert worker.healthcheck(health) == 1

    secret_file = tmp_path / "token"
    secret_file.write_text("anb_test_from_secret_file\n", encoding="utf-8")
    monkeypatch.setenv("ANARCHY_BOT_TOKEN_FILE", str(secret_file))
    monkeypatch.setenv("ANARCHY_BOT_TOKEN", "anb_test_from_env_must_lose")
    token = worker.read_token()
    assert token.reveal() == "anb_test_from_secret_file"  # the Docker secret wins
    assert "from_secret_file" not in repr(token)

    monkeypatch.delenv("ANARCHY_BOT_TOKEN_FILE")
    monkeypatch.delenv("ANARCHY_BOT_TOKEN")
    with pytest.raises(Exception, match="ANARCHY_BOT_TOKEN"):
        worker.read_token()


def test_worker_real_mode_exits_78_on_bad_configuration(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    worker = load_example("isolated_docker_worker/worker.py", monkeypatch)
    monkeypatch.delenv("ANARCHY_BOT_TOKEN", raising=False)
    monkeypatch.delenv("ANARCHY_BOT_TOKEN_FILE", raising=False)
    monkeypatch.setenv("ANARCHY_THREAD_ID", "48213")
    assert worker.main([]) == 78  # no token: a fatal configuration error, not a crash loop
    monkeypatch.setenv("ANARCHY_BOT_TOKEN", "anb_test_value")
    monkeypatch.delenv("ANARCHY_THREAD_ID")
    assert worker.main([]) == 78  # no explicit chat: refuses to run
    assert "anb_test_value" not in capsys.readouterr().err


def test_multi_bot_manifest_loader_rejects_bad_files(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    module = load_example("multi_bot_polling.py", monkeypatch)
    good = tmp_path / "good.json"
    good.write_text('[{"name": "a", "token_env": "A_TOKEN", "thread_id": "1"}]', encoding="utf-8")
    assert module.load_specs(good) == [{"name": "a", "token_env": "A_TOKEN", "thread_id": "1"}]
    for bad in ("[]", '{"name": "a"}', '[{"name": "a"}]', '["x"]'):
        path = tmp_path / "bad.json"
        path.write_text(bad, encoding="utf-8")
        with pytest.raises(SystemExit):
            module.load_specs(path)
