"""Administrator-approved networking policy (master prompt §9 / §28)."""

from __future__ import annotations

import pytest
from pydantic import SecretStr

from AnarchyBots.config import ClientConfig, HTTPConfig, NetworkConfig
from AnarchyBots.exceptions import ConfigurationError

PROXY = "http://proxyuser:proxypass@proxy.internal:3128"


def test_defaults_are_the_official_origin_and_no_network_changes() -> None:
    cfg = ClientConfig()
    assert cfg.network == NetworkConfig()
    assert cfg.network.admin_approved is False
    assert cfg.network.proxy_url is None


@pytest.mark.parametrize(
    "kwargs",
    [
        {"proxy_url": SecretStr(PROXY)},
        {"allow_custom_base_url": True},
        {"allow_insecure_http": True},
        {"allow_insecure_tls": True},
    ],
)
def test_network_changes_need_admin_approval(kwargs: dict[str, object]) -> None:
    with pytest.raises(ConfigurationError, match="admin_approved=True"):
        NetworkConfig(**kwargs)
    assert NetworkConfig(admin_approved=True, **kwargs).admin_approved is True


def test_admin_approval_alone_changes_nothing() -> None:
    cfg = ClientConfig(network=NetworkConfig(admin_approved=True))
    assert cfg.http.base_url == "https://api.anarchyapps.org"


def test_custom_base_url_requires_the_specific_flag() -> None:
    http = HTTPConfig(base_url="https://mock.example.test")
    with pytest.raises(ConfigurationError, match="allow_custom_base_url"):
        ClientConfig(http=http)
    # admin approval without the specific flag is still not enough
    with pytest.raises(ConfigurationError, match="allow_custom_base_url"):
        ClientConfig(http=http, network=NetworkConfig(admin_approved=True))
    cfg = ClientConfig(
        http=http, network=NetworkConfig(admin_approved=True, allow_custom_base_url=True)
    )
    assert cfg.http.base_url == "https://mock.example.test"


def test_plain_http_requires_the_insecure_http_flag_in_addition() -> None:
    http = HTTPConfig(base_url="http://127.0.0.1:8080")
    only_custom = NetworkConfig(admin_approved=True, allow_custom_base_url=True)
    with pytest.raises(ConfigurationError, match="plain http://"):
        ClientConfig(http=http, network=only_custom)
    only_insecure = NetworkConfig(admin_approved=True, allow_insecure_http=True)
    with pytest.raises(ConfigurationError, match="allow_custom_base_url"):
        ClientConfig(http=http, network=only_insecure)
    both = NetworkConfig(admin_approved=True, allow_custom_base_url=True, allow_insecure_http=True)
    assert ClientConfig(http=http, network=both).http.base_url == "http://127.0.0.1:8080"


def test_localhost_is_not_special_cased() -> None:
    with pytest.raises(ConfigurationError):
        ClientConfig(http=HTTPConfig(base_url="http://localhost:9"))


def test_official_origin_spelled_differently_is_still_official() -> None:
    cfg = ClientConfig(http=HTTPConfig(base_url="HTTPS://API.anarchyapps.org:443/"))
    assert cfg.http.base_url == "https://api.anarchyapps.org"


def test_disabling_tls_verification_needs_the_dedicated_flag() -> None:
    http = HTTPConfig(verify_tls=False)
    with pytest.raises(ConfigurationError, match="allow_insecure_tls"):
        ClientConfig(http=http)
    with pytest.raises(ConfigurationError, match="allow_insecure_tls"):
        ClientConfig(http=http, network=NetworkConfig(admin_approved=True))
    cfg = ClientConfig(
        http=http, network=NetworkConfig(admin_approved=True, allow_insecure_tls=True)
    )
    assert cfg.http.verify_tls is False


def test_custom_ca_bundle_needs_admin_approval() -> None:
    http = HTTPConfig(verify_tls="/etc/ssl/corp-ca.pem")
    with pytest.raises(ConfigurationError, match="custom CA bundle"):
        ClientConfig(http=http)
    assert ClientConfig(http=http, network=NetworkConfig(admin_approved=True)).http.verify_tls


@pytest.mark.parametrize(
    "url",
    [
        "http://proxy.internal:3128",
        "https://proxy.internal",
        "socks5://127.0.0.1:1080",
        "socks5h://user:pw@127.0.0.1:1080",
    ],
)
def test_valid_proxy_urls(url: str) -> None:
    net = NetworkConfig(admin_approved=True, proxy_url=SecretStr(url))
    assert net.proxy_url is not None
    assert net.proxy_url.get_secret_value() == url


@pytest.mark.parametrize(
    "url",
    ["", "proxy.internal:3128", "ftp://proxy.internal", "http://", "http://a b", "http://x:y"],
)
def test_invalid_proxy_urls(url: str) -> None:
    with pytest.raises(ConfigurationError, match="proxy_url"):
        NetworkConfig(admin_approved=True, proxy_url=SecretStr(url))


def test_proxy_credentials_never_appear_in_errors_repr_or_dumps() -> None:
    net = NetworkConfig(admin_approved=True, proxy_url=SecretStr(PROXY))
    cfg = ClientConfig(network=net)
    for text in (
        repr(net),
        str(net),
        repr(cfg),
        str(cfg),
        net.model_dump_json(),
        cfg.model_dump_json(),
    ):
        assert "proxypass" not in text
        assert "proxyuser" not in text
    assert "proxypass" not in repr(cfg.safe_dump())
    assert cfg.safe_dump()["network"]["proxy_url"] == "***"

    with pytest.raises(ConfigurationError) as exc_info:
        NetworkConfig(admin_approved=True, proxy_url=SecretStr("ftp://leak:topsecret@proxy"))
    assert "topsecret" not in str(exc_info.value)
    assert "leak" not in str(exc_info.value)


def test_model_copy_cannot_bypass_the_policy() -> None:
    cfg = ClientConfig()
    with pytest.raises(ConfigurationError, match="allow_custom_base_url"):
        cfg.model_copy(update={"http": HTTPConfig(base_url="https://evil.example.test")})
    with pytest.raises(ConfigurationError, match="admin_approved=True"):
        cfg.network.model_copy(update={"proxy_url": SecretStr(PROXY)})
    with pytest.raises(ConfigurationError, match="unknown field"):
        cfg.model_copy(update={"nope": 1})
    ok = cfg.model_copy(update={"http": HTTPConfig(read_timeout=7.0)})
    assert ok.http.read_timeout == 7.0
    assert cfg.http.read_timeout == 30.0  # original untouched


def test_model_copy_without_update_returns_equal_config() -> None:
    cfg = ClientConfig.development()
    assert cfg.model_copy() == cfg
    assert cfg.model_copy(deep=True) == cfg


def test_explicit_none_proxy_needs_no_approval() -> None:
    assert NetworkConfig(proxy_url=None).proxy_url is None


def test_proxy_only_from_env_leaves_the_base_url_alone() -> None:
    cfg = ClientConfig.from_env(
        environ={"ANARCHY_PROXY_URL": "http://proxy.internal:3128"}, allow_network_from_env=True
    )
    assert cfg.http.base_url == "https://api.anarchyapps.org"
    assert cfg.network.admin_approved
    assert not cfg.network.allow_custom_base_url
    assert cfg.network.proxy_url is not None
