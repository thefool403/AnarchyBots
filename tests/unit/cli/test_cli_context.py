"""Configuration files, token resolution and the CLI context defaults (all offline)."""

from __future__ import annotations

import io
import re
import sys
from argparse import Namespace
from typing import TYPE_CHECKING, Any

import pytest

from AnarchyBots.cli._context import (
    MAX_CONFIG_BYTES,
    CliUsageError,
    build_config,
    is_tty,
    load_config_file,
    make_context,
    resolve_token,
)
from AnarchyBots.config import ClientConfig
from AnarchyBots.exceptions import ConfigurationError

if TYPE_CHECKING:
    from pathlib import Path


def args(**overrides: Any) -> Namespace:
    base: dict[str, Any] = {
        "json": False,
        "no_color": False,
        "debug": False,
        "config": None,
        "timeout": None,
        "token_env": "ANARCHY_BOT_TOKEN",
        "prompt_token": False,
        "base_url": None,
        "admin_approved_network": False,
        "allow_insecure_http": False,
    }
    base.update(overrides)
    return Namespace(**base)


def context(**overrides: Any) -> Any:
    base: dict[str, Any] = {
        "stdout": io.StringIO(),
        "stderr": io.StringIO(),
        "stdin": io.StringIO(),
        "environ": {},
        "client_factory": None,
        "prompt_secret": None,
        "confirm": None,
        "now": None,
    }
    base.update(overrides)
    return make_context(**base)


class TestLoadConfigFile:
    def test_toml(self, tmp_path: Path) -> None:
        path = tmp_path / "c.toml"
        path.write_text("[retry]\nmax_attempts = 4\n", encoding="utf-8")
        assert load_config_file(path) == {"retry": {"max_attempts": 4}}

    def test_json(self, tmp_path: Path) -> None:
        path = tmp_path / "c.JSON"  # the extension check is case-insensitive
        path.write_text('{"retry": {"max_attempts": 4}}', encoding="utf-8")
        assert load_config_file(path) == {"retry": {"max_attempts": 4}}

    @pytest.mark.parametrize("name", ["c.yaml", "c", "c.txt", "c.toml.bak"])
    def test_unsupported_extension(self, tmp_path: Path, name: str) -> None:
        with pytest.raises(CliUsageError, match=r"\.toml or \.json"):
            load_config_file(tmp_path / name)

    def test_missing_file(self, tmp_path: Path) -> None:
        with pytest.raises(
            ConfigurationError, match=re.escape("cannot read config file 'nope.toml'")
        ):
            load_config_file(tmp_path / "nope.toml")

    def test_a_directory_is_not_a_config_file(self, tmp_path: Path) -> None:
        directory = tmp_path / "dir.toml"
        directory.mkdir()
        with pytest.raises(ConfigurationError, match="cannot read"):
            load_config_file(directory)

    def test_size_cap(self, tmp_path: Path) -> None:
        path = tmp_path / "big.json"
        path.write_text('{"a": "' + "x" * MAX_CONFIG_BYTES + '"}', encoding="utf-8")
        with pytest.raises(ConfigurationError, match="larger than 1 MiB"):
            load_config_file(path)

    def test_the_cap_is_inclusive(self, tmp_path: Path) -> None:
        path = tmp_path / "edge.json"
        body = '{"a": "' + "x" * (MAX_CONFIG_BYTES - 9) + '"}'
        assert len(body.encode()) == MAX_CONFIG_BYTES
        path.write_text(body, encoding="utf-8")
        assert "a" in load_config_file(path)

    @pytest.mark.parametrize(
        ("name", "content", "needle"),
        [
            ("a.toml", b"x = = 1", "invalid TOML"),
            ("b.json", b"{oops", "invalid JSON"),
            ("c.json", b"[1]", "table/object"),
            ("d.json", b'"text"', "table/object"),
            ("e.toml", b"\xff\xfe\x00", "UTF-8"),
            ("f.json", b"[" * 200_000, "nested too deeply"),
        ],
    )
    def test_broken_content(self, tmp_path: Path, name: str, content: bytes, needle: str) -> None:
        path = tmp_path / name
        path.write_bytes(content)
        with pytest.raises(ConfigurationError, match=needle):
            load_config_file(path)

    def test_json_errors_report_the_position_not_the_content(self, tmp_path: Path) -> None:
        path = tmp_path / "x.json"
        path.write_text('{"secret": anb_test_syntax_leak}', encoding="utf-8")
        with pytest.raises(ConfigurationError) as info:
            load_config_file(path)
        assert "anb_test_syntax_leak" not in str(info.value)
        assert "line 1" in str(info.value)


class TestBuildConfig:
    def test_defaults(self) -> None:
        assert build_config(args()) == ClientConfig()

    def test_file_sections(self, tmp_path: Path) -> None:
        path = tmp_path / "c.toml"
        path.write_text("[events]\nconcurrency = 3\n[retry]\nmax_attempts = 2\n", encoding="utf-8")
        config = build_config(args(config=str(path)))
        assert config.events.concurrency == 3
        assert config.retry.max_attempts == 2

    def test_non_table_sections_are_rejected(self, tmp_path: Path) -> None:
        for body, section in (("http = 3\n", "http"), ("network = [1]\n", "network")):
            path = tmp_path / f"{section}.toml"
            path.write_text(body, encoding="utf-8")
            with pytest.raises(ConfigurationError, match=section):
                build_config(args(config=str(path)))

    def test_a_file_cannot_grant_admin_approval(self, tmp_path: Path) -> None:
        path = tmp_path / "c.toml"
        path.write_text(
            "[network]\nadmin_approved = true\nallow_insecure_tls = true\n", encoding="utf-8"
        )
        with pytest.raises(ConfigurationError, match="--admin-approved-network"):
            build_config(args(config=str(path)))

    def test_the_flag_grants_it(self, tmp_path: Path) -> None:
        path = tmp_path / "c.toml"
        path.write_text(
            "[network]\nallow_insecure_tls = true\n[http]\nverify_tls = false\n", encoding="utf-8"
        )
        config = build_config(args(config=str(path), admin_approved_network=True))
        assert config.network.admin_approved is True
        assert config.http.verify_tls is False

    def test_base_url_flags(self) -> None:
        config = build_config(
            args(
                base_url="http://127.0.0.1:8080",
                admin_approved_network=True,
                allow_insecure_http=True,
            )
        )
        assert config.http.base_url == "http://127.0.0.1:8080"
        assert config.network.allow_custom_base_url is True

    def test_base_url_without_approval(self) -> None:
        with pytest.raises(CliUsageError, match="--admin-approved-network"):
            build_config(args(base_url="https://x.example.org"))

    def test_insecure_without_base_url(self) -> None:
        with pytest.raises(CliUsageError, match="--base-url"):
            build_config(args(allow_insecure_http=True))

    def test_timeout_overrides_the_file(self, tmp_path: Path) -> None:
        path = tmp_path / "c.toml"
        path.write_text("[http]\ntotal_timeout = 99\n", encoding="utf-8")
        assert build_config(args(config=str(path), timeout=4.0)).http.total_timeout == 4.0

    def test_long_poll_floor(self) -> None:
        config = build_config(args(timeout=5.0), long_poll_wait=25)
        assert config.http.total_timeout == 25 + config.http.long_poll_margin + 5

    def test_long_poll_floor_leaves_a_missing_cap_alone(self, tmp_path: Path) -> None:
        path = tmp_path / "c.json"
        path.write_text('{"http": {"total_timeout": null}}', encoding="utf-8")
        assert build_config(args(config=str(path)), long_poll_wait=25).http.total_timeout is None


class TestResolveToken:
    def test_from_environment(self) -> None:
        ctx = context(environ={"ANARCHY_BOT_TOKEN": "anb_test_0123456789"})
        assert resolve_token(args(), ctx).reveal() == "anb_test_0123456789"

    def test_custom_name(self) -> None:
        ctx = context(environ={"BOT_A": "anb_test_aaaaaaaaaa"})
        assert resolve_token(args(token_env="BOT_A"), ctx).reveal() == "anb_test_aaaaaaaaaa"

    def test_missing(self) -> None:
        with pytest.raises(CliUsageError, match="ANARCHY_BOT_TOKEN"):
            resolve_token(args(), context())

    def test_the_default_name_is_not_consulted_when_another_is_chosen(self) -> None:
        ctx = context(environ={"ANARCHY_BOT_TOKEN": "anb_test_wrongone123"})
        with pytest.raises(CliUsageError, match="OTHER"):
            resolve_token(args(token_env="OTHER"), ctx)

    def test_prompt_needs_a_tty(self) -> None:
        with pytest.raises(CliUsageError, match="interactive terminal"):
            resolve_token(args(prompt_token=True), context(prompt_secret=lambda _p: "x"))

    def test_prompt(self) -> None:
        class Tty(io.StringIO):
            def isatty(self) -> bool:
                return True

        ctx = context(stdin=Tty(), prompt_secret=lambda _p: "  anb_test_prompted123  \n")
        assert resolve_token(args(prompt_token=True), ctx).reveal() == "anb_test_prompted123"

    @pytest.mark.parametrize("bad", ["a b", "a\tb", "caf" + chr(0xE9), "x" * 600])
    def test_invalid_tokens_are_a_configuration_error_without_the_value(self, bad: str) -> None:
        ctx = context(environ={"ANARCHY_BOT_TOKEN": bad})
        with pytest.raises(ConfigurationError) as info:
            resolve_token(args(), ctx)
        assert bad not in str(info.value)


class TestContextDefaults:
    def test_default_streams_and_environment(self) -> None:
        import os

        ctx = make_context(
            stdout=None,
            stderr=None,
            stdin=None,
            environ=None,
            client_factory=None,
            prompt_secret=None,
            confirm=None,
            now=None,
        )
        assert ctx.stdout is sys.stdout
        assert ctx.stderr is sys.stderr
        assert ctx.stdin is sys.stdin
        assert ctx.environ is os.environ
        assert ctx.utcnow().tzinfo is not None

    @pytest.mark.parametrize(
        ("answer", "expected"),
        [
            ("y\n", True),
            ("YES\n", True),
            ("n\n", False),
            ("\n", False),
            ("", False),
            ("maybe\n", False),
        ],
    )
    def test_default_confirm_reads_a_line_from_stdin(self, answer: str, expected: bool) -> None:
        err = io.StringIO()
        ctx = context(stdin=io.StringIO(answer), stderr=err)
        assert ctx.confirm("Proceed?") is expected
        assert err.getvalue() == "Proceed? [y/N]: "

    def test_default_prompt_uses_getpass_on_stderr(self, monkeypatch: pytest.MonkeyPatch) -> None:
        import getpass

        seen: dict[str, Any] = {}

        def fake_getpass(prompt: str, stream: Any = None) -> str:
            seen["prompt"], seen["stream"] = prompt, stream
            return "typed"

        monkeypatch.setattr(getpass, "getpass", fake_getpass)
        err = io.StringIO()
        ctx = context(stderr=err)
        assert ctx.prompt_secret("Token: ") == "typed"
        assert seen == {"prompt": "Token: ", "stream": err}


class TestIsTty:
    def test_objects_without_isatty(self) -> None:
        assert is_tty(object()) is False

    def test_closed_streams(self) -> None:
        stream = io.StringIO()
        stream.close()
        assert is_tty(stream) is False

    def test_a_tty(self) -> None:
        class Tty(io.StringIO):
            def isatty(self) -> bool:
                return True

        assert is_tty(Tty()) is True

    def test_isatty_raising_oserror(self) -> None:
        class Broken:
            def isatty(self) -> bool:
                raise OSError

        assert is_tty(Broken()) is False
