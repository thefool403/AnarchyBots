"""Construction of the (single, persistent) httpx client from validated configuration."""

from __future__ import annotations

import logging
import re
import ssl
from http.cookiejar import DefaultCookiePolicy
from typing import TYPE_CHECKING, Any, Final

import httpx

from AnarchyBots.exceptions import ConfigurationError
from AnarchyBots.utils.optional import require

if TYPE_CHECKING:
    from AnarchyBots.config import ClientConfig

__all__ = [
    "SocksAuthLogFilter",
    "build_client_kwargs",
    "build_default_tls_context",
    "check_tls_context",
    "disable_cookies",
    "protect_socks_logging",
    "proxy_secret_text",
]


_SOCKS_AUTH: Final = re.compile(
    r"""auth=\((?:[^()'"]|b?'(?:[^'\\]|\\.)*'|b?"(?:[^"\\]|\\.)*")*\)"""
)
_SOCKS_LOGGER: Final = "httpcore.socks"


class SocksAuthLogFilter(logging.Filter):
    """Hide the proxy credentials that ``httpcore`` prints in its DEBUG trace of a SOCKS5 handshake.

    ``httpcore`` logs ``setup_socks5_connection.started ... auth=(b'user', b'password')`` on the
    ``httpcore.socks`` logger whenever DEBUG is enabled for it (for instance by a root logger set to DEBUG).
    The filter replaces the ``auth=(...)`` part with ``auth=(***)``; it is attached once, when a client that
    uses a SOCKS5 proxy is built (see :func:`protect_socks_logging`).
    """

    def filter(self, record: logging.LogRecord) -> bool:
        message = record.getMessage()
        if "auth=(" in message:
            record.msg = _SOCKS_AUTH.sub("auth=(***)", message)
            record.args = None
        return True


def protect_socks_logging() -> None:
    """Attach :class:`SocksAuthLogFilter` to ``httpcore.socks`` (idempotent)."""
    logger = logging.getLogger(_SOCKS_LOGGER)
    if not any(isinstance(f, SocksAuthLogFilter) for f in logger.filters):
        logger.addFilter(SocksAuthLogFilter())


def proxy_secret_text(config: ClientConfig) -> str | None:
    """The configured proxy URL as text (only for redaction; never logged)."""
    proxy = config.network.proxy_url
    return proxy.get_secret_value() if proxy is not None else None


def build_default_tls_context(config: ClientConfig) -> ssl.SSLContext | None:
    """A verifying TLS context for ``config`` that several clients may *share*, or ``None``.

    Each ``httpx`` client otherwise builds (and keeps) its own context, which costs roughly 0.2 s of CPU and
    650 KB per client; a fleet of bots can pass one instance as ``tls_context=`` instead. The context honours
    ``http.verify_tls`` (``True``: system trust store; a path: that CA bundle). It returns ``None`` when
    certificate verification is disabled, because nothing should be shared then.
    """
    verify = config.http.verify_tls
    if verify is False:
        return None
    if isinstance(verify, str):
        return _verify(config)  # type: ignore[return-value]  # a path always yields an SSLContext
    # Same trust source as ``httpx``' own ``verify=True`` with ``trust_env=False``: the bundled ``certifi``
    # roots. ``SSL_CERT_FILE`` / ``SSL_CERT_DIR`` in the environment never influence it.
    return httpx.create_ssl_context(verify=True, trust_env=False)


def check_tls_context(context: object, config: ClientConfig) -> ssl.SSLContext:
    """Validate a caller-supplied ``tls_context`` against the transport security policy.

    A context must verify certificates *and* host names and refuse protocols older than TLS 1.2. Anything
    weaker needs ``NetworkConfig(admin_approved=True, allow_insecure_tls=True)`` (set by trusted code, never
    by end users). ``tls_context`` cannot be combined with ``http.verify_tls=False`` or a CA-bundle path (use
    one mechanism). The context itself is never logged, repr'd or mutated by the SDK.
    """
    if not isinstance(context, ssl.SSLContext):
        raise ConfigurationError("tls_context must be an ssl.SSLContext")
    if config.http.verify_tls is not True:
        raise ConfigurationError(
            "tls_context cannot be combined with http.verify_tls=False or a CA bundle path; "
            "configure trust on the SSLContext instead"
        )
    problems: list[str] = []
    if context.verify_mode != ssl.CERT_REQUIRED:
        problems.append("verify_mode is not CERT_REQUIRED")
    if not context.check_hostname:
        problems.append("check_hostname is disabled")
    if context.minimum_version < ssl.TLSVersion.TLSv1_2:
        problems.append("minimum_version is below TLS 1.2")
    if problems and not (config.network.admin_approved and config.network.allow_insecure_tls):
        raise ConfigurationError(
            "tls_context is not acceptable ("
            + "; ".join(problems)
            + "); build it with ssl.create_default_context() or approve it with "
            "NetworkConfig(admin_approved=True, allow_insecure_tls=True)"
        )
    return context


def _verify(config: ClientConfig) -> bool | ssl.SSLContext:
    verify = config.http.verify_tls
    if isinstance(verify, str):
        try:
            return ssl.create_default_context(cafile=verify)
        except (OSError, ssl.SSLError) as exc:
            raise ConfigurationError(
                f"cannot load the CA bundle at http.verify_tls: {type(exc).__name__}"
            ) from exc
    return verify


def build_client_kwargs(
    config: ClientConfig,
    *,
    injected_transport: bool,
    tls_context: ssl.SSLContext | None = None,
) -> dict[str, Any]:
    """Keyword arguments shared by ``httpx.Client`` and ``httpx.AsyncClient``.

    Security posture (not configurable): redirects are never followed (the ``Authorization`` header must never
    leave the configured origin) and environment proxies / CA variables / ``.netrc`` are ignored
    (``trust_env=False``). Proxy and CA bundle come only from the validated :class:`NetworkConfig` /
    :class:`HTTPConfig`; they are ignored when a transport is injected (tests). ``tls_context`` (validated by
    :func:`check_tls_context`) lets many clients share one TLS context instead of each building its own.
    """
    http = config.http
    shared = check_tls_context(tls_context, config) if tls_context is not None else None
    kwargs: dict[str, Any] = {
        "timeout": httpx.Timeout(
            connect=http.connect_timeout,
            read=http.read_timeout,
            write=http.write_timeout,
            pool=http.pool_timeout,
        ),
        "limits": httpx.Limits(
            max_connections=http.max_connections,
            max_keepalive_connections=http.max_keepalive_connections,
            keepalive_expiry=http.keepalive_expiry,
        ),
        "follow_redirects": False,
        "trust_env": False,
        "max_redirects": 0,
    }
    if injected_transport:
        return kwargs
    # Real sockets are about to be opened: re-check the administrator policy even for configs that
    # skipped validation (pydantic ``model_construct``), so the token cannot go to an unapproved place.
    config.check_network_policy()
    if http.http2:
        require("h2", extra="http2", package="h2")
    kwargs["http2"] = http.http2
    kwargs["verify"] = shared if shared is not None else _verify(config)
    proxy = proxy_secret_text(config)
    if proxy is not None:
        if proxy.lower().startswith("socks"):
            # ``httpx`` only fails (with a bare ImportError) when the client is built; name the extra instead.
            require("socksio", extra="socks", package="socksio")
            protect_socks_logging()
        kwargs["proxy"] = proxy
    return kwargs


def disable_cookies(client: httpx.Client | httpx.AsyncClient) -> None:
    """Make the client's cookie jar reject every cookie.

    ``httpx`` keeps cookies between requests by default. A bot client talks to one JSON API with a bearer-style
    token and must carry no hidden cross-request state, so ``Set-Cookie`` is ignored entirely.
    """
    client.cookies.jar.set_policy(DefaultCookiePolicy(allowed_domains=[]))
