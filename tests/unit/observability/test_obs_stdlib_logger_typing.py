"""``log_kv`` must accept a plain ``logging.Logger`` (and ``LoggerAdapter``) under ``mypy --strict``.

``LoggerLike.log`` used to declare ``**kwargs: Any``, which stdlib loggers (explicit keyword-only
parameters) cannot satisfy, so callers needed a ``cast``. The runtime tests pin behaviour; the typing test
runs mypy on a snippet so the protocol cannot regress silently.
"""

from __future__ import annotations

import logging
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

from AnarchyBots.observability.logging import InstanceLogger, LoggerLike, log_kv


@pytest.mark.parametrize("flavour", ["logger", "adapter", "instance"])
def test_log_kv_works_with_every_logger_flavour(
    flavour: str, caplog: pytest.LogCaptureFixture
) -> None:
    base = logging.getLogger("AnarchyBots.test_typing")
    caplog.set_level(logging.DEBUG, logger="AnarchyBots")
    target: LoggerLike | InstanceLogger
    if flavour == "logger":
        target = base
    elif flavour == "adapter":
        target = logging.LoggerAdapter(base, {})
    else:
        target = InstanceLogger(base, level=logging.DEBUG)
    log_kv(target, logging.INFO, "thing.happened", answer=42)
    assert any("thing.happened" in r.getMessage() for r in caplog.records)


SNIPPET = textwrap.dedent(
    """
    import logging

    from AnarchyBots.observability.logging import InstanceLogger, LoggerLike, log_kv

    stdlib: logging.Logger = logging.getLogger("x")
    adapter: logging.LoggerAdapter[logging.Logger] = logging.LoggerAdapter(stdlib, {})
    like: LoggerLike = stdlib
    like_adapter: LoggerLike = adapter

    log_kv(stdlib, logging.INFO, "event", a=1)
    log_kv(adapter, logging.INFO, "event", a=1)
    log_kv(like, logging.INFO, "event")
    log_kv(InstanceLogger(stdlib), logging.INFO, "event", a=1)
    """
)


@pytest.mark.slow
def test_stdlib_loggers_type_check_as_logger_like(tmp_path: Path) -> None:
    pytest.importorskip("mypy")
    snippet = tmp_path / "snippet_logger_typing.py"
    snippet.write_text(SNIPPET, encoding="utf-8")
    repo = Path(__file__).resolve().parents[3]
    result = subprocess.run(  # noqa: S603 - fixed argv, no shell
        [
            sys.executable,
            "-m",
            "mypy",
            "--strict",
            "--no-incremental",
            "--follow-imports=silent",
            str(snippet),
        ],
        capture_output=True,
        text=True,
        cwd=repo,
        timeout=300,
        check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr
