"""``anarchy-bot update``, the Discord/update footer, and ``serve --auto-update``."""

from __future__ import annotations

import io
import sys
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any

import pytest

from AnarchyBots import _updates as u
from AnarchyBots._version import __version__
from AnarchyBots.cli import main

if TYPE_CHECKING:
    from pathlib import Path

MAJOR, MINOR, PATCH = (int(x) for x in __version__.split("."))
NEXT_PATCH = f"{MAJOR}.{MINOR}.{PATCH + 1}"
NEXT_MINOR = f"{MAJOR}.{MINOR + 1}.0"
ENV = {
    "ANARCHY_BOT_TOKEN": "anb_test_stubstubstubstub",
    "ANARCHY_WEBHOOK_SECRET": "whsec_test_synthetic_0123456789",
}


class Terminal(io.StringIO):
    def isatty(self) -> bool:
        return True


class Fakes:
    """Replaces PyPI, pip and the restart so nothing real happens."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.latest: Any = u.Release(NEXT_PATCH)
        self.install_result = (True, "")
        self.installed: list[str] = []
        self.restarts: list[tuple[list[str], dict[str, str]]] = []
        self.restart_status = 0
        self.served: list[dict[str, Any]] = []
        self.fetches = 0
        self.exe: str | None = None  # set to simulate "the Windows launcher is running"
        self.scheduled: list[tuple[str, str]] = []
        self.schedule_ok = True

        def fetch_latest(**_kw: Any) -> u.Release:
            self.fetches += 1
            if isinstance(self.latest, Exception):
                raise self.latest
            return self.latest  # type: ignore[no-any-return]

        def install(version: str, **_kw: Any) -> tuple[bool, str]:
            self.installed.append(version)
            return self.install_result

        def restart(command: list[str], **kwargs: Any) -> Any:
            self.restarts.append((command, kwargs["env"]))
            return SimpleNamespace(returncode=self.restart_status)

        async def serve(bot: Any, **kwargs: Any) -> None:
            self.served.append(kwargs)

        def schedule(version: str, exe: str, **_kw: Any) -> bool:
            self.scheduled.append((version, exe))
            return self.schedule_ok

        monkeypatch.setattr(u, "launcher_in_use", lambda: self.exe)
        monkeypatch.setattr(u, "install_after_exit", schedule)
        monkeypatch.setattr(u, "fetch_latest", fetch_latest)
        monkeypatch.setattr(u, "install_update", install)
        monkeypatch.setattr("AnarchyBots.cli._commands._run_process", restart)
        monkeypatch.setattr("AnarchyBots.cli._commands.serve_webhook", serve)


@pytest.fixture
def fakes(monkeypatch: pytest.MonkeyPatch) -> Fakes:
    return Fakes(monkeypatch)


def run(*argv: str, environ: dict[str, str] | None = None, stdin: io.StringIO | None = None,
        stderr: io.StringIO | None = None, confirm: Any = None) -> tuple[int, str, str]:  # fmt: skip
    out, err = io.StringIO(), stderr if stderr is not None else io.StringIO()

    class Client:
        async def __aenter__(self) -> Client:
            return self

        async def __aexit__(self, *_a: object) -> None:
            return None

    code = main(
        list(argv),
        stdout=out,
        stderr=err,
        stdin=stdin if stdin is not None else io.StringIO(),
        environ={} if environ is None else environ,
        confirm=confirm,
        async_client_factory=lambda *_a: Client(),  # type: ignore[arg-type,return-value]
    )
    return code, out.getvalue(), err.getvalue()


class TestUpdateCommand:
    def test_already_up_to_date(self, fakes: Fakes) -> None:
        fakes.latest = u.Release(__version__)
        code, out, _ = run("update", "--yes")
        assert code == 0
        assert f"latest version ({__version__})" in out
        assert fakes.installed == []

    def test_check_only_reports_and_installs_nothing(self, fakes: Fakes) -> None:
        code, out, _ = run("update", "--check")
        assert code == 0
        assert f"{__version__} -> {NEXT_PATCH}" in out
        assert "anarchy-bot update" in out
        assert "CHANGELOG" in out
        assert fakes.installed == []

    def test_yes_installs_without_asking(self, fakes: Fakes) -> None:
        code, out, _ = run("update", "--yes")
        assert code == 0
        assert fakes.installed == [NEXT_PATCH]
        assert f"Updated to {NEXT_PATCH}. Restart your bot" in out

    def test_on_a_terminal_it_asks_first(self, fakes: Fakes) -> None:
        asked: list[str] = []

        def yes(question: str) -> bool:
            asked.append(question)
            return True

        code, _, _ = run("update", stdin=Terminal(), confirm=yes)
        assert (code, asked, fakes.installed) == (0, ["Install it now?"], [NEXT_PATCH])

    def test_answering_no_installs_nothing(self, fakes: Fakes) -> None:
        code, _, err = run("update", stdin=Terminal(), confirm=lambda _q: False)
        assert code == 2
        assert "pass --yes" in err
        assert fakes.installed == []

    def test_without_a_terminal_it_needs_yes(self, fakes: Fakes) -> None:
        code, _, err = run("update")
        assert code == 2
        assert "pass --yes" in err
        assert fakes.installed == []

    def test_a_failed_install_says_why(self, fakes: Fakes) -> None:
        fakes.install_result = (False, "pip is not available here.")
        code, _, err = run("update", "--yes")
        assert code == 1
        assert "The update did not work: pip is not available here." in err

    def test_no_network(self, fakes: Fakes) -> None:
        fakes.latest = u.UpdateError("could not reach PyPI")
        code, _, err = run("update", "--yes")
        assert code == 1
        assert "Could not check for updates: could not reach PyPI." in err


class TestWindowsLauncherRoute:
    """Windows cannot replace a running .exe, so the install is handed to a helper that waits."""

    EXE = "C:/venv/Scripts/anarchy-bot.exe"

    def test_update_hands_the_install_to_the_helper(self, fakes: Fakes) -> None:
        fakes.exe = self.EXE
        code, out, _ = run("update", "--yes")
        assert code == 0
        assert fakes.scheduled == [(NEXT_PATCH, self.EXE)]
        assert fakes.installed == []
        assert f"Updating to {NEXT_PATCH}. It finishes a few seconds after this command ends" in out
        assert "anarchy-bot --version" in out

    def test_a_helper_that_cannot_start_is_reported_with_the_manual_command(
        self, fakes: Fakes
    ) -> None:
        fakes.exe = self.EXE
        fakes.schedule_ok = False
        code, _, err = run("update", "--yes")
        assert code == 1
        assert 'python -m pip install -U "anarchybots"' in err

    def test_auto_update_installs_after_stop_and_keeps_serving(self, fakes: Fakes) -> None:
        fakes.exe = self.EXE
        _, _, err = run("serve", "--tunnel", "none", "--auto-update", environ=ENV)
        assert fakes.scheduled == [(NEXT_PATCH, self.EXE)]
        assert f"Version {NEXT_PATCH} will be installed when this program stops" in err
        assert fakes.installed == []
        assert fakes.restarts == []
        assert len(fakes.served) == 1


class TestFooter:
    @pytest.fixture
    def config(self, tmp_path: Path) -> list[str]:
        file = tmp_path / "bot.toml"
        file.write_text("[http]\ntotal_timeout = 20\n", encoding="utf-8")
        return ["validate-config", str(file)]

    def env(self, tmp_path: Path) -> dict[str, str]:
        return {"XDG_CACHE_HOME": str(tmp_path / "cache")}

    def test_a_terminal_run_ends_with_the_discord_link(
        self, config: list[str], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(u, "latest_release", lambda _env, **_kw: None)
        code, _, err = run(*config, environ=self.env(tmp_path), stderr=Terminal())
        assert code == 0
        assert err.strip().endswith(f"Questions or ideas? Join our Discord: {u.DISCORD_URL}")

    def test_it_also_shows_that_an_update_is_available(
        self, config: list[str], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(u, "latest_release", lambda _env, **_kw: u.Release(NEXT_MINOR))
        _, _, err = run(*config, environ=self.env(tmp_path), stderr=Terminal())
        assert u.DISCORD_URL in err
        assert (
            f"Update available: {__version__} -> {NEXT_MINOR}. Install it with: anarchy-bot update"
            in err
        )

    def test_no_update_line_when_current(
        self, config: list[str], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(u, "latest_release", lambda _env, **_kw: u.Release(__version__))
        _, _, err = run(*config, environ=self.env(tmp_path), stderr=Terminal())
        assert "Update available" not in err

    def test_a_replacement_invite_from_a_newer_release_is_used(
        self, config: list[str], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        cache = tmp_path / "cache" / "anarchybots"
        cache.mkdir(parents=True)
        (cache / "update.json").write_text(
            '{"checked": 1, "version": "9.9.9", "discord": "https://discord.gg/FreshInvite"}',
            encoding="utf-8",
        )
        monkeypatch.setattr(u, "latest_release", lambda _env, **_kw: None)
        _, _, err = run(*config, environ=self.env(tmp_path), stderr=Terminal())
        assert "https://discord.gg/FreshInvite" in err

    def test_nothing_is_added_when_not_on_a_terminal(
        self, config: list[str], tmp_path: Path
    ) -> None:
        _, _, err = run(*config, environ=self.env(tmp_path))
        assert "Discord" not in err

    def test_json_output_stays_clean(self, config: list[str], tmp_path: Path) -> None:
        code, out, err = run("--json", *config, environ=self.env(tmp_path), stderr=Terminal())
        assert code == 0
        assert out.lstrip().startswith("{")
        assert "Discord" not in err + out

    def test_a_failing_lookup_never_changes_the_result(
        self, config: list[str], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        def broken(_env: Any, **_kw: Any) -> None:
            raise RuntimeError("boom")

        monkeypatch.setattr(u, "latest_release", broken)
        code, _, err = run(*config, environ=self.env(tmp_path), stderr=Terminal())
        assert code == 0
        assert "Traceback" not in err

    def test_help_shows_the_link(self) -> None:
        out = io.StringIO()
        assert (
            main(["--help"], stdout=out, stderr=io.StringIO(), stdin=io.StringIO(), environ={}) == 0
        )
        assert u.DISCORD_URL in " ".join(out.getvalue().split())


class TestAutoUpdateOnServe:
    ARGS = ("serve", "--tunnel", "none", "--auto-update")

    def test_a_bug_fix_release_is_installed_and_serve_restarts(self, fakes: Fakes) -> None:
        fakes.restart_status = 7
        code, _, err = run(*self.ARGS, environ=ENV)
        assert code == 7
        assert fakes.installed == [NEXT_PATCH]
        assert "Updated. Starting again" in err
        ((command, env),) = fakes.restarts
        assert command == [sys.executable, "-m", "AnarchyBots", *self.ARGS]
        assert env["ANARCHYBOTS_UPDATED"] == "1"
        assert env["ANARCHY_BOT_TOKEN"] == ENV["ANARCHY_BOT_TOKEN"]
        assert fakes.served == []

    def test_the_setting_works_without_the_flag(self, fakes: Fakes) -> None:
        code, _, _ = run(
            "serve", "--tunnel", "none", environ={**ENV, "ANARCHYBOTS_AUTO_UPDATE": "1"}
        )
        assert (code, fakes.installed) == (0, [NEXT_PATCH])

    def test_off_by_default(self, fakes: Fakes) -> None:
        run("serve", "--tunnel", "none", environ=ENV)
        assert fakes.fetches == 0
        assert fakes.installed == []
        assert len(fakes.served) == 1

    def test_bigger_updates_are_only_announced(self, fakes: Fakes) -> None:
        fakes.latest = u.Release(NEXT_MINOR)
        _, _, err = run(*self.ARGS, environ=ENV)
        assert f"Version {NEXT_MINOR} is available" in err
        assert "run: anarchy-bot update" in err
        assert fakes.installed == []
        assert len(fakes.served) == 1  # serve carries on with the current version

    def test_when_already_current_it_just_serves(self, fakes: Fakes) -> None:
        fakes.latest = u.Release(__version__)
        run(*self.ARGS, environ=ENV)
        assert fakes.installed == []
        assert len(fakes.served) == 1

    def test_the_restarted_copy_does_not_update_again(self, fakes: Fakes) -> None:
        run(*self.ARGS, environ={**ENV, "ANARCHYBOTS_UPDATED": "1"})
        assert fakes.fetches == 0
        assert len(fakes.served) == 1

    def test_a_failed_install_carries_on_with_the_current_version(self, fakes: Fakes) -> None:
        fakes.install_result = (False, "no pip")
        _, _, err = run(*self.ARGS, environ=ENV)
        assert f"Starting with {__version__} instead" in err
        assert fakes.restarts == []
        assert len(fakes.served) == 1

    def test_no_network_carries_on(self, fakes: Fakes) -> None:
        fakes.latest = u.UpdateError("offline")
        code, _, _ = run(*self.ARGS, environ=ENV)
        assert code == 0
        assert len(fakes.served) == 1

    @pytest.mark.parametrize("off", [{"ANARCHYBOTS_NO_UPDATE_CHECK": "1"}, {"CI": "true"}])
    def test_the_off_switches_win(self, fakes: Fakes, off: dict[str, str]) -> None:
        run(*self.ARGS, environ={**ENV, **off})
        assert fakes.fetches == 0
        assert len(fakes.served) == 1
