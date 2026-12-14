"""Verify that optional dependencies stay optional (run inside a *core-only* environment).

Checks, with only ``httpx`` + ``pydantic`` installed:

1. every ``AnarchyBots.*`` module imports, or fails with ``MissingDependencyError`` - never a bare
   ``ImportError`` / ``ModuleNotFoundError`` for an optional package;
2. ``utils.optional.require`` produces an actionable message naming the exact ``pip install`` command
   for every documented extra whose backing package is absent.

Exit code 0 = OK. In a full dev environment the extras are present, so those parts are reported as
"present" rather than failing (the script is then only an import-hygiene check).
"""

from __future__ import annotations

import importlib
import importlib.util
import pkgutil
import sys

import AnarchyBots
from AnarchyBots.exceptions import MissingDependencyError
from AnarchyBots.utils.optional import require

#: extra name -> (importable module that the extra provides, PyPI distribution name)
EXTRAS: dict[str, tuple[str, str]] = {
    "redis": ("redis", "redis"),
    "media": ("PIL", "Pillow"),
    "live": ("livekit", "livekit"),
    "observability": ("prometheus_client", "prometheus-client"),
    "webhook": ("starlette", "starlette"),
    "serve": ("uvicorn", "uvicorn"),
    "ngrok": ("pyngrok", "pyngrok"),
    "fastapi": ("fastapi", "fastapi"),
    "flask": ("flask", "flask"),
    "http2": ("h2", "h2"),
    "socks": ("socksio", "socksio"),
    "cli": ("rich", "rich"),
}


def check_imports() -> list[str]:
    problems: list[str] = []
    for info in pkgutil.walk_packages(AnarchyBots.__path__, prefix="AnarchyBots."):
        name = info.name
        if name.endswith(".__main__"):
            continue
        try:
            importlib.import_module(name)
        except MissingDependencyError:
            continue  # acceptable: raised an actionable error at import time
        except ImportError as exc:
            problems.append(f"{name}: bare ImportError for an optional dependency: {exc!r}")
        except Exception as exc:
            problems.append(f"{name}: import-time error {type(exc).__name__}: {exc}")
    return problems


def check_messages() -> tuple[list[str], list[str]]:
    problems: list[str] = []
    notes: list[str] = []
    for extra, (module, dist) in EXTRAS.items():
        if importlib.util.find_spec(module) is not None:
            notes.append(f"{extra}: '{module}' is installed - message check skipped")
            continue
        try:
            require(module, extra=extra, package=dist)
        except MissingDependencyError as exc:
            text = str(exc)
            expected = f'pip install "AnarchyBots[{extra}]"'
            if expected not in text:
                problems.append(f"{extra}: message lacks {expected!r}: {text!r}")
            if exc.extra != extra:
                problems.append(f"{extra}: exc.extra == {exc.extra!r}")
        else:  # pragma: no cover - find_spec said it was absent
            problems.append(f"{extra}: require() did not raise although '{module}' is absent")
    return problems, notes


def main() -> int:
    problems = check_imports()
    message_problems, notes = check_messages()
    problems += message_problems
    for note in notes:
        print(f"note: {note}")
    if problems:
        print("FAILED:")
        for problem in problems:
            print(f"  - {problem}")
        return 1
    print(f"OK: all AnarchyBots modules import; python {sys.version.split()[0]}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
