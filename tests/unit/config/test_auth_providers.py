"""Credential providers and credential resolution (no implicit environment access)."""

from __future__ import annotations

import pytest

from AnarchyBots.auth import (
    CallableCredentialProvider,
    CredentialProvider,
    EnvCredentialProvider,
    SecretToken,
    StaticCredentialProvider,
    resolve_credentials,
)
from AnarchyBots.exceptions import ConfigurationError

TOKEN = "anb_test_0123456789abcdef0123456789abcdef"


# --------------------------------------------------------------------------- static


def test_static_provider() -> None:
    provider = StaticCredentialProvider(TOKEN)
    assert isinstance(provider, CredentialProvider)
    assert provider.get_token() == SecretToken(TOKEN)
    assert provider.get_token() is provider.get_token()
    assert TOKEN not in repr(provider)
    assert repr(provider).startswith("StaticCredentialProvider(token=SecretToken(")


def test_static_provider_validates_at_construction() -> None:
    with pytest.raises(ConfigurationError):
        StaticCredentialProvider("")
    with pytest.raises(ConfigurationError):
        StaticCredentialProvider("has space")


def test_static_provider_accepts_secret_token() -> None:
    token = SecretToken(TOKEN)
    assert StaticCredentialProvider(token).get_token() is token


# --------------------------------------------------------------------------- env (opt-in)


def test_env_provider_reads_on_every_call_so_rotation_is_honoured() -> None:
    env = {"ANARCHY_BOT_TOKEN": TOKEN}
    provider = EnvCredentialProvider(environ=env)
    assert provider.var == "ANARCHY_BOT_TOKEN"
    assert provider.get_token().reveal() == TOKEN
    env["ANARCHY_BOT_TOKEN"] = "anb_rotated_value_1234"
    assert provider.get_token().reveal() == "anb_rotated_value_1234"


def test_env_provider_defaults_to_the_process_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MY_BOT_TOKEN", TOKEN)
    assert EnvCredentialProvider("MY_BOT_TOKEN").get_token().reveal() == TOKEN
    monkeypatch.delenv("MY_BOT_TOKEN")
    with pytest.raises(ConfigurationError, match="MY_BOT_TOKEN is not set"):
        EnvCredentialProvider("MY_BOT_TOKEN").get_token()


def test_env_provider_strips_surrounding_whitespace_only() -> None:
    assert (
        EnvCredentialProvider(environ={"ANARCHY_BOT_TOKEN": f" {TOKEN}\r\n"}).get_token().reveal()
        == TOKEN
    )
    with pytest.raises(ConfigurationError, match="printable ASCII"):
        EnvCredentialProvider(environ={"ANARCHY_BOT_TOKEN": "inner space"}).get_token()


@pytest.mark.parametrize("value", [None, "", "   \n"])
def test_env_provider_missing_or_empty(value: str | None) -> None:
    env = {} if value is None else {"ANARCHY_BOT_TOKEN": value}
    with pytest.raises(ConfigurationError, match="not set or empty"):
        EnvCredentialProvider(environ=env).get_token()


@pytest.mark.parametrize("var", ["", "A=B", "A\x00B"])
def test_env_provider_rejects_invalid_variable_names(var: str) -> None:
    with pytest.raises(ConfigurationError, match="variable name"):
        EnvCredentialProvider(var)


def test_env_provider_repr_shows_the_variable_not_the_value() -> None:
    provider = EnvCredentialProvider(environ={"ANARCHY_BOT_TOKEN": TOKEN})
    assert "ANARCHY_BOT_TOKEN" in repr(provider)
    assert TOKEN not in repr(provider)


def test_nothing_reads_the_environment_unless_the_provider_is_used(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("ANARCHY_BOT_TOKEN", TOKEN)
    with pytest.raises(ConfigurationError, match="no credentials"):
        resolve_credentials()


# --------------------------------------------------------------------------- callable


def test_callable_provider() -> None:
    calls: list[int] = []

    def fetch() -> str:
        calls.append(1)
        return TOKEN

    provider = CallableCredentialProvider(fetch)
    assert provider.get_token().reveal() == TOKEN
    assert provider.get_token().reveal() == TOKEN
    assert len(calls) == 2  # looked up each time
    assert repr(provider) == "CallableCredentialProvider(fn=<callable>)"


def test_callable_provider_accepts_secret_tokens() -> None:
    assert CallableCredentialProvider(lambda: SecretToken(TOKEN)).get_token() == SecretToken(TOKEN)


def test_callable_provider_validates_what_the_callable_returns() -> None:
    with pytest.raises(ConfigurationError, match="printable ASCII"):
        CallableCredentialProvider(lambda: "bad token").get_token()
    with pytest.raises(ConfigurationError, match="must return a token, not int"):
        CallableCredentialProvider(lambda: 5).get_token()  # type: ignore[arg-type,return-value]


def test_callable_provider_wraps_failures_without_leaking_their_message() -> None:
    def boom() -> str:
        raise RuntimeError(f"vault said no for {TOKEN}")

    with pytest.raises(ConfigurationError, match="raised RuntimeError") as exc_info:
        CallableCredentialProvider(boom).get_token()
    assert TOKEN not in str(exc_info.value)
    assert isinstance(exc_info.value.__cause__, RuntimeError)


def test_callable_provider_rejects_coroutines_and_closes_them() -> None:
    async def lookup() -> str:
        return TOKEN  # pragma: no cover - never awaited

    with pytest.raises(ConfigurationError, match="coroutine"):
        CallableCredentialProvider(lookup).get_token()  # type: ignore[arg-type]


def test_callable_provider_requires_a_callable() -> None:
    with pytest.raises(ConfigurationError, match="needs a callable"):
        CallableCredentialProvider("not callable")  # type: ignore[arg-type]


# --------------------------------------------------------------------------- resolve_credentials


def test_resolve_with_token_builds_a_fresh_static_provider_each_time() -> None:
    a = resolve_credentials(token=TOKEN)
    b = resolve_credentials(token=TOKEN)
    assert isinstance(a, StaticCredentialProvider)
    assert a is not b  # credentials are never silently shared between clients
    assert a.get_token() == b.get_token()


def test_resolve_with_explicit_provider_returns_it() -> None:
    provider = EnvCredentialProvider(environ={"ANARCHY_BOT_TOKEN": TOKEN})
    assert resolve_credentials(credentials=provider) is provider


def test_resolve_requires_exactly_one_source() -> None:
    with pytest.raises(ConfigurationError, match="not both"):
        resolve_credentials(token=TOKEN, credentials=StaticCredentialProvider(TOKEN))
    with pytest.raises(ConfigurationError, match="no credentials"):
        resolve_credentials()


def test_resolve_rejects_objects_that_are_not_providers() -> None:
    with pytest.raises(ConfigurationError, match="get_token"):
        resolve_credentials(credentials=object())  # type: ignore[arg-type]


def test_resolve_validates_the_token() -> None:
    with pytest.raises(ConfigurationError):
        resolve_credentials(token="bad\ntoken")


def test_duck_typed_providers_satisfy_the_protocol() -> None:
    class Mine:
        def get_token(self) -> SecretToken:
            return SecretToken(TOKEN)

    assert isinstance(Mine(), CredentialProvider)
    assert resolve_credentials(credentials=Mine()).get_token() == SecretToken(TOKEN)
