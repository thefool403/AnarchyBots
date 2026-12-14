"""Update check: versions, the daily cache, PyPI answers, the install command and the Discord link."""

from __future__ import annotations

import builtins
import contextlib
import importlib.metadata
import json
import subprocess
import sys
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any

import httpx
import pytest

from AnarchyBots import _updates as u

if TYPE_CHECKING:
    from pathlib import Path

DAY = 24 * 3600


def pypi(
    version: Any = "0.3.1", discord: Any = None, status: int = 200, raw: str | None = None
) -> httpx.MockTransport:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.host == "pypi.org"
        assert request.headers["user-agent"].startswith("anarchybots/")
        if raw is not None:
            return httpx.Response(status, text=raw)
        urls = {"Discord": discord} if discord is not None else {}
        return httpx.Response(status, json={"info": {"version": version, "project_urls": urls}})

    return httpx.MockTransport(handler)


class TestVersions:
    @pytest.mark.parametrize(
        ("latest", "current", "newer", "patch"),
        [
            ("0.3.1", "0.3.0", True, True),
            ("0.3.0", "0.3.0", False, False),
            ("0.2.9", "0.3.0", False, False),
            ("0.4.0", "0.3.5", True, False),
            ("1.0.0", "0.9.9", True, False),
            ("0.10.0", "0.9.0", True, False),
            ("0.3.10", "0.3.9", True, True),
            ("nonsense", "0.3.0", False, False),
            ("0.3.1", "nonsense", False, False),
            ("0.3.1rc1", "0.3.0", False, False),
        ],
    )
    def test_comparison(self, latest: str, current: str, newer: bool, patch: bool) -> None:
        assert u.is_newer(latest, current) is newer
        assert u.is_patch_update(latest, current) is patch

    def test_notice_text(self) -> None:
        assert u.update_notice(u.Release("0.3.1"), "0.3.0") == (
            "Update available: 0.3.0 -> 0.3.1. Install it with: anarchy-bot update"
        )
        assert u.update_notice(u.Release("0.3.0"), "0.3.0") is None
        assert u.update_notice(None, "0.3.0") is None


class TestSwitches:
    def test_turned_off_by_the_setting_or_in_ci(self) -> None:
        assert u.updates_disabled({"ANARCHYBOTS_NO_UPDATE_CHECK": "1"})
        assert u.updates_disabled({"CI": "true"})
        assert not u.updates_disabled({})


class TestFetch:
    def test_reads_the_newest_version(self) -> None:
        assert u.fetch_latest(transport=pypi("0.3.1")) == u.Release("0.3.1", None)

    def test_keeps_a_valid_discord_link_and_drops_anything_else(self) -> None:
        assert (
            u.fetch_latest(transport=pypi(discord="https://discord.gg/abc123")).discord_url
            == "https://discord.gg/abc123"
        )
        for bad in (
            "https://evil.example/invite",
            "http://discord.gg/abc123",
            "javascript:alert(1)",
            "https://discord.gg/",
            42,
        ):
            assert u.fetch_latest(transport=pypi(discord=bad)).discord_url is None

    @pytest.mark.parametrize(
        "transport",
        [
            pypi(status=500),
            pypi(raw="not json"),
            pypi(raw='{"info": {}}'),
            pypi(raw="[]"),
            pypi(version="2.0rc1"),
            pypi(version=None),
        ],
    )
    def test_bad_answers_are_a_clean_error(self, transport: httpx.MockTransport) -> None:
        with pytest.raises(u.UpdateError):
            u.fetch_latest(transport=transport)

    def test_no_network_is_a_clean_error(self) -> None:
        def down(request: httpx.Request) -> httpx.Response:
            raise httpx.ConnectError("offline", request=request)

        with pytest.raises(u.UpdateError, match="could not reach PyPI"):
            u.fetch_latest(transport=httpx.MockTransport(down))


class Clock:
    def __init__(self) -> None:
        self.t = 1_000_000.0

    def __call__(self) -> float:
        return self.t


class Fetcher:
    def __init__(self, *results: Any) -> None:
        self.results = list(results)
        self.calls = 0

    def __call__(self) -> u.Release:
        self.calls += 1
        result = self.results.pop(0) if len(self.results) > 1 else self.results[0]
        if isinstance(result, Exception):
            raise result
        return result  # type: ignore[no-any-return]


class TestDailyCache:
    @pytest.fixture
    def env(self, tmp_path: Path) -> dict[str, str]:
        return {"XDG_CACHE_HOME": str(tmp_path)}

    def test_it_looks_once_a_day(self, env: dict[str, str]) -> None:
        clock, fetch = Clock(), Fetcher(u.Release("0.3.1"))
        assert u.latest_release(env, fetch=fetch, now=clock) == u.Release("0.3.1")
        clock.t += DAY - 60
        assert u.latest_release(env, fetch=fetch, now=clock) == u.Release("0.3.1")
        assert fetch.calls == 1
        clock.t += 120
        assert u.latest_release(env, fetch=fetch, now=clock) == u.Release("0.3.1")
        assert fetch.calls == 2

    def test_nothing_is_fetched_when_turned_off(self, env: dict[str, str]) -> None:
        fetch = Fetcher(u.Release("0.3.1"))
        assert u.latest_release({**env, "ANARCHYBOTS_NO_UPDATE_CHECK": "1"}, fetch=fetch) is None
        assert u.latest_release({**env, "CI": "1"}, fetch=fetch) is None
        assert fetch.calls == 0

    def test_offline_is_quiet_and_does_not_retry_on_every_run(self, env: dict[str, str]) -> None:
        clock, fetch = Clock(), Fetcher(u.UpdateError("down"))
        assert u.latest_release(env, fetch=fetch, now=clock) is None
        clock.t += 3600
        assert u.latest_release(env, fetch=fetch, now=clock) is None
        assert fetch.calls == 1
        clock.t += 6 * 3600
        assert u.latest_release(env, fetch=fetch, now=clock) is None
        assert fetch.calls == 2

    def test_offline_keeps_the_last_known_release(self, env: dict[str, str]) -> None:
        clock, fetch = Clock(), Fetcher(u.Release("0.3.1"), u.UpdateError("down"))
        u.latest_release(env, fetch=fetch, now=clock)
        clock.t += DAY + 1
        assert u.latest_release(env, fetch=fetch, now=clock) == u.Release("0.3.1")

    def test_a_damaged_cache_file_is_ignored(self, env: dict[str, str], tmp_path: Path) -> None:
        cache = tmp_path / "anarchybots" / "update.json"
        cache.parent.mkdir()
        for junk in ("{", "[]", '"text"', '{"checked": "x"}', '{"checked": [1]}', ""):
            cache.write_text(junk, encoding="utf-8")
            got = u.latest_release(env, fetch=Fetcher(u.Release("0.3.1")), now=Clock())
            assert got == u.Release("0.3.1")

    def test_an_unwritable_cache_does_not_break_anything(self, tmp_path: Path) -> None:
        blocker = tmp_path / "file"
        blocker.write_text("x", encoding="utf-8")
        got = u.latest_release(
            {"XDG_CACHE_HOME": str(blocker)}, fetch=Fetcher(u.Release("0.3.1")), now=Clock()
        )
        assert got == u.Release("0.3.1")


class TestCommunityLink:
    def link(self, tmp_path: Path, discord: Any) -> str:
        cache = tmp_path / "anarchybots" / "update.json"
        cache.parent.mkdir(exist_ok=True)
        cache.write_text(
            json.dumps({"checked": 1, "version": "0.3.1", "discord": discord}), encoding="utf-8"
        )
        return u.community_link({"XDG_CACHE_HOME": str(tmp_path)})

    def test_default(self, tmp_path: Path) -> None:
        assert u.community_link({"XDG_CACHE_HOME": str(tmp_path)}) == u.DISCORD_URL

    def test_a_newer_release_can_replace_an_expired_invite(self, tmp_path: Path) -> None:
        assert (
            self.link(tmp_path, "https://discord.gg/NewInvite1") == "https://discord.gg/NewInvite1"
        )

    def test_only_discord_links_are_ever_shown(self, tmp_path: Path) -> None:
        assert self.link(tmp_path, "https://evil.example/x") == u.DISCORD_URL
        assert self.link(tmp_path, None) == u.DISCORD_URL


class TestInstall:
    def runner(self, returncode: int = 0, stderr: str = "", raises: Exception | None = None) -> Any:
        calls: list[list[str]] = []

        def run(command: list[str], **kwargs: Any) -> Any:
            calls.append(command)
            assert kwargs["capture_output"] is True
            assert kwargs["timeout"] > 0
            if raises is not None:
                raise raises
            return SimpleNamespace(returncode=returncode, stderr=stderr)

        run.calls = calls  # type: ignore[attr-defined]
        return run

    def test_it_installs_exactly_the_found_version_with_the_current_python(self) -> None:
        run = self.runner()
        assert u.install_update("0.3.1", run=run) == (True, "")
        assert run.calls == [
            [
                sys.executable,
                "-m",
                "pip",
                "install",
                "--disable-pip-version-check",
                "--quiet",
                "anarchybots==0.3.1",
            ]
        ]

    @pytest.mark.parametrize(
        "bad", ["", "latest", "0.3", "0.3.1; rm -rf /", "0.3.1 --index-url http://x", "../0.3.1"]
    )
    def test_nothing_runs_for_a_suspicious_version(self, bad: str) -> None:
        run = self.runner()
        assert u.install_update(bad, run=run) == (False, "invalid version")
        assert run.calls == []

    def test_no_pip(self) -> None:
        ok, message = u.install_update("0.3.1", run=self.runner(1, "/py: No module named pip"))
        assert not ok
        assert "uv pip install" in message

    def test_system_managed_python(self) -> None:
        ok, message = u.install_update(
            "0.3.1", run=self.runner(1, "error: externally-managed-environment")
        )
        assert not ok
        assert "virtual environment" in message

    def test_other_failures_show_the_last_line(self) -> None:
        ok, message = u.install_update(
            "0.3.1", run=self.runner(1, "line one\nERROR: no matching distribution")
        )
        assert (ok, message) == (False, "ERROR: no matching distribution")
        assert u.install_update("0.3.1", run=self.runner(1, ""))[1] == "pip failed"

    @pytest.mark.parametrize("error", [OSError("no pip"), subprocess.TimeoutExpired("pip", 300)])
    def test_pip_that_cannot_run_or_hangs(self, error: Exception) -> None:
        assert u.install_update("0.3.1", run=self.runner(raises=error)) == (
            False,
            "pip could not be run",
        )


def test_the_built_in_name_and_link_match_the_package_metadata() -> None:
    import tomllib
    from pathlib import Path

    project = tomllib.loads(
        (Path(__file__).parents[3] / "pyproject.toml").read_text(encoding="utf-8")
    )["project"]
    assert project["name"].lower() == u.PACKAGE
    assert project["urls"]["Discord"] == u.DISCORD_URL


def scripted(*results: Any) -> Any:
    """A fake ``subprocess.run`` that answers with (returncode, stderr) pairs, one per call."""
    calls: list[list[str]] = []

    def run(command: list[str], **_kwargs: Any) -> Any:
        calls.append(command)
        result = results[min(len(calls) - 1, len(results) - 1)]
        if isinstance(result, Exception):
            raise result
        return SimpleNamespace(returncode=result[0], stderr=result[1])

    run.calls = calls  # type: ignore[attr-defined]
    return run


class TestPutTheOldVersionBack:
    def test_a_failure_that_breaks_the_import_restores_the_current_version(self) -> None:
        run = scripted((1, "Access is denied\nCheck the permissions."), (1, ""), (0, ""))
        ok, message = u.install_update("0.3.9", run=run)
        assert not ok
        assert message == "Check the permissions. (your previous version was put back)"
        assert run.calls[1] == [sys.executable, "-c", "import AnarchyBots"]
        assert run.calls[2][-3:] == [
            "--force-reinstall",
            "--no-deps",
            f"anarchybots=={u.__version__}",
        ]

    def test_nothing_is_restored_when_the_package_still_imports(self) -> None:
        run = scripted((1, "network error"), (0, ""))
        assert u.install_update("0.3.9", run=run) == (False, "network error")
        assert len(run.calls) == 2

    def test_a_restore_that_also_fails_is_not_claimed(self) -> None:
        run = scripted((1, "boom"), (1, ""), (1, ""))
        assert u.install_update("0.3.9", run=run) == (False, "boom")

    @pytest.mark.parametrize("problem", [OSError("x"), subprocess.TimeoutExpired("python", 60)])
    def test_a_check_that_cannot_run_does_not_crash(self, problem: Exception) -> None:
        run = scripted((1, "boom"), problem)
        assert u.install_update("0.3.9", run=run) == (False, "boom")

    @pytest.mark.parametrize("stderr", ["No module named pip", "externally-managed-environment"])
    def test_cases_where_nothing_was_touched_are_not_checked(self, stderr: str) -> None:
        run = scripted((1, stderr))
        u.install_update("0.3.9", run=run)
        assert len(run.calls) == 1


class TestLauncherInUse:
    def exe(
        self,
        tmp_path: Any,
        monkeypatch: pytest.MonkeyPatch,
        *,
        create: bool = True,
        argv_suffix: str = "",
    ) -> Any:
        monkeypatch.setattr(sys, "platform", "win32")
        exe = tmp_path / "anarchy-bot.exe"
        if create:
            exe.write_bytes(b"MZ")
        monkeypatch.setattr(sys, "argv", [str(exe)[: -len(".exe")] + argv_suffix])
        return exe

    def lock(self, monkeypatch: pytest.MonkeyPatch, locked: Any) -> None:
        real = builtins.open

        def fake(file: Any, *args: Any, **kwargs: Any) -> Any:
            if str(file) == str(locked):
                raise PermissionError(13, "in use")
            return real(file, *args, **kwargs)

        monkeypatch.setattr(builtins, "open", fake)

    def test_other_systems_never_need_it(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(sys, "platform", "linux")
        assert u.launcher_in_use() is None

    def test_a_running_exe_is_reported(
        self, tmp_path: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        exe = self.exe(tmp_path, monkeypatch)
        self.lock(monkeypatch, exe)
        assert u.launcher_in_use() == str(exe)

    def test_the_script_name_may_end_in_exe_or_not(
        self, tmp_path: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        exe = self.exe(tmp_path, monkeypatch, argv_suffix=".exe")
        self.lock(monkeypatch, exe)
        assert u.launcher_in_use() == str(exe)

    def test_an_exe_that_is_not_running_is_fine(
        self, tmp_path: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        self.exe(tmp_path, monkeypatch)
        assert u.launcher_in_use() is None

    def test_started_with_python_dash_m_there_is_no_exe(
        self, tmp_path: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        self.exe(tmp_path, monkeypatch, create=False)
        assert u.launcher_in_use() is None


class TestInstallAfterExit:
    def test_it_starts_a_detached_helper_with_the_right_arguments(self) -> None:
        started: list[tuple[list[str], dict[str, Any]]] = []
        ok = u.install_after_exit(
            "0.3.9", "C:/v/Scripts/anarchy-bot.exe", popen=lambda c, **kw: started.append((c, kw))
        )
        assert ok
        ((command, kwargs),) = started
        assert command[:3] == [sys.executable, "-c", u._AFTER_EXIT]
        assert command[3:] == ["C:/v/Scripts/anarchy-bot.exe", "anarchybots==0.3.9", u.__version__]
        assert kwargs["stdin"] is subprocess.DEVNULL
        assert kwargs["stdout"] is subprocess.DEVNULL
        assert kwargs["close_fds"] is True

    def test_a_bad_version_or_a_failure_to_start_is_reported(self) -> None:
        def boom(*_a: Any, **_k: Any) -> None:
            raise OSError("no")

        assert u.install_after_exit("latest", "x.exe", popen=boom) is False
        assert u.install_after_exit("0.3.9", "x.exe", popen=boom) is False


class TestTheHelperScript:
    """Runs the helper's own code with pip and the clock faked."""

    def run_helper(self, monkeypatch: pytest.MonkeyPatch, tmp_path: Any, *, installed: str = "0.3.0",
                   pip: tuple[int, ...] = (0,), imports_ok: bool = True, locked_for: int = 0,
                   missing_exe: bool = False) -> tuple[list[list[str]], list[float]]:  # fmt: skip
        exe = tmp_path / "anarchy-bot.exe"
        if not missing_exe:
            exe.write_bytes(b"MZ")
        monkeypatch.setattr(sys, "argv", ["-c", str(exe), "anarchybots==0.3.9", "0.3.0"])
        monkeypatch.setattr(importlib.metadata, "version", lambda _name: installed)
        calls: list[list[str]] = []
        pips = list(pip)

        def fake_run(command: list[str], **_kw: Any) -> Any:
            calls.append(command)
            if command[-1] == "import AnarchyBots":
                return SimpleNamespace(returncode=0 if imports_ok else 1)
            return SimpleNamespace(returncode=pips.pop(0) if pips else 0)

        sleeps: list[float] = []
        remaining = {"n": locked_for}
        real_open = builtins.open

        def fake_open(file: Any, *args: Any, **kwargs: Any) -> Any:
            if str(file) == str(exe) and remaining["n"] > 0:
                remaining["n"] -= 1
                raise PermissionError(13, "in use")
            return real_open(file, *args, **kwargs)

        monkeypatch.setattr(subprocess, "run", fake_run)
        monkeypatch.setattr("time.sleep", sleeps.append)
        monkeypatch.setattr(builtins, "open", fake_open)
        with contextlib.suppress(SystemExit):
            exec(compile(u._AFTER_EXIT, "<helper>", "exec"), {"__name__": "__main__"})  # noqa: S102
        return calls, sleeps

    def test_it_installs_the_new_version(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Any
    ) -> None:
        calls, sleeps = self.run_helper(monkeypatch, tmp_path)
        assert [c[-1] for c in calls] == ["anarchybots==0.3.9"]
        assert sleeps == []

    def test_it_waits_while_the_program_is_still_running(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Any
    ) -> None:
        calls, sleeps = self.run_helper(monkeypatch, tmp_path, locked_for=3)
        assert sleeps == [5, 5, 5]
        assert [c[-1] for c in calls] == ["anarchybots==0.3.9"]

    def test_it_does_nothing_if_the_user_already_updated_meanwhile(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Any
    ) -> None:
        calls, _ = self.run_helper(monkeypatch, tmp_path, installed="0.3.5")
        assert calls == []

    def test_a_failed_install_that_breaks_the_package_is_undone(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Any
    ) -> None:
        calls, _ = self.run_helper(monkeypatch, tmp_path, pip=(1, 0), imports_ok=False)
        assert calls[-1][-3:] == ["--force-reinstall", "--no-deps", "anarchybots==0.3.0"]

    def test_a_failed_install_that_leaves_the_package_working_is_left_alone(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Any
    ) -> None:
        calls, _ = self.run_helper(monkeypatch, tmp_path, pip=(1,), imports_ok=True)
        assert [c[-1] for c in calls] == ["anarchybots==0.3.9", "import AnarchyBots"]

    def test_a_missing_exe_does_not_block_it_or_get_created(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Any
    ) -> None:
        calls, sleeps = self.run_helper(monkeypatch, tmp_path, missing_exe=True)
        assert sleeps == []
        assert [c[-1] for c in calls] == ["anarchybots==0.3.9"]
        assert not (tmp_path / "anarchy-bot.exe").exists()
