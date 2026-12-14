"""SA-03: the administrator network policy must hold even for configs built with pydantic escape hatches.

``ClientConfig(...)`` and ``ClientConfig.model_copy(update=...)`` validate the policy, but
``model_construct`` skips every validator. A transport that is about to open *real* sockets therefore
re-checks the policy so a bot token can never be sent to an unapproved origin / over plain http / with
verification disabled just because a config object was assembled without validation."""

from __future__ import annotations

import httpx
import pytest

from AnarchyBots.auth import StaticCredentialProvider
from AnarchyBots.config import ClientConfig, HTTPConfig, NetworkConfig
from AnarchyBots.exceptions import ConfigurationError
from AnarchyBots.transport import AsyncTransport, Transport

CREDS = StaticCredentialProvider("anb_test_0123456789abcdef")


def _unvalidated(**http: object) -> ClientConfig:
    """A config that never went through validation (trusted-code escape hatch)."""
    return ClientConfig.model_construct(
        http=HTTPConfig.model_construct(**{**HTTPConfig().model_dump(), **http}),
        network=NetworkConfig(),
    )


@pytest.mark.security
@pytest.mark.parametrize(
    "http",
    [
        {"base_url": "https://evil.example"},
        {"base_url": "http://api.anarchyapps.org"},
        {"verify_tls": False},
        {"verify_tls": "ca-bundle.pem"},
    ],
)
def test_real_async_transport_rejects_unapproved_unvalidated_config(
    http: dict[str, object],
) -> None:
    with pytest.raises(ConfigurationError):
        AsyncTransport(_unvalidated(**http), CREDS)


@pytest.mark.security
def test_real_sync_transport_rejects_unapproved_unvalidated_config() -> None:
    with pytest.raises(ConfigurationError):
        Transport(_unvalidated(base_url="https://evil.example"), CREDS)


@pytest.mark.security
def test_unvalidated_proxy_without_admin_approval_is_rejected() -> None:
    from pydantic import SecretStr

    config = ClientConfig.model_construct(
        http=HTTPConfig(),
        network=NetworkConfig.model_construct(
            admin_approved=False, proxy_url=SecretStr("http://u:p@proxy.example:3128")
        ),
    )
    with pytest.raises(ConfigurationError) as info:
        AsyncTransport(config, CREDS)
    assert "p@proxy" not in str(info.value)  # the proxy credentials never reach the message


@pytest.mark.security
async def test_valid_default_and_approved_configs_still_work() -> None:
    transport = AsyncTransport(ClientConfig(), CREDS)
    await transport.aclose()
    local = ClientConfig.development(local_base_url="http://127.0.0.1:9")
    approved = AsyncTransport(local, CREDS)
    await approved.aclose()


@pytest.mark.security
async def test_injected_test_transports_skip_the_socket_policy() -> None:
    """Unit tests inject an httpx transport (no sockets): the policy is about real connections."""
    config = _unvalidated(base_url="http://mock.invalid")
    transport = AsyncTransport(
        config, CREDS, httpx_transport=httpx.MockTransport(lambda r: httpx.Response(200))
    )
    await transport.aclose()


@pytest.mark.security
def test_model_copy_on_the_aggregate_still_revalidates() -> None:
    config = ClientConfig()
    with pytest.raises(ConfigurationError):
        config.model_copy(update={"http": {"base_url": "https://evil.example"}})
