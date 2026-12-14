"""Classification of low-level (httpx / socket / ssl) failures into transport facts.

The classifier is pure: it inspects an exception and returns a :class:`Failure` describing *what kind* of
failure it was and, crucially, whether the request **may have reached the server** (``request_sent``). The
executor turns a :class:`Failure` into the matching SDK exception and a retry decision.
"""

from __future__ import annotations

import socket
import ssl
from dataclasses import dataclass
from typing import Final, Literal

import httpx

__all__ = ["Failure", "FailureKind", "classify_exception"]

FailureKind = Literal["network", "timeout", "protocol"]
Phase = Literal["connect", "read", "write", "pool", "total"]

_MAX_CHAIN: Final = 8


@dataclass(frozen=True, slots=True)
class Failure:
    """A classified low-level failure.

    Attributes:
        kind: ``network`` | ``timeout`` | ``protocol`` (``protocol`` = a local/configuration protocol problem,
            never retried).
        reason: Short stable machine reason (``dns``, ``tls``, ``connect``, ``connection_refused``,
            ``connection_reset``, ``read_error``, ``write_error``, ``proxy``, ``pool``, ``decode``, ...).
        summary: Human readable one-liner (no secrets; raw exception text is added by the executor after
            redaction).
        phase: For timeouts, which phase timed out.
        request_sent: ``False`` only when the request certainly never reached the server.
        tls: Deterministic TLS failure (certificate verification / handshake) - never retried.
    """

    kind: FailureKind
    reason: str
    summary: str
    phase: Phase | None = None
    request_sent: bool = True
    tls: bool = False


def _chain(exc: BaseException) -> list[BaseException]:
    seen: list[BaseException] = []
    cur: BaseException | None = exc
    while cur is not None and cur not in seen and len(seen) < _MAX_CHAIN:
        seen.append(cur)
        cur = cur.__cause__ or cur.__context__
    return seen


def _connect_reason(exc: BaseException) -> tuple[str, bool]:
    """Return ``(reason, is_tls)`` for a connect-level failure by inspecting the exception chain."""
    for item in _chain(exc):
        if isinstance(item, (ssl.SSLError, ssl.CertificateError)):
            return "tls", True
        if isinstance(item, socket.gaierror):
            return "dns", False
        if isinstance(item, ConnectionRefusedError):
            return "connection_refused", False
    return "connect", False


def classify_exception(exc: BaseException) -> Failure:  # noqa: PLR0911 - a flat classification table
    """Map an exception raised while performing an HTTP exchange to a :class:`Failure`."""
    # ---- timeouts (most specific first) ----
    if isinstance(exc, httpx.ConnectTimeout):
        return Failure(
            "timeout", "connect_timeout", "connect timed out", phase="connect", request_sent=False
        )
    if isinstance(exc, httpx.PoolTimeout):
        return Failure(
            "timeout",
            "pool",
            "timed out waiting for a free connection (connection pool exhausted)",
            phase="pool",
            request_sent=False,
        )
    if isinstance(exc, httpx.ReadTimeout):
        return Failure(
            "timeout", "read_timeout", "timed out waiting for the response", phase="read"
        )
    if isinstance(exc, httpx.WriteTimeout):
        return Failure("timeout", "write_timeout", "timed out sending the request", phase="write")
    if isinstance(exc, httpx.TimeoutException):  # unknown subclass: assume the worst
        return Failure("timeout", "timeout", "request timed out", phase="read")

    # ---- connect-level errors (request never sent) ----
    if isinstance(exc, httpx.ProxyError):
        return Failure("network", "proxy", "proxy connection failed", request_sent=False)
    if isinstance(exc, httpx.ConnectError):
        reason, is_tls = _connect_reason(exc)
        summary = {
            "tls": "TLS handshake or certificate verification failed",
            "dns": "DNS resolution failed",
            "connection_refused": "connection refused",
        }.get(reason, "could not connect")
        return Failure("network", reason, summary, request_sent=False, tls=is_tls)
    if isinstance(exc, ssl.SSLError | ssl.CertificateError):
        return Failure("network", "tls", "TLS error", request_sent=False, tls=True)

    # ---- mid-exchange failures (request may have been processed) ----
    if isinstance(exc, httpx.ReadError):
        return Failure("network", "read_error", "connection lost while reading the response")
    if isinstance(exc, httpx.WriteError):
        return Failure("network", "write_error", "connection lost while sending the request")
    if isinstance(exc, httpx.RemoteProtocolError):
        return Failure("network", "connection_reset", "server closed the connection unexpectedly")
    if isinstance(exc, httpx.CloseError):
        return Failure("network", "close_error", "error closing the connection")
    if isinstance(exc, httpx.NetworkError):
        return Failure("network", "network_error", "network error")

    # ---- local / configuration problems ----
    if isinstance(exc, (httpx.LocalProtocolError, httpx.UnsupportedProtocol, httpx.InvalidURL)):
        return Failure(
            "protocol",
            "local_protocol",
            "invalid request for the HTTP transport",
            request_sent=False,
        )
    if isinstance(exc, httpx.DecodingError):
        return Failure("protocol", "decode", "could not decode the response body")
    if isinstance(exc, httpx.TooManyRedirects):
        return Failure("protocol", "redirect", "redirects are not followed")
    if isinstance(exc, httpx.StreamError):
        return Failure("protocol", "stream", "HTTP stream error")

    # ---- raw OS errors from custom / injected transports ----
    if isinstance(exc, ConnectionRefusedError):
        return Failure("network", "connection_refused", "connection refused", request_sent=False)
    if isinstance(exc, TimeoutError):
        return Failure("timeout", "timeout", "request timed out", phase="read")
    if isinstance(exc, OSError):
        return Failure("network", "os_error", "network error")
    if isinstance(exc, httpx.HTTPError):
        return Failure("network", "http_error", "HTTP error")
    return Failure("protocol", "unexpected", "unexpected transport error")
