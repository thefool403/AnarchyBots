"""``anarchy-bot validate-config``: offline validation of TOML/JSON configuration files."""

from __future__ import annotations

import json
from typing import TYPE_CHECKING

import pytest

if TYPE_CHECKING:
    from pathlib import Path

    from conftest import World  # pragma: no cover

VALID_TOML = """
[http]
read_timeout = 12.5
max_connections = 40

[retry]
max_attempts = 5

[webhook]
secrets = ["whsec_super_secret_value_1", "whsec_super_secret_value_2"]

[storage]
backend = "redis"
redis_url = "redis://:hunter2pw@cache.internal:6379/0"
"""


def write(tmp_path: Path, name: str, text: str) -> str:
    path = tmp_path / name
    path.write_text(text, encoding="utf-8")
    return str(path)


class TestValid:
    def test_toml_lists_non_default_settings_and_masks_secrets(
        self, world: World, tmp_path: Path
    ) -> None:
        result = world.run("validate-config", write(tmp_path, "bot.toml", VALID_TOML), env={})
        assert result.code == 0, result.err
        assert "The configuration is valid." in result.out
        assert "http.read_timeout" in result.out
        assert "12.5" in result.out
        assert "retry.max_attempts" in result.out
        for secret in ("whsec_super_secret_value_1", "whsec_super_secret_value_2", "hunter2pw"):
            assert secret not in result.both
        assert "***" in result.out
        assert world.server.requests == []

    def test_json_output(self, world: World, tmp_path: Path) -> None:
        result = world.run(
            "validate-config", write(tmp_path, "bot.toml", VALID_TOML), "--json", env={}
        )
        data = json.loads(result.out)
        assert data["valid"] is True
        assert data["config"]["http"]["read_timeout"] == 12.5
        assert "whsec_super_secret_value_1" not in result.out
        assert data["config"]["webhook"]["secrets"] == ["***", "***"]

    def test_json_file(self, world: World, tmp_path: Path) -> None:
        path = write(tmp_path, "bot.json", json.dumps({"retry": {"max_attempts": 2}}))
        result = world.run("validate-config", path, env={})
        assert result.code == 0
        assert "retry.max_attempts" in result.out

    def test_empty_file_means_defaults(self, world: World, tmp_path: Path) -> None:
        result = world.run("validate-config", write(tmp_path, "empty.toml", ""), env={})
        assert result.code == 0
        assert "defaults everywhere" in result.out

    def test_config_option_is_equivalent_to_the_positional_file(
        self, world: World, tmp_path: Path
    ) -> None:
        path = write(tmp_path, "bot.toml", VALID_TOML)
        a = world.run("validate-config", path, "--json", env={})
        b = world.run("validate-config", "--config", path, "--json", env={})
        assert a.code == b.code == 0
        assert a.out == b.out

    def test_needs_no_token_and_never_builds_a_client(self, world: World, tmp_path: Path) -> None:
        def boom(*_a: object) -> None:
            raise AssertionError("validate-config must not create a client")

        path = write(tmp_path, "bot.toml", VALID_TOML)
        assert world.run("validate-config", path, env={}, factory=boom).code == 0


class TestInvalid:
    def test_out_of_range_value(self, world: World, tmp_path: Path) -> None:
        path = write(tmp_path, "bad.toml", "[retry]\nmax_attempts = 0\n")
        result = world.run("validate-config", path, env={})
        assert result.code == 1
        assert "invalid configuration" in result.err
        assert "max_attempts" in result.err

    def test_json_mode_reports_validity_on_stdout(self, world: World, tmp_path: Path) -> None:
        path = write(tmp_path, "bad.toml", "[retry]\nmax_attempts = 0\n")
        result = world.run("validate-config", path, "--json", env={})
        assert result.code == 1
        data = json.loads(result.out)
        assert data["valid"] is False
        assert "max_attempts" in data["error"]

    def test_unknown_key_names_the_key_but_never_its_value(
        self, world: World, tmp_path: Path
    ) -> None:
        path = write(tmp_path, "bad.toml", 'token = "anb_test_leaked_in_a_config_file_zzzz"\n')
        result = world.run("validate-config", path, env={})
        assert result.code == 1
        assert "token" in result.err
        assert "anb_test_leaked_in_a_config_file_zzzz" not in result.both

    def test_secret_value_of_an_invalid_field_is_not_echoed(
        self, world: World, tmp_path: Path
    ) -> None:
        path = write(
            tmp_path,
            "bad.toml",
            '[storage]\nbackend = "memory"\nredis_url = "redis://:topsecretpw@h/0"\n',
        )
        result = world.run("validate-config", path, env={})
        assert result.code == 1
        assert "topsecretpw" not in result.both

    @pytest.mark.parametrize(
        ("name", "text", "needle"),
        [
            ("syntax.toml", "this is = = not toml", "invalid TOML"),
            ("syntax.json", "{not json", "invalid JSON"),
            ("array.json", "[1, 2, 3]", "table/object"),
            ("section.toml", "http = 5\n", "http"),
        ],
    )
    def test_broken_files(
        self, world: World, tmp_path: Path, name: str, text: str, needle: str
    ) -> None:
        result = world.run("validate-config", write(tmp_path, name, text), env={})
        assert result.code == 1
        assert needle in result.err

    def test_missing_file(self, world: World, tmp_path: Path) -> None:
        result = world.run("validate-config", str(tmp_path / "nope.toml"), env={})
        assert result.code == 1
        assert "cannot read config file" in result.err

    def test_oversized_file(self, world: World, tmp_path: Path) -> None:
        path = write(tmp_path, "huge.json", '{"x": "' + "a" * (1_048_576 + 10) + '"}')
        result = world.run("validate-config", path, env={})
        assert result.code == 1
        assert "larger than 1 MiB" in result.err

    def test_not_utf8(self, world: World, tmp_path: Path) -> None:
        path = tmp_path / "latin1.toml"
        path.write_bytes(b"[retry]\n# caf\xe9\nmax_attempts = 2\n")
        result = world.run("validate-config", str(path), env={})
        assert result.code == 1
        assert "UTF-8" in result.err

    def test_deeply_nested_json_does_not_crash(self, world: World, tmp_path: Path) -> None:
        path = write(tmp_path, "deep.json", "[" * 100_000 + "]" * 100_000)
        result = world.run("validate-config", path, env={})
        assert result.code == 1
        assert "Traceback" not in result.both


class TestUsage:
    def test_no_file_is_a_usage_error(self, world: World) -> None:
        result = world.run("validate-config", env={})
        assert result.code == 2
        assert "needs a file" in result.err

    def test_unsupported_extension(self, world: World, tmp_path: Path) -> None:
        result = world.run("validate-config", write(tmp_path, "bot.yaml", "a: 1"), env={})
        assert result.code == 2
        assert ".toml or .json" in result.err


class TestNetworkPolicy:
    PROXY = '[network]\nproxy_url = "http://user:proxysecret@proxy.internal:3128"\n'

    def test_a_proxy_in_the_file_needs_the_command_line_approval(
        self, world: World, tmp_path: Path
    ) -> None:
        result = world.run("validate-config", write(tmp_path, "p.toml", self.PROXY), env={})
        assert result.code == 1
        assert "--admin-approved-network" in result.err
        assert "proxysecret" not in result.both

    def test_a_file_cannot_approve_its_own_network_settings(
        self, world: World, tmp_path: Path
    ) -> None:
        text = "[network]\nadmin_approved = true\n" + self.PROXY.split("\n", 1)[1]
        result = world.run("validate-config", write(tmp_path, "p.toml", text), env={})
        assert result.code == 1
        assert "--admin-approved-network" in result.err

    def test_with_the_flag_it_is_accepted_and_the_proxy_stays_masked(
        self, world: World, tmp_path: Path
    ) -> None:
        result = world.run(
            "validate-config",
            write(tmp_path, "p.toml", self.PROXY),
            "--admin-approved-network",
            env={},
        )
        assert result.code == 0, result.err
        assert "proxysecret" not in result.both
        assert "network.proxy_url" in result.out

    def test_insecure_tls_and_custom_urls_follow_the_same_rule(
        self, world: World, tmp_path: Path
    ) -> None:
        path = write(tmp_path, "t.toml", "[http]\nverify_tls = false\n")
        assert world.run("validate-config", path, env={}).code == 1
