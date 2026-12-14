"""Token sources, network-policy flags and timeouts: what config the CLI hands to the client."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

import pytest

from AnarchyBots import AnarchyClient

if TYPE_CHECKING:
    from collections.abc import Sequence

    from AnarchyBots.auth import SecretToken
    from AnarchyBots.config import ClientConfig
    from conftest import World  # pragma: no cover


class Capture:
    """A client factory that records what the CLI built, then delegates to the fake server."""

    def __init__(self, world: World) -> None:
        self.world = world
        self.calls: list[tuple[SecretToken, ClientConfig]] = []

    def __call__(
        self, token: SecretToken, config: ClientConfig, hooks: Sequence[object]
    ) -> AnarchyClient:
        self.calls.append((token, config))
        return AnarchyClient(
            token=token,
            config=config,
            hooks=list(hooks),
            httpx_transport=self.world.server.sync_transport(),
        )


@pytest.fixture
def capture(world: World) -> Capture:
    return Capture(world)


class TestTokenSources:
    def test_default_environment_variable(self, world: World, capture: Capture) -> None:
        assert world.run("me", factory=capture).code == 0
        assert capture.calls[0][0].reveal() == world.bot.token

    def test_custom_environment_variable_name(self, world: World, capture: Capture) -> None:
        result = world.run(
            "me", "--token-env", "MY_BOT", env={"MY_BOT": world.bot.token}, factory=capture
        )
        assert result.code == 0, result.err
        assert capture.calls[0][0].reveal() == world.bot.token

    def test_surrounding_whitespace_in_the_variable_is_trimmed(self, world: World) -> None:
        result = world.run("me", env={"ANARCHY_BOT_TOKEN": f"  {world.bot.token}\n"})
        assert result.code == 0, result.err

    def test_missing_token_is_a_usage_error_naming_the_variable(self, world: World) -> None:
        result = world.run("me", env={})
        assert result.code == 2
        assert "ANARCHY_BOT_TOKEN" in result.err
        assert "never accepted as a command-line argument" in result.err
        assert world.server.requests == []

    def test_blank_variable_counts_as_missing(self, world: World) -> None:
        assert world.run("me", env={"ANARCHY_BOT_TOKEN": "   "}).code == 2

    def test_malformed_token_is_a_failure_that_never_echoes_it(self, world: World) -> None:
        bad = "anb_test_has a space inside"
        result = world.run("me", env={"ANARCHY_BOT_TOKEN": bad})
        assert result.code == 1
        assert "has a space" not in result.both
        assert world.server.requests == []

    @pytest.mark.parametrize("name", ["", "1ABC", "A B", "A-B", "A=B", "$(id)"])
    def test_bad_variable_names_are_rejected(self, world: World, name: str) -> None:
        result = world.run("me", "--token-env", name)
        assert result.code == 2
        assert world.server.requests == []

    def test_prompt_requires_a_terminal(self, world: World) -> None:
        result = world.run("me", "--prompt-token", env={})
        assert result.code == 2
        assert "interactive terminal" in result.err
        assert world.server.requests == []

    def test_prompt_on_a_terminal_reads_the_hidden_prompt(
        self, world: World, capture: Capture
    ) -> None:
        prompts: list[str] = []

        def prompt(text: str) -> str:
            prompts.append(text)
            return world.bot.token + "\n"

        result = world.run(
            "me", "--prompt-token", env={}, tty=True, prompt_secret=prompt, factory=capture
        )
        assert result.code == 0, result.err
        assert prompts == ["Bot token (input hidden): "]
        assert capture.calls[0][0].reveal() == world.bot.token
        assert world.bot.token not in result.both

    def test_prompt_takes_precedence_over_the_environment(
        self, world: World, capture: Capture
    ) -> None:
        result = world.run(
            "me",
            "--prompt-token",
            env={"ANARCHY_BOT_TOKEN": "anb_test_from_environment_xxxxxxxx"},
            tty=True,
            prompt_secret=lambda _p: world.bot.token,
            factory=capture,
        )
        assert result.code == 0
        assert capture.calls[0][0].reveal() == world.bot.token


class TestNetworkPolicy:
    def test_official_origin_by_default_and_anarchy_api_is_never_read(
        self, world: World, capture: Capture
    ) -> None:
        env = {"ANARCHY_BOT_TOKEN": world.bot.token, "ANARCHY_API": "https://evil.example.org"}
        assert world.run("me", env=env, factory=capture).code == 0
        config = capture.calls[0][1]
        assert config.http.base_url == "https://api.anarchyapps.org"
        assert config.network.admin_approved is False

    def test_base_url_requires_the_admin_flag(self, world: World, capture: Capture) -> None:
        result = world.run("me", "--base-url", "https://elsewhere.example.org", factory=capture)
        assert result.code == 2
        assert "--admin-approved-network" in result.err
        assert capture.calls == []

    def test_base_url_with_the_admin_flag(self, world: World, capture: Capture) -> None:
        result = world.run(
            "me",
            "--base-url",
            "https://mock.example.org",
            "--admin-approved-network",
            factory=capture,
        )
        assert result.code == 0, result.err
        config = capture.calls[0][1]
        assert config.http.base_url == "https://mock.example.org"
        assert config.network.admin_approved is True
        assert config.network.allow_insecure_http is False

    def test_plain_http_needs_its_own_flag(self, world: World, capture: Capture) -> None:
        result = world.run(
            "me", "--base-url", "http://127.0.0.1:9", "--admin-approved-network", factory=capture
        )
        assert result.code == 1
        assert "http" in result.err
        assert capture.calls == []

    def test_plain_http_with_both_flags(self, world: World, capture: Capture) -> None:
        result = world.run(
            "me",
            "--base-url",
            "http://127.0.0.1:9",
            "--admin-approved-network",
            "--allow-insecure-http",
            factory=capture,
        )
        assert result.code == 0, result.err
        assert capture.calls[0][1].network.allow_insecure_http is True

    def test_insecure_flag_alone_is_a_usage_error(self, world: World) -> None:
        result = world.run("me", "--allow-insecure-http")
        assert result.code == 2
        assert "--base-url" in result.err

    def test_admin_flag_alone_changes_nothing(self, world: World, capture: Capture) -> None:
        assert world.run("me", "--admin-approved-network", factory=capture).code == 0
        assert capture.calls[0][1].http.base_url == "https://api.anarchyapps.org"

    def test_a_credentialed_base_url_is_rejected(self, world: World) -> None:
        result = world.run(
            "me", "--base-url", "https://user:pw@mock.example.org", "--admin-approved-network"
        )
        assert result.code == 1
        assert "pw" not in result.both.replace("pwd", "")  # the password is never echoed


class TestTimeout:
    def test_timeout_sets_the_total_budget(self, world: World, capture: Capture) -> None:
        assert world.run("me", "--timeout", "7.5", factory=capture).code == 0
        assert capture.calls[0][1].http.total_timeout == 7.5

    @pytest.mark.parametrize("value", ["0", "-3", "nan", "inf", "abc", "99999"])
    def test_bad_timeouts(self, world: World, value: str) -> None:
        assert world.run("me", "--timeout", value).code == 2

    def test_long_poll_wait_raises_a_too_small_budget(self, world: World, capture: Capture) -> None:
        assert world.run("events", "--wait", "20", "--timeout", "5", factory=capture).code == 0
        http = capture.calls[0][1].http
        assert http.total_timeout is not None
        assert http.total_timeout >= 20 + http.long_poll_margin

    def test_a_generous_budget_is_left_alone(self, world: World, capture: Capture) -> None:
        assert world.run("events", "--wait", "5", "--timeout", "300", factory=capture).code == 0
        assert capture.calls[0][1].http.total_timeout == 300


class TestRealClientFactory:
    def test_the_default_factory_builds_a_real_client_with_the_given_config(self) -> None:
        from AnarchyBots.auth import SecretToken
        from AnarchyBots.cli._context import default_client_factory
        from AnarchyBots.config import ClientConfig

        token = SecretToken("anb_test_0123456789abcdef0123456789abcdef")
        client: Any = default_client_factory(token, ClientConfig(), [])
        try:
            assert isinstance(client, AnarchyClient)
            assert client.config == ClientConfig()
        finally:
            client.close()
