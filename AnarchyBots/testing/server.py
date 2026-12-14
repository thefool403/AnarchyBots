"""``FakeAnarchyServer``: the batteries-included fake Anarchy Bot API.

It is a :class:`~AnarchyBots.testing.world.World` (create bots and chats, make people talk, kick
bots from rooms ...) that also *serves* the API through adapters sharing one state:

* :meth:`~FakeAnarchyServer.async_transport` / :meth:`~FakeAnarchyServer.sync_transport` -
  ``httpx.MockTransport`` instances to inject into an HTTPX client (no sockets, deterministic);
* :meth:`~FakeAnarchyServer.asgi_app` / :meth:`~FakeAnarchyServer.serve` - a real HTTP server on a
  local port (needs ``uvicorn``) for benchmarks, Docker demos and end-to-end runs.

Example::

    server = FakeAnarchyServer(seed=1)
    bot = server.create_bot(name="DJ")
    chat = server.add_thread(title="General")
    server.add_bot_to_thread(bot, chat)

    transport = server.async_transport()
    async with httpx.AsyncClient(transport=transport, base_url=server.base_url) as http:
        auth = {"Authorization": f"Bot {bot.token}"}
        reply = await http.get("/bot-api/v1/me", headers=auth)

Failure injection, request recording and rate-limit emulation are documented on
:class:`~AnarchyBots.testing.core.FakeAnarchyCore` (``server.fail_next(...)``,
``server.requests``, ``server.enable_rate_limits()``).

The fake is **not** a copy of Anarchy's implementation: it follows the published reference
(retrieved 2026-12-01).  Where the reference is silent it is strict (see
:mod:`AnarchyBots.testing._validate`).  A green run against it is not proof that production
accepts the same input.
"""

from __future__ import annotations

import socket
import ssl
from typing import TYPE_CHECKING, Any

import httpx

from AnarchyBots.testing import _spec as spec
from AnarchyBots.testing.core import (
    FakeAnarchyCore,
    FakeHttpResponse,
    Injection,
    RecordedRequest,
)
from AnarchyBots.testing.world import World

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping
    from contextlib import AbstractContextManager

    from AnarchyBots.testing._ratelimit import RateEmulator
    from AnarchyBots.testing._spec import RuleSpec
    from AnarchyBots.testing._util import ServerClock

__all__ = ["FakeAnarchyServer"]


def _chained(err: httpx.TransportError, cause: BaseException) -> httpx.TransportError:
    err.__cause__ = cause
    return err


def _drop_error(kind: str, request: httpx.Request) -> httpx.TransportError:
    """The HTTPX transport error that models a connection failure of ``kind``."""
    builders: dict[str, Callable[[], httpx.TransportError]] = {
        "reset": lambda: httpx.ReadError("[Errno 104] Connection reset by peer", request=request),
        "timeout": lambda: httpx.ReadTimeout("The read operation timed out", request=request),
        "connect": lambda: httpx.ConnectError("All connection attempts failed", request=request),
        "connect_timeout": lambda: httpx.ConnectTimeout("timed out", request=request),
        "pool": lambda: httpx.PoolTimeout(
            "Timed out waiting for a connection from the pool", request=request
        ),
        "tls": lambda: _chained(
            httpx.ConnectError(
                "[SSL: CERTIFICATE_VERIFY_FAILED] certificate verify failed", request=request
            ),
            ssl.SSLCertVerificationError("certificate verify failed"),
        ),
        "dns": lambda: _chained(
            httpx.ConnectError("[Errno -2] Name or service not known", request=request),
            socket.gaierror(-2, "Name or service not known"),
        ),
    }
    builder = builders.get(kind)
    if builder is not None:
        return builder()
    return httpx.RemoteProtocolError(
        "Server disconnected without sending a response.", request=request
    )


def _to_httpx(request: httpx.Request, response: FakeHttpResponse) -> httpx.Response:
    if response.drop is not None:
        raise _drop_error(response.drop, request)
    return httpx.Response(
        response.status, headers=response.headers, content=response.body, request=request
    )


def _request_parts(request: httpx.Request) -> tuple[str, str, dict[str, str], dict[str, str]]:
    path = request.url.raw_path.decode("ascii").partition("?")[0]
    query = dict(request.url.params.multi_items())
    return request.method, path, dict(request.headers.items()), query


class FakeAnarchyServer(World):
    """A :class:`World` plus the HTTP API over it.  See the module docstring.

    Args (in addition to :class:`World`'s):
        long_poll_scale: Multiplier for ``wait`` (seconds): ``0.01`` makes a ``wait=25`` poll last
        250 ms.
        poll_interval: Seconds between queue checks while long polling.
        max_recorded: Requests kept in :attr:`requests` (``0`` disables recording, e.g. for
        benchmarks).
    """

    def __init__(
        self,
        *,
        clock: ServerClock | None = None,
        seed: int | None = None,
        origin: str = spec.DEFAULT_ORIGIN,
        queue_starts_active: bool = False,
        room_ready_delay: float = 0.0,
        allow_insecure_webhooks: bool = False,
        live_available: bool = True,
        long_poll_scale: float = 1.0,
        poll_interval: float = 0.01,
        max_recorded: int = 10_000,
    ) -> None:
        super().__init__(
            clock=clock,
            seed=seed,
            origin=origin,
            queue_starts_active=queue_starts_active,
            room_ready_delay=room_ready_delay,
            allow_insecure_webhooks=allow_insecure_webhooks,
            live_available=live_available,
        )
        self.core = FakeAnarchyCore(
            self,
            long_poll_scale=long_poll_scale,
            poll_interval=poll_interval,
            max_recorded=max_recorded,
        )

    # ------------------------------------------------------------------ properties
    @property
    def base_url(self) -> str:
        """Origin of the API (``https://api.anarchyapps.org`` unless configured otherwise)."""
        return self.origin

    @property
    def requests(self) -> list[RecordedRequest]:
        """Snapshot of the recorded requests, oldest first."""
        return list(self.core.requests)

    @property
    def last_request(self) -> RecordedRequest | None:
        return self.core.requests[-1] if self.core.requests else None

    @property
    def waiters_full(self) -> bool:
        """When ``True``, long-poll calls come back empty immediately ("the server is full of
        waiters")."""
        return self.core.waiters_full

    @waiters_full.setter
    def waiters_full(self, value: bool) -> None:
        self.core.waiters_full = value

    # ------------------------------------------------------------------ delegation to the core
    def handle(
        self,
        method: str,
        path: str,
        headers: Mapping[str, str] | None = None,
        query: Mapping[str, str] | None = None,
        body: bytes = b"",
        *,
        client_address: str = "127.0.0.1",
    ) -> FakeHttpResponse:
        """Serve one request (see :meth:`FakeAnarchyCore.handle`)."""
        return self.core.handle(method, path, headers, query, body, client_address=client_address)

    async def handle_async(
        self,
        method: str,
        path: str,
        headers: Mapping[str, str] | None = None,
        query: Mapping[str, str] | None = None,
        body: bytes = b"",
        *,
        client_address: str = "127.0.0.1",
    ) -> FakeHttpResponse:
        return await self.core.handle_async(
            method, path, headers, query, body, client_address=client_address
        )

    def fail_next(self, method: str = "*", path: str = "*", **kwargs: Any) -> Injection:
        """Queue a failure; see :meth:`FakeAnarchyCore.fail_next` for every option."""
        return self.core.fail_next(method, path, **kwargs)

    def clear_failures(self) -> None:
        self.core.clear_failures()

    def enable_rate_limits(self, overrides: Mapping[str, RuleSpec] | None = None) -> RateEmulator:
        """Enforce the upstream rate rules (429 + ``Retry-After`` + ``X-RateLimit-Rule``)."""
        return self.core.enable_rate_limits(overrides)

    def disable_rate_limits(self) -> None:
        self.core.disable_rate_limits()

    def requests_to(self, endpoint: str) -> list[RecordedRequest]:
        return self.core.requests_to(endpoint)

    def clear_requests(self) -> None:
        self.core.clear_requests()

    # ------------------------------------------------------------------ adapters
    def sync_transport(self, *, client_address: str = "127.0.0.1") -> httpx.MockTransport:
        """A transport for ``httpx.Client`` (pass as ``AnarchyClient(..., httpx_transport=…)``).

        ``client_address`` is the "IP" the ``bot-api-ip`` rate rule sees for this transport.
        """

        def handler(request: httpx.Request) -> httpx.Response:
            method, path, headers, query = _request_parts(request)
            response = self.core.handle(
                method, path, headers, query, request.read(), client_address=client_address
            )
            return _to_httpx(request, response)

        return httpx.MockTransport(handler)

    def async_transport(self, *, client_address: str = "127.0.0.1") -> httpx.MockTransport:
        """A transport for ``httpx.AsyncClient`` (``AsyncAnarchyClient(...,
        httpx_transport=…)``)."""

        async def handler(request: httpx.Request) -> httpx.Response:
            method, path, headers, query = _request_parts(request)
            response = await self.core.handle_async(
                method, path, headers, query, await request.aread(), client_address=client_address
            )
            return _to_httpx(request, response)

        return httpx.MockTransport(handler)

    def asgi_app(self) -> Any:
        """A plain ASGI 3 application serving the API (no framework needed)."""
        from AnarchyBots.testing.asgi import make_asgi_app

        return make_asgi_app(self.core)

    def serve(self, host: str = "127.0.0.1", port: int = 0) -> AbstractContextManager[Any]:
        """Run the API on a real local port in a background thread (requires ``uvicorn``).

        ``with server.serve() as running: running.base_url`` — ``http://127.0.0.1:<port>``.  Point
        the SDK at
        it with an administrator-approved insecure/custom base URL (see the configuration docs).
        """
        from AnarchyBots.testing.asgi import serve

        return serve(self.asgi_app(), host=host, port=port)
