"""End-to-end through a real SOCKS5 proxy: a tiny stdlib implementation of the CONNECT handshake (RFC 1928, with
optional RFC 1929 username/password) runs on 127.0.0.1 and relays to the in-process fake API served on a local port.

The API host name in the base URL (``api-fake.test``) cannot be resolved by anybody: a request only succeeds when
the SDK really sent it through the proxy *and* let the proxy resolve the name (so the SDK never leaks a DNS lookup).
Nothing here touches the internet or the real Anarchy API; every credential is synthetic.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import struct
import sys
import threading
import traceback
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

import pytest
from pydantic import SecretStr

from AnarchyBots import AnarchyClient, AsyncAnarchyClient
from AnarchyBots.config import (
    ClientConfig,
    HTTPConfig,
    LoggingConfig,
    NetworkConfig,
    RateLimitConfig,
    RetryConfig,
)
from AnarchyBots.exceptions import ConfigurationError, MissingDependencyError, NetworkError
from AnarchyBots.testing import FakeAnarchyServer, FakeClock

if TYPE_CHECKING:
    from collections.abc import Iterator

pytest.importorskip("socksio")
pytest.importorskip("uvicorn")

API_HOST = "api-fake.test"  # never resolvable: only the proxy can map it
API_PORT = 8080
PROXY_USER = "proxyuser_7f3a"
PROXY_PASS = "p4ss-secret-9c1d"
SECRETS = (PROXY_USER, PROXY_PASS)


@dataclass
class Connect:
    """One CONNECT request as the proxy saw it."""

    atyp: int
    host: str
    port: int
    username: str | None


@dataclass
class Socks5Proxy:
    """A minimal SOCKS5 server (CONNECT only) on its own event loop thread."""

    routes: dict[tuple[str, int], tuple[str, int]]
    username: str | None = None
    password: str | None = None
    reply_code: int = 0  # non-zero: refuse every CONNECT with this REP value
    connects: list[Connect] = field(default_factory=list)
    greetings: list[tuple[int, ...]] = field(default_factory=list)
    port: int = 0
    _loop: asyncio.AbstractEventLoop | None = None
    _thread: threading.Thread | None = None
    _ready: threading.Event = field(default_factory=threading.Event)

    # ------------------------------------------------------------------ lifecycle
    def start(self) -> None:
        self._thread = threading.Thread(target=self._run, name="fake-socks5", daemon=True)
        self._thread.start()
        assert self._ready.wait(10), "the SOCKS5 test server did not start"

    def stop(self) -> None:
        loop, thread = self._loop, self._thread
        if loop is not None and thread is not None:
            loop.call_soon_threadsafe(loop.stop)
            thread.join(timeout=10)

    def _run(self) -> None:
        loop = asyncio.new_event_loop()
        self._loop = loop
        asyncio.set_event_loop(loop)
        server = loop.run_until_complete(asyncio.start_server(self._handle, "127.0.0.1", 0))
        self.port = int(server.sockets[0].getsockname()[1])
        self._ready.set()
        try:
            loop.run_forever()
        finally:
            server.close()
            loop.run_until_complete(server.wait_closed())
            pending = asyncio.all_tasks(loop)
            for task in pending:
                task.cancel()
            loop.run_until_complete(asyncio.gather(*pending, return_exceptions=True))
            loop.close()

    # ------------------------------------------------------------------ protocol
    async def _handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            await self._serve(reader, writer)
        except (asyncio.IncompleteReadError, ConnectionError, OSError):
            pass
        finally:
            with contextlib.suppress(Exception):
                writer.close()

    async def _serve(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        version, count = await reader.readexactly(2)
        methods = tuple(await reader.readexactly(count))
        self.greetings.append(methods)
        if version != 5:
            return
        username: str | None = None
        if self.username is not None:
            if 2 not in methods:
                writer.write(b"\x05\xff")
                await writer.drain()
                return
            writer.write(b"\x05\x02")
            username = await self._authenticate(reader, writer)
            if username is None:
                return
        else:
            if 0 not in methods:
                writer.write(b"\x05\xff")
                await writer.drain()
                return
            writer.write(b"\x05\x00")
        await writer.drain()

        _version, command, _rsv, atyp = await reader.readexactly(4)
        host = await self._read_address(reader, atyp)
        (port,) = struct.unpack("!H", await reader.readexactly(2))
        self.connects.append(Connect(atyp, host, port, username))
        if command != 1:
            await self._reply(writer, 7)
            return
        if self.reply_code:
            await self._reply(writer, self.reply_code)
            return
        target = self.routes.get((host, port))
        if target is None:
            await self._reply(writer, 4)  # host unreachable
            return
        try:
            up_reader, up_writer = await asyncio.open_connection(*target)
        except OSError:
            await self._reply(writer, 5)
            return
        await self._reply(writer, 0)
        await asyncio.gather(
            self._pipe(reader, up_writer), self._pipe(up_reader, writer), return_exceptions=True
        )

    async def _authenticate(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> str | None:
        version, ulen = await reader.readexactly(2)
        user = (await reader.readexactly(ulen)).decode()
        plen = (await reader.readexactly(1))[0]
        password = (await reader.readexactly(plen)).decode()
        ok = version == 1 and user == self.username and password == self.password
        writer.write(b"\x01\x00" if ok else b"\x01\x01")
        await writer.drain()
        return user if ok else None

    @staticmethod
    async def _read_address(reader: asyncio.StreamReader, atyp: int) -> str:
        if atyp == 1:
            return ".".join(str(b) for b in await reader.readexactly(4))
        if atyp == 3:
            length = (await reader.readexactly(1))[0]
            return (await reader.readexactly(length)).decode()
        if atyp == 4:
            return (await reader.readexactly(16)).hex()
        raise ConnectionError("unknown address type")

    @staticmethod
    async def _reply(writer: asyncio.StreamWriter, code: int) -> None:
        writer.write(bytes([5, code, 0, 1]) + b"\x00\x00\x00\x00" + b"\x00\x00")
        await writer.drain()

    @staticmethod
    async def _pipe(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            while data := await reader.read(65536):
                writer.write(data)
                await writer.drain()
        finally:
            with contextlib.suppress(Exception):
                writer.close()


@dataclass
class Rig:
    server: FakeAnarchyServer
    token: str
    api_port: int
    thread_id: str

    def proxy(self, **kwargs: Any) -> Socks5Proxy:
        proxy = Socks5Proxy(routes={(API_HOST, API_PORT): ("127.0.0.1", self.api_port)}, **kwargs)
        proxy.start()
        return proxy

    @staticmethod
    def config(proxy_url: str, *, approved: bool = True, debug: bool = False) -> ClientConfig:
        return ClientConfig(
            http=HTTPConfig(base_url=f"http://{API_HOST}:{API_PORT}", connect_timeout=3),
            network=NetworkConfig(
                admin_approved=approved,
                allow_custom_base_url=approved,
                allow_insecure_http=approved,
                proxy_url=SecretStr(proxy_url),
            ),
            retry=RetryConfig(max_attempts=1),
            rate_limit=RateLimitConfig(enabled=False),
            logging=LoggingConfig(level="DEBUG" if debug else "WARNING"),
        )


@pytest.fixture
def rig() -> Iterator[Rig]:
    server = FakeAnarchyServer(seed=11, clock=FakeClock(), long_poll_scale=0.01)
    bot = server.create_bot(name="Proxied")
    thread = server.add_thread(title="General")
    server.add_bot_to_thread(bot, thread)
    with server.serve() as running:
        yield Rig(server, bot.token, running.port, thread.thread_id)


@pytest.fixture
def proxies() -> Iterator[list[Socks5Proxy]]:
    started: list[Socks5Proxy] = []
    yield started
    for proxy in started:
        proxy.stop()


def _leaks(text: str) -> list[str]:
    return [secret for secret in SECRETS if secret in text]


def _error_text(exc: BaseException) -> str:
    chain: list[str] = []
    cur: BaseException | None = exc
    while cur is not None:
        chain.append(f"{type(cur).__name__}: {cur} | {cur!r}")
        cur = cur.__cause__ or cur.__context__
    return "\n".join(chain) + "\n" + "".join(traceback.format_exception(exc))


# --------------------------------------------------------------------------- the request really goes through
@pytest.mark.parametrize("scheme", ["socks5", "socks5h"])
async def test_async_request_goes_through_the_proxy_with_remote_dns(
    rig: Rig, proxies: list[Socks5Proxy], scheme: str
) -> None:
    proxy = rig.proxy()
    proxies.append(proxy)
    config = rig.config(f"{scheme}://127.0.0.1:{proxy.port}")
    async with AsyncAnarchyClient(token=rig.token, config=config) as bot:
        identity = await bot.me()
    assert identity.bot.name == "Proxied"
    assert [(c.atyp, c.host, c.port) for c in proxy.connects] == [(3, API_HOST, API_PORT)]
    assert [r.endpoint for r in rig.server.requests] == ["GET /me"]
    assert proxy.greetings == [(0,)]  # no credentials configured: only "no authentication" offered


@pytest.mark.parametrize("scheme", ["socks5", "socks5h"])
def test_sync_request_goes_through_the_proxy_with_remote_dns(
    rig: Rig, proxies: list[Socks5Proxy], scheme: str
) -> None:
    proxy = rig.proxy()
    proxies.append(proxy)
    config = rig.config(f"{scheme}://127.0.0.1:{proxy.port}")
    with AnarchyClient(token=rig.token, config=config) as bot:
        assert bot.me().bot.name == "Proxied"
    assert [(c.atyp, c.host) for c in proxy.connects] == [(3, API_HOST)]
    assert len(rig.server.requests) == 1


async def test_authenticated_proxy_accepts_the_configured_credentials(
    rig: Rig, proxies: list[Socks5Proxy]
) -> None:
    proxy = rig.proxy(username=PROXY_USER, password=PROXY_PASS)
    proxies.append(proxy)
    url = f"socks5h://{PROXY_USER}:{PROXY_PASS}@127.0.0.1:{proxy.port}"
    async with AsyncAnarchyClient(token=rig.token, config=rig.config(url)) as bot:
        assert (await bot.me()).bot.name == "Proxied"
        sent = await bot.send_message(rig.thread_id, "through the proxy")
    assert sent.content == "through the proxy"
    assert {c.username for c in proxy.connects} == {PROXY_USER}
    assert proxy.greetings[0] == (2,)  # credentials configured: username/password offered
    assert [r.endpoint for r in rig.server.requests] == [
        "GET /me",
        "POST /threads/:threadId/messages",
    ]


# --------------------------------------------------------------------------- failures never reach the API or leak
async def test_wrong_proxy_password_fails_closed_and_leaks_nothing(
    rig: Rig, proxies: list[Socks5Proxy], caplog: pytest.LogCaptureFixture
) -> None:
    proxy = rig.proxy(username=PROXY_USER, password=PROXY_PASS)
    proxies.append(proxy)
    url = f"socks5h://{PROXY_USER}:wrong-{PROXY_PASS}@127.0.0.1:{proxy.port}"
    config = rig.config(url, debug=True)
    caplog.set_level(logging.DEBUG)
    async with AsyncAnarchyClient(token=rig.token, config=config) as bot:
        with pytest.raises(NetworkError) as info:
            await bot.me()
        shown = _error_text(info.value) + repr(bot) + repr(config) + repr(config.safe_dump())
    assert rig.server.requests == []  # never fell back to a direct connection
    assert _leaks(shown) == []
    assert "wrong-" + PROXY_PASS not in shown
    assert _leaks(caplog.text) == []
    assert rig.token not in caplog.text


async def test_proxy_refusing_the_connection_fails_closed(
    rig: Rig, proxies: list[Socks5Proxy]
) -> None:
    proxy = rig.proxy(reply_code=2)  # "connection not allowed by ruleset"
    proxies.append(proxy)
    config = rig.config(f"socks5h://{PROXY_USER}:{PROXY_PASS}@127.0.0.1:{proxy.port}")
    async with AsyncAnarchyClient(token=rig.token, config=config) as bot:
        with pytest.raises(NetworkError) as info:
            await bot.me()
    assert rig.server.requests == []
    assert _leaks(_error_text(info.value)) == []


def test_unreachable_proxy_fails_closed_and_leaks_nothing(rig: Rig) -> None:
    dead = Socks5Proxy(routes={})
    dead.start()
    port = dead.port
    dead.stop()  # nothing listens on this port any more
    config = rig.config(f"socks5h://{PROXY_USER}:{PROXY_PASS}@127.0.0.1:{port}")
    with AnarchyClient(token=rig.token, config=config) as bot, pytest.raises(NetworkError) as info:
        bot.me()
    assert rig.server.requests == []
    assert _leaks(_error_text(info.value)) == []


async def test_unmapped_destination_is_not_reachable_without_the_proxy(
    rig: Rig, proxies: list[Socks5Proxy]
) -> None:
    proxy = Socks5Proxy(routes={})  # the proxy does not know the API host
    proxy.start()
    proxies.append(proxy)
    config = rig.config(f"socks5h://127.0.0.1:{proxy.port}")
    async with AsyncAnarchyClient(token=rig.token, config=config) as bot:
        with pytest.raises(NetworkError):
            await bot.me()
    assert [c.host for c in proxy.connects] == [API_HOST]  # it asked the proxy, by name
    assert rig.server.requests == []


# --------------------------------------------------------------------------- credentials in every rendering
async def test_proxy_credentials_never_appear_in_logs_reprs_or_dumps(
    rig: Rig, proxies: list[Socks5Proxy], caplog: pytest.LogCaptureFixture
) -> None:
    proxy = rig.proxy(username=PROXY_USER, password=PROXY_PASS)
    proxies.append(proxy)
    config = rig.config(f"socks5h://{PROXY_USER}:{PROXY_PASS}@127.0.0.1:{proxy.port}", debug=True)
    caplog.set_level(logging.DEBUG)
    async with AsyncAnarchyClient(token=rig.token, config=config) as bot:
        await bot.me()
        everything = "\n".join(
            [
                repr(bot),
                str(bot),
                repr(config),
                str(config.network),
                repr(config.network),
                repr(config.safe_dump()),
                config.model_dump_json(),
                str(config.model_dump()),
                repr(bot.pool_stats()),
                repr(bot.runtime_stats()),
            ]
        )
    assert _leaks(everything) == []
    assert _leaks(caplog.text) == []
    assert config.network.proxy_url is not None
    assert config.network.proxy_url.get_secret_value().startswith("socks5h://")  # still usable


# --------------------------------------------------------------------------- the administrator policy still gates it
def test_proxy_needs_admin_approval(rig: Rig) -> None:
    with pytest.raises(ConfigurationError, match="admin_approved") as info:
        ClientConfig(
            network=NetworkConfig(
                proxy_url=SecretStr(f"socks5h://{PROXY_USER}:{PROXY_PASS}@127.0.0.1:1")
            )
        )
    assert _leaks(_error_text(info.value)) == []


async def test_a_config_that_skipped_validation_is_still_refused_before_any_socket(
    rig: Rig, proxies: list[Socks5Proxy]
) -> None:
    proxy = rig.proxy()
    proxies.append(proxy)
    # ``model_construct`` skips validators, as a careless caller (or a deserialiser) might.
    forged = ClientConfig.model_construct(
        http=HTTPConfig(base_url=f"http://{API_HOST}:{API_PORT}"),
        network=NetworkConfig.model_construct(
            admin_approved=False,
            proxy_url=SecretStr(f"socks5h://{PROXY_USER}:{PROXY_PASS}@127.0.0.1:{proxy.port}"),
        ),
    )
    with pytest.raises(ConfigurationError) as info:
        AsyncAnarchyClient(token=rig.token, config=forged)
    assert proxy.connects == []
    assert rig.server.requests == []
    assert _leaks(_error_text(info.value)) == []


def test_environment_proxies_are_ignored(
    rig: Rig, proxies: list[Socks5Proxy], monkeypatch: pytest.MonkeyPatch
) -> None:
    bait = Socks5Proxy(routes={})  # a proxy named by the environment must never be used
    bait.start()
    proxies.append(bait)
    for name in ("ALL_PROXY", "HTTP_PROXY", "HTTPS_PROXY", "all_proxy", "http_proxy"):
        monkeypatch.setenv(name, f"socks5h://127.0.0.1:{bait.port}")
    real = rig.proxy()
    proxies.append(real)
    with AnarchyClient(
        token=rig.token, config=rig.config(f"socks5h://127.0.0.1:{real.port}")
    ) as bot:
        bot.me()
    assert bait.connects == []
    assert len(real.connects) == 1


# --------------------------------------------------------------------------- the optional dependency is explicit
@pytest.mark.parametrize("flavor", ["async", "sync"])
def test_missing_socksio_names_the_extra_and_leaks_nothing(
    rig: Rig, monkeypatch: pytest.MonkeyPatch, flavor: str
) -> None:
    monkeypatch.setitem(sys.modules, "socksio", None)  # makes ``import socksio`` fail
    config = rig.config(f"socks5h://{PROXY_USER}:{PROXY_PASS}@127.0.0.1:9")
    build = AsyncAnarchyClient if flavor == "async" else AnarchyClient
    with pytest.raises(MissingDependencyError) as info:
        build(token=rig.token, config=config)
    assert info.value.extra == "socks"
    assert 'pip install "AnarchyBots[socks]"' in str(info.value)
    assert _leaks(_error_text(info.value)) == []


def test_http_proxies_do_not_need_socksio(rig: Rig, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setitem(sys.modules, "socksio", None)
    config = rig.config("http://127.0.0.1:9")
    with AnarchyClient(token=rig.token, config=config):
        pass  # building the client must not demand the SOCKS extra
