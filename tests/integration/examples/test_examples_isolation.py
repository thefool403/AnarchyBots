"""Regression test for SB-12: an example must not leak process-global state into later tests.

A nested pytest session (own process, no xdist, so the order is fixed) runs two tests: the first one does
what ``examples/isolated_docker_worker/worker.py`` and ``examples/graceful_shutdown.py`` do (reconfigure the
root logger and replace a signal handler), the second one asserts the original state is back. With this
directory's ``conftest.py`` the session passes; without it the session must fail, which proves the check has
teeth.
"""

from __future__ import annotations

import subprocess
import sys
import textwrap
from pathlib import Path

HERE = Path(__file__).resolve().parent

POLLUTER_AND_CHECKER = textwrap.dedent(
    """
    import logging
    import signal

    ORIGINAL_LEVEL = logging.getLogger().level
    ORIGINAL_SIGINT = signal.getsignal(signal.SIGINT)


    def test_a_example_pollutes_global_state() -> None:
        logging.basicConfig(level=logging.INFO, force=True)  # what worker.py does
        logging.getLogger("httpx").setLevel(logging.DEBUG)
        signal.signal(signal.SIGINT, lambda *_: None)  # what graceful_shutdown.py does on Windows
        assert logging.getLogger().level == logging.INFO


    def test_b_later_test_sees_the_original_state() -> None:
        assert logging.getLogger().level == ORIGINAL_LEVEL
        # basicConfig() installs a plain StreamHandler; pytest's own capture handlers are other classes
        assert all(type(h) is not logging.StreamHandler for h in logging.getLogger().handlers)
        assert logging.getLogger("httpx").level != logging.DEBUG
        assert signal.getsignal(signal.SIGINT) is ORIGINAL_SIGINT
    """
)


def run_nested(tmp_path: Path, *, with_isolation: bool) -> subprocess.CompletedProcess[str]:
    (tmp_path / "test_nested.py").write_text(POLLUTER_AND_CHECKER, encoding="utf-8")
    if with_isolation:
        (tmp_path / "conftest.py").write_text(
            (HERE / "conftest.py").read_text(encoding="utf-8"), encoding="utf-8"
        )
    return subprocess.run(  # noqa: S603 - our own interpreter, a file we just wrote
        [
            sys.executable,
            "-m",
            "pytest",
            "-q",
            "-p",
            "no:cacheprovider",
            "-p",
            "no:xdist",
            "--import-mode=importlib",
            "--rootdir",
            str(tmp_path),
            str(tmp_path),
        ],
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
        cwd=tmp_path,
    )


def test_the_isolation_fixture_restores_logging_and_signal_handlers(tmp_path: Path) -> None:
    proc = run_nested(tmp_path, with_isolation=True)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "2 passed" in proc.stdout


def test_without_the_fixture_the_pollution_is_real(tmp_path: Path) -> None:
    proc = run_nested(tmp_path, with_isolation=False)
    assert proc.returncode != 0, "the control session should leak state; the check has no teeth"
    assert "1 failed" in proc.stdout
