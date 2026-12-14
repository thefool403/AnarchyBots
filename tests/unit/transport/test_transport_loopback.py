"""Real-socket behaviour against a throw-away loopback HTTP server (127.0.0.1 only, never the internet)."""

from __future__ import annotations

import asyncio
import contextlib
import json
import socket
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import TYPE_CHECKING, Any

import pytest

from AnarchyBots.auth import StaticCredentialProvider
from AnarchyBots.config import ClientConfig
from AnarchyBots.exceptions import NetworkError, ProtocolError, RequestTimeoutError
from AnarchyBots.transport import AsyncTransport, RequestSpec, Transport

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator

TOKEN = "anb_test_0123456789abcdef0123456789abcdef"
ENVELOPE = {"anarchy:statuscode": 0, "anarchy:timestamp": "t", "anarchy:duration": "1"}


class Loopback:
    """A minimal HTTP/1.1 keep-alive server whose behaviour is chosen per path."""

    def __init__(self) -> None:
        self.routes: dict[str, Callable[[BaseHTTPRequestHandler], None]] = {}
        self.paths: list[str] = []
        self.auth_headers: list[str | None] = []
        self.client_ports: set[int] = set()
        self.lock = threading.Lock()
        self.open_connections = 0
        self.peak_connections = 0
        outer = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def setup(self) -> None:
                super().setup()
                with outer.lock:
                    outer.open_connections += 1
                    outer.peak_connections = max(outer.peak_connections, outer.open_connections)

            def finish(self) -> None:
                with outer.lock:
                    outer.open_connections -= 1
                with contextlib.suppress(OSError):
                    super().finish()

            def do_GET(self) -> None:
                with outer.lock:
                    outer.paths.append(self.path)
                    outer.auth_headers.append(self.headers.get("Authorization"))
                    outer.client_ports.add(self.client_address[1])
                route = outer.routes.get(
                    self.path.split("?")[0].removeprefix("/bot-api/v1"), outer.default
                )
                with contextlib.suppress(BrokenPipeError, ConnectionResetError):
                    route(self)

            def log_message(self, *args: Any) -> None:
                return

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.server.daemon_threads = True
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(
            target=lambda: self.server.serve_forever(poll_interval=0.02), daemon=True
        )

    @staticmethod
    def json_response(
        handler: BaseHTTPRequestHandler, payload: dict[str, Any], status: int = 200
    ) -> None:
        body = json.dumps({**ENVELOPE, **payload}).encode()
        handler.send_response(status)
        handler.send_header("Content-Type", "application/json")
        handler.send_header("Content-Length", str(len(body)))
        handler.end_headers()
        handler.wfile.write(body)

    def default(self, handler: BaseHTTPRequestHandler) -> None:
        self.json_response(handler, {"ok": True})

    def config(self, **http: Any) -> ClientConfig:
        return ClientConfig.model_validate(
            {
                "http": {"base_url": f"http://127.0.0.1:{self.port}", **http},
                "network": {
                    "admin_approved": True,
                    "allow_custom_base_url": True,
                    "allow_insecure_http": True,
                },
                "retry": {"jitter": "none", "base_delay": 0.01, "max_delay": 0.02},
            }
        )

    def start(self) -> Loopback:
        self.thread.start()
        return self

    def stop(self) -> None:
        self.server.shutdown()
        self.server.server_close()


@pytest.fixture
def loopback() -> Iterator[Loopback]:
    server = Loopback().start()
    yield server
    server.stop()


GET_ME = RequestSpec("GET", "GET /me", "/me", safety="read")


def free_closed_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


async def call(flavor: str, config: ClientConfig, spec: RequestSpec, *, repeat: int = 1) -> Any:
    creds = StaticCredentialProvider(TOKEN)
    if flavor == "async":
        t = AsyncTransport(config, creds)
        try:
            result = None
            for _ in range(repeat):
                result = await t.request(spec)
            return result
        finally:
            await t.aclose()
    s = Transport(config, creds)
    try:
        result = None
        for _ in range(repeat):
            result = s.request(spec)
        return result
    finally:
        s.close()


@pytest.mark.parametrize("flavor", ["async", "sync"])
async def test_one_persistent_connection_serves_many_requests(flavor, loopback):
    response = await call(flavor, loopback.config(), GET_ME, repeat=25)
    assert response.data == {"ok": True}
    assert len(loopback.paths) == 25
    assert len(loopback.client_ports) == 1  # keep-alive: a client is NOT created per call
    assert set(loopback.auth_headers) == {f"Bot {TOKEN}"}


@pytest.mark.parametrize("flavor", ["async", "sync"])
async def test_redirects_are_not_followed_over_a_real_socket(flavor, loopback):
    def redirect(h: BaseHTTPRequestHandler) -> None:
        h.send_response(302)
        h.send_header("Location", f"http://127.0.0.1:{loopback.port}/stolen")
        h.send_header("Content-Length", "0")
        h.end_headers()

    loopback.routes["/me"] = redirect
    with pytest.raises(ProtocolError, match="redirect"):
        await call(flavor, loopback.config(), GET_ME)
    assert loopback.paths == ["/bot-api/v1/me"]  # /stolen never requested, token never forwarded


@pytest.mark.parametrize("flavor", ["async", "sync"])
async def test_real_read_timeout(flavor, loopback):
    def slow(h: BaseHTTPRequestHandler) -> None:
        time.sleep(0.4)
        loopback.json_response(h, {})

    loopback.routes["/me"] = slow
    config = loopback.config(read_timeout=0.1)
    config = config.model_copy(
        update={"retry": config.retry.model_copy(update={"max_attempts": 1})}
    )
    with pytest.raises(RequestTimeoutError) as info:
        await call(flavor, config, GET_ME)
    assert info.value.phase == "read"


@pytest.mark.parametrize("flavor", ["async", "sync"])
async def test_connection_refused_is_reported_as_a_network_error(flavor):
    port = free_closed_port()
    config = ClientConfig.model_validate(
        {
            "http": {"base_url": f"http://127.0.0.1:{port}"},
            "network": {
                "admin_approved": True,
                "allow_custom_base_url": True,
                "allow_insecure_http": True,
            },
            "retry": {"jitter": "none", "base_delay": 0.01, "max_delay": 0.02, "max_attempts": 1},
        }
    )
    t0 = time.monotonic()
    with pytest.raises(NetworkError) as info:
        await call(flavor, config, GET_ME)
    assert info.value.reason in {"connection_refused", "connect"}
    assert time.monotonic() - t0 < 15  # Windows takes ~2 s to report a refused loopback connect


@pytest.mark.parametrize("flavor", ["async", "sync"])
async def test_server_dropping_the_connection_mid_body(flavor, loopback):
    def truncated(h: BaseHTTPRequestHandler) -> None:
        h.send_response(200)
        h.send_header("Content-Type", "application/json")
        h.send_header("Content-Length", "1000")
        h.end_headers()
        h.wfile.write(b'{"anarchy:statuscode":0')
        h.wfile.flush()
        h.close_connection = True

    loopback.routes["/me"] = truncated
    with pytest.raises(NetworkError) as info:
        await call(flavor, loopback.config(), GET_ME)
    assert info.value.reason in {"connection_reset", "read_error"}
    assert len(loopback.paths) == 3  # a read is retried after a mid-body disconnect


@pytest.mark.parametrize("flavor", ["async", "sync"])
async def test_streamed_oversize_body_is_cut_off_over_a_real_socket(flavor, loopback):
    sent = {"chunks": 0}

    def firehose(h: BaseHTTPRequestHandler) -> None:
        h.send_response(200)
        h.send_header("Content-Type", "application/json")
        h.send_header("Transfer-Encoding", "chunked")
        h.end_headers()
        chunk = b" " * 65536
        for _ in range(400):  # ~25 MB if the client kept reading
            h.wfile.write(f"{len(chunk):x}\r\n".encode() + chunk + b"\r\n")
            sent["chunks"] += 1
        h.wfile.write(b"0\r\n\r\n")

    loopback.routes["/me"] = firehose
    config = loopback.config(max_response_bytes=1_000_000)
    with pytest.raises(ProtocolError, match="exceeds"):
        await call(flavor, config, GET_ME)
    await asyncio.sleep(0.2)
    assert sent["chunks"] < 400  # the client stopped reading, the server hit a closed socket


async def test_async_pool_is_bounded_and_never_exceeds_max_connections(loopback):
    def slowish(h: BaseHTTPRequestHandler) -> None:
        time.sleep(0.05)
        loopback.json_response(h, {"ok": True})

    loopback.routes["/me"] = slowish
    config = loopback.config(max_connections=4, max_keepalive_connections=4, max_concurrency=4)
    transport = AsyncTransport(config, StaticCredentialProvider(TOKEN))
    results = await asyncio.gather(*(transport.request(GET_ME) for _ in range(24)))
    stats = transport.pool_stats()
    await transport.aclose()
    assert len(results) == 24
    assert loopback.peak_connections <= 4
    assert stats.connections_open is not None
    assert stats.max_connections == 4


async def test_long_poll_waits_longer_than_the_normal_read_timeout(loopback):
    def long_poll(h: BaseHTTPRequestHandler) -> None:
        time.sleep(0.3)  # longer than read_timeout below, shorter than wait + margin
        loopback.json_response(h, {"eventList": [], "cursor": "0", "missed": False})

    loopback.routes["/events"] = long_poll
    config = loopback.config(read_timeout=0.1, long_poll_margin=1.0)
    spec = RequestSpec(
        "GET", "GET /events", "/events", query={"wait": "1"}, safety="read", long_poll_wait=1
    )
    response = await call("async", config, spec)
    assert response.data["cursor"] == "0"
