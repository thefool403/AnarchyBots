"""Update check and the community link."""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any, Final, cast

from AnarchyBot._version import __version__

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping

    import httpx

__all__ = [
    "DISCORD_URL",
    "PACKAGE",
    "Release",
    "UpdateError",
    "community_link",
    "fetch_latest",
    "install_update",
    "is_newer",
    "is_patch_update",
    "latest_release",
    "update_notice",
    "updates_disabled",
]

PACKAGE: Final = "anarchybots"
DISCORD_URL: Final = "https://discord.gg/MMsv3MesK"
CHANGELOG_URL: Final = "https://github.com/thefool403/anarchybot/blob/main/CHANGELOG.md"

_PYPI_URL: Final = f"https://pypi.org/pypi/{PACKAGE}/json"
_CHECK_EVERY: Final = 24 * 3600  # look at most once a day
_RETRY_AFTER_ERROR: Final = 6 * 3600  # after a failed look, wait a few hours
_VERSION: Final = re.compile(r"(\d+)\.(\d+)\.(\d+)")
_DISCORD: Final = re.compile(r"https://(?:discord\.gg|discord\.com/invite)/[A-Za-z0-9-]{2,32}")


class UpdateError(Exception):
    """The latest version could not be found."""


@dataclass(frozen=True, slots=True)
class Release:
    version: str
    discord_url: str | None = None


def _numbers(version: str) -> tuple[int, int, int] | None:
    match = _VERSION.fullmatch(version)
    return None if match is None else (int(match[1]), int(match[2]), int(match[3]))


def is_newer(latest: str, current: str = __version__) -> bool:
    new, old = _numbers(latest), _numbers(current)
    return new is not None and old is not None and new > old


def is_patch_update(latest: str, current: str = __version__) -> bool:
    """True for 0.3.0 -> 0.3.1 (same major and minor, higher patch)."""
    new, old = _numbers(latest), _numbers(current)
    return new is not None and old is not None and new[:2] == old[:2] and new[2] > old[2]


def updates_disabled(environ: Mapping[str, str]) -> bool:
    return bool(environ.get("ANARCHYBOTS_NO_UPDATE_CHECK") or environ.get("CI"))


def _cache_file(environ: Mapping[str, str]) -> Path:
    base = environ.get("XDG_CACHE_HOME") or environ.get("LOCALAPPDATA")
    root = Path(base) if base else Path.home() / ".cache"
    return root / PACKAGE / "update.json"


def _read_cache(path: Path) -> dict[str, Any]:
    try:
        data: Any = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return cast("dict[str, Any]", data) if isinstance(data, dict) else {}


def _write_cache(path: Path, data: dict[str, Any]) -> None:
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(data), encoding="utf-8")
    except OSError:
        pass


def fetch_latest(*, transport: httpx.BaseTransport | None = None, timeout: float = 3.0) -> Release:
    """Ask PyPI for the newest release. Raises :class:`UpdateError`."""
    import httpx  # loaded only when a check runs, so `anarchy-bot --help` stays instant

    headers = {"User-Agent": f"{PACKAGE}/{__version__} (update check)"}
    try:
        with httpx.Client(transport=transport, timeout=timeout, headers=headers) as client:
            response = client.get(_PYPI_URL)
            response.raise_for_status()
            info: Any = response.json()["info"]
        version = str(info["version"])
        urls: Any = info.get("project_urls") or {}
        link: Any = urls.get("Discord")
    except (httpx.HTTPError, ValueError, KeyError, TypeError, AttributeError):
        raise UpdateError("could not reach PyPI") from None
    if _numbers(version) is None:
        raise UpdateError("PyPI returned a version this tool does not understand")
    valid_link = link if isinstance(link, str) and _DISCORD.fullmatch(link) else None
    return Release(version, valid_link)


def latest_release(
    environ: Mapping[str, str],
    *,
    fetch: Callable[[], Release] = fetch_latest,
    now: Callable[[], float] = time.time,
) -> Release | None:
    """The newest release, from a daily cache. Never raises; ``None`` if unknown or turned off."""
    if updates_disabled(environ):
        return None
    path = _cache_file(environ)
    cache = _read_cache(path)
    try:
        checked = float(cache.get("checked") or 0)
    except (TypeError, ValueError):
        checked = 0.0
    version = cache.get("version")
    if now() - checked < _CHECK_EVERY:
        return Release(version, cache.get("discord")) if isinstance(version, str) else None
    try:
        release = fetch()
    except UpdateError:
        stamp = now() - _CHECK_EVERY + _RETRY_AFTER_ERROR
        _write_cache(path, {**cache, "checked": stamp})
        return Release(version, cache.get("discord")) if isinstance(version, str) else None
    _write_cache(
        path, {"checked": now(), "version": release.version, "discord": release.discord_url}
    )
    return release


def community_link(environ: Mapping[str, str] = os.environ) -> str:
    """The Discord invite. A newer release may carry a replacement if the old invite expires."""
    link = _read_cache(_cache_file(environ)).get("discord")
    return link if isinstance(link, str) and _DISCORD.fullmatch(link) else DISCORD_URL


def update_notice(release: Release | None, current: str = __version__) -> str | None:
    if release is None or not is_newer(release.version, current):
        return None
    return f"Update available: {current} -> {release.version}. Install it with: anarchy-bot update"


def install_update(version: str, *, run: Callable[..., Any] = subprocess.run) -> tuple[bool, str]:
    """Install exactly ``anarchybots==version`` with pip. Returns (ok, message)."""
    if _numbers(version) is None:
        return False, "invalid version"
    command = [
        sys.executable,
        "-m",
        "pip",
        "install",
        "--disable-pip-version-check",
        "--quiet",
        f"{PACKAGE}=={version}",
    ]
    try:
        result = run(command, capture_output=True, text=True, timeout=300, check=False)
    except (OSError, subprocess.TimeoutExpired):
        return False, "pip could not be run"
    if result.returncode == 0:
        return True, ""
    error = str(result.stderr or "")
    if "No module named pip" in error:
        return False, f'pip is not available here. Run: uv pip install -U "{PACKAGE}"'
    if "externally-managed-environment" in error:
        return (
            False,
            f"this Python is managed by your system. Use a virtual environment or: pipx upgrade {PACKAGE}",
        )
    last = error.strip().splitlines()[-1:] or ["pip failed"]
    return False, last[0][:200]
