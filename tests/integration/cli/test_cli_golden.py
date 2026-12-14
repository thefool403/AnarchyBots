"""Golden-output tests: the exact shape of ``--json`` output and of the human tables.

UUIDs and timestamps are normalised (they come from the fake server), everything else - key names,
key order, indentation, column layout, wording - is pinned. Regenerate deliberately with::

    ANARCHY_UPDATE_GOLDEN=1 pytest tests/integration/cli/test_cli_golden.py
"""

from __future__ import annotations

import os
import re
from pathlib import Path
from typing import TYPE_CHECKING

import pytest

if TYPE_CHECKING:
    from conftest import World  # pragma: no cover

GOLDEN = Path(__file__).parent / "golden"
UUID_RE = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")
TIME_RE = re.compile(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?Z")
SHORT_USER_RE = re.compile(r"user=[0-9a-f]{8}")
TOKEN_RE = re.compile(r"anb_test_[0-9a-f]{32}")


def normalise(text: str) -> str:
    text = TOKEN_RE.sub("<token>", text)
    text = UUID_RE.sub("<uuid>", text)
    text = TIME_RE.sub("<time>", text)
    text = SHORT_USER_RE.sub("user=<uid8>", text)
    # column widths depend on the (normalised) text length only through uuids/times, which are fixed width
    return text.replace("\r\n", "\n")


def check(name: str, text: str) -> None:
    path = GOLDEN / name
    actual = normalise(text)
    if os.environ.get("ANARCHY_UPDATE_GOLDEN"):
        GOLDEN.mkdir(exist_ok=True)
        path.write_text(actual, encoding="utf-8", newline="\n")
    assert path.exists(), f"missing golden file {name}; run with ANARCHY_UPDATE_GOLDEN=1"
    assert actual == path.read_text(encoding="utf-8"), f"output drifted from golden/{name}"


@pytest.fixture
def busy_world(world: World) -> World:
    world.run("events")  # wake the queue
    world.server.say(world.thread, world.user, "!ping hello")
    world.server.say(world.thread, world.user, "just talking")
    return world


@pytest.mark.parametrize(
    ("name", "argv"),
    [
        ("me.txt", ("me",)),
        ("me.json", ("me", "--json")),
        ("threads.txt", ("threads",)),
        ("threads.json", ("threads", "--json")),
        ("capabilities.txt", ("capabilities",)),
        ("capabilities.json", ("capabilities", "--json")),
        ("webhook-failures.txt", ("webhook-failures",)),
        ("webhook-failures.json", ("webhook-failures", "--json")),
        ("webhook-test.json", ("webhook-test", "--yes", "--json")),
        ("events.txt", ("events", "--after", "0")),
        ("events.json", ("events", "--after", "0", "--json")),
        ("events-show-content.txt", ("events", "--after", "0", "--show-content")),
        ("events-follow.jsonl", ("events", "--follow", "--count", "2", "--after", "0", "--json")),
    ],
)
def test_golden_output(busy_world: World, name: str, argv: tuple[str, ...]) -> None:
    result = busy_world.run(*argv)
    assert result.code == 0, result.err
    check(name, result.out)


def test_golden_doctor_json_shape(busy_world: World) -> None:
    """``doctor`` mentions the local Python/platform, so only its stable skeleton is pinned."""
    import json

    data = json.loads(busy_world.run("doctor", "--json").out)
    skeleton = {
        "ok": data["ok"],
        "checks": [{"name": c["name"], "keys": sorted(c)} for c in data["checks"]],
    }
    check("doctor-skeleton.json", json.dumps(skeleton, indent=2) + "\n")


def test_golden_validate_config(world: World, tmp_path: Path) -> None:
    path = tmp_path / "bot.toml"
    path.write_text(
        '[retry]\nmax_attempts = 5\n[webhook]\nsecrets = ["whsec_example_secret_value"]\n',
        encoding="utf-8",
    )
    result = world.run("validate-config", str(path), env={})
    assert result.code == 0
    check("validate-config.txt", result.out)
