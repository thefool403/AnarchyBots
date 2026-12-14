"""Shared TLS context (``tls_context=``): reuse, policy, mutual exclusion, and secrecy."""

# ruff: noqa: PT018

from __future__ import annotations

import ssl
from typing import Any

import certifi
import httpx
import pytest

from AnarchyBots import AnarchyClient, AsyncAnarchyClient
from AnarchyBots.config import ClientConfig, HTTPConfig, NetworkConfig
from AnarchyBots.exceptions import ConfigurationError
from AnarchyBots.transport._httpx import (
    build_client_kwargs,
    build_default_tls_context,
    check_tls_context,
)

TOKEN = "anb_test_0123456789abcdef0123456789abcdef"

INSECURE_OK = ClientConfig(network=NetworkConfig(admin_approved=True, allow_insecure_tls=True))
ADMIN_ONLY = ClientConfig(network=NetworkConfig(admin_approved=True))


def pool_context(client: Any) -> ssl.SSLContext | None:
    """The TLS context the real httpx connection pool of ``client`` will use."""
    return client._transport._client._transport._pool._ssl_context  # type: ignore[no-any-return]


def good_context() -> ssl.SSLContext:
    return ssl.create_default_context()


def no_verify_context() -> ssl.SSLContext:
    ctx = ssl.create_default_context()
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE
    return ctx


def no_hostname_context() -> ssl.SSLContext:
    ctx = ssl.create_default_context()
    ctx.check_hostname = False  # certificates are still required
    return ctx


def old_tls_context() -> ssl.SSLContext:
    ctx = ssl.create_default_context()
    ctx.minimum_version = ssl.TLSVersion.MINIMUM_SUPPORTED
    return ctx


WEAK = [
    pytest.param(no_verify_context, id="cert-none"),
    pytest.param(no_hostname_context, id="no-hostname-check"),
    pytest.param(old_tls_context, id="tls-below-1.2"),
]


# --------------------------------------------------------------------------- reuse
def test_sync_clients_share_one_context() -> None:
    ctx = good_context()
    a = AnarchyClient(TOKEN, tls_context=ctx)
    b = AnarchyClient(TOKEN, tls_context=ctx)
    try:
        assert pool_context(a) is ctx
        assert pool_context(b) is ctx
    finally:
        a.close()
        b.close()


async def test_async_clients_share_one_context() -> None:
    ctx = good_context()
    a = AsyncAnarchyClient(TOKEN, tls_context=ctx)
    b = AsyncAnarchyClient(TOKEN, tls_context=ctx)
    try:
        assert pool_context(a) is ctx
        assert pool_context(b) is ctx
    finally:
        await a.aclose()
        await b.aclose()


def test_without_the_option_each_client_builds_its_own() -> None:
    a = AnarchyClient(TOKEN)
    b = AnarchyClient(TOKEN)
    try:
        assert pool_context(a) is not pool_context(b)
    finally:
        a.close()
        b.close()


def test_closing_a_client_never_touches_the_shared_context() -> None:
    ctx = good_context()
    before = (ctx.verify_mode, ctx.check_hostname, ctx.minimum_version, ctx.options)
    first = AnarchyClient(TOKEN, tls_context=ctx)
    first.close()
    assert (ctx.verify_mode, ctx.check_hostname, ctx.minimum_version, ctx.options) == before
    ctx.cert_store_stats()  # the context is still a live, usable object
    second = AnarchyClient(TOKEN, tls_context=ctx)  # and can back a new client
    try:
        assert pool_context(second) is ctx
    finally:
        second.close()


# --------------------------------------------------------------------------- policy
@pytest.mark.parametrize("make", WEAK)
def test_weak_contexts_are_rejected_by_default(make: Any) -> None:
    with pytest.raises(ConfigurationError, match="not acceptable"):
        AnarchyClient(TOKEN, tls_context=make())


@pytest.mark.parametrize("make", WEAK)
async def test_weak_contexts_are_rejected_by_default_async(make: Any) -> None:
    with pytest.raises(ConfigurationError, match="not acceptable"):
        AsyncAnarchyClient(TOKEN, tls_context=make())


@pytest.mark.parametrize("make", WEAK)
def test_weak_contexts_need_admin_approval_and_the_specific_flag(make: Any) -> None:
    with pytest.raises(ConfigurationError):
        AnarchyClient(TOKEN, config=ADMIN_ONLY, tls_context=make())  # admin alone is not enough
    ctx = make()
    client = AnarchyClient(TOKEN, config=INSECURE_OK, tls_context=ctx)
    try:
        assert pool_context(client) is ctx
    finally:
        client.close()


def test_rejection_message_names_the_problems_but_never_the_context() -> None:
    with pytest.raises(ConfigurationError) as info:
        AnarchyClient(TOKEN, tls_context=no_verify_context())
    text = str(info.value)
    assert "verify_mode" in text
    assert "object at 0x" not in text
    assert TOKEN not in text


def test_a_non_context_is_rejected() -> None:
    with pytest.raises(ConfigurationError, match=r"ssl\.SSLContext"):
        check_tls_context(object(), ClientConfig())


def test_tls_context_cannot_be_combined_with_verify_false() -> None:
    cfg = ClientConfig(
        http=HTTPConfig(verify_tls=False),
        network=NetworkConfig(admin_approved=True, allow_insecure_tls=True),
    )
    with pytest.raises(ConfigurationError, match="cannot be combined"):
        AnarchyClient(TOKEN, config=cfg, tls_context=good_context())


def test_tls_context_cannot_be_combined_with_a_ca_bundle_path() -> None:
    cfg = ClientConfig(
        http=HTTPConfig(verify_tls=certifi.where()), network=NetworkConfig(admin_approved=True)
    )
    with pytest.raises(ConfigurationError, match="cannot be combined"):
        AnarchyClient(TOKEN, config=cfg, tls_context=good_context())


def test_an_injected_transport_ignores_the_context_but_policy_is_still_checked() -> None:
    mock = httpx.MockTransport(lambda request: httpx.Response(204))
    ok = AnarchyClient(TOKEN, httpx_transport=mock, tls_context=good_context())
    ok.close()
    with pytest.raises(ConfigurationError):
        AnarchyClient(TOKEN, httpx_transport=mock, tls_context=no_verify_context())


# --------------------------------------------------------------------------- secrecy
def test_the_context_never_shows_up_in_client_repr_or_str() -> None:
    client = AnarchyClient(TOKEN, tls_context=good_context())
    try:
        for text in (repr(client), str(client)):
            assert "SSLContext" not in text
            assert TOKEN not in text
    finally:
        client.close()


# --------------------------------------------------------------------------- build_default_tls_context
def test_default_context_verifies_certificates() -> None:
    ctx = build_default_tls_context(ClientConfig())
    assert ctx is not None
    assert ctx.verify_mode == ssl.CERT_REQUIRED
    assert ctx.check_hostname is True
    assert ctx.minimum_version >= ssl.TLSVersion.TLSv1_2
    assert check_tls_context(ctx, ClientConfig()) is ctx


def test_default_context_honours_a_ca_bundle_path() -> None:
    cfg = ClientConfig(
        http=HTTPConfig(verify_tls=certifi.where()), network=NetworkConfig(admin_approved=True)
    )
    ctx = build_default_tls_context(cfg)
    assert ctx is not None
    assert ctx.cert_store_stats()["x509_ca"] > 0


def test_no_default_context_when_verification_is_disabled() -> None:
    cfg = ClientConfig(
        http=HTTPConfig(verify_tls=False),
        network=NetworkConfig(admin_approved=True, allow_insecure_tls=True),
    )
    assert build_default_tls_context(cfg) is None


def test_an_unreadable_ca_bundle_is_a_configuration_error(tmp_path: Any) -> None:
    bad = tmp_path / "not-a-bundle.pem"
    bad.write_text("this is not a certificate", encoding="utf-8")
    cfg = ClientConfig(
        http=HTTPConfig(verify_tls=str(bad)), network=NetworkConfig(admin_approved=True)
    )
    with pytest.raises(ConfigurationError):
        build_default_tls_context(cfg)


def test_build_client_kwargs_hands_the_exact_object_to_httpx() -> None:
    ctx = good_context()
    kwargs = build_client_kwargs(ClientConfig(), injected_transport=False, tls_context=ctx)
    assert kwargs["verify"] is ctx
    assert (
        build_client_kwargs(ClientConfig(), injected_transport=True, tls_context=ctx).get("verify")
        is None
    )


def test_default_context_ignores_ssl_cert_environment_variables(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Trust comes from the bundled certifi roots, never from the process environment."""
    monkeypatch.setenv("SSL_CERT_FILE", "/nonexistent/ca-file.pem")
    monkeypatch.setenv("SSL_CERT_DIR", "/nonexistent/ca-dir")
    monkeypatch.setenv("HTTPS_PROXY", "http://127.0.0.1:9")
    ctx = build_default_tls_context(ClientConfig())
    assert ctx is not None
    assert ctx.verify_mode == ssl.CERT_REQUIRED and ctx.check_hostname is True
    assert (
        ctx.cert_store_stats()["x509_ca"] > 0
    )  # the roots are certifi's, loaded despite the bogus variables
    kwargs = build_client_kwargs(ClientConfig(), injected_transport=False)
    assert kwargs["verify"] is True  # unshared path unchanged: httpx builds it with trust_env=False
    assert "proxy" not in kwargs and kwargs["trust_env"] is False
