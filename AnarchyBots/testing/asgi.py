"""ASGI adapter and a tiny uvicorn runner for the fake API.

The app is plain ASGI 3 (no Starlette): it reads the request, calls
:meth:`FakeAnarchyCore.handle_async` and writes the answer.  Injected connection failures are
modelled on a real socket as follows: ``reset`` / ``protocol`` send a truncated body (the HTTP
client sees an incomplete response) and ``timeout`` stalls until the client gives up.  Failures
that happen *before* a request is sent (``connect``, ``tls``, ``dns`` ...) cannot be produced by a
server that already accepted the connection; they answer 503 instead.  Use the ``MockTransport``
adapters when you need those.
"""

from __future__ import annotations

import contextlib
import threading
import time
from contextlib import contextmanager
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any
from urllib.parse import parse_qsl, quote

from AnarchyBots.utils.aio import wait_within

if TYPE_CHECKING:
    from collections.abc import Callable, Generator

    from AnarchyBots.testing.core import FakeAnarchyCore

__all__ = ["RunningServer", "make_asgi_app", "serve"]

_Scope = dict[str, Any]


async def _until_disconnect(receive: Any) -> None:
    while (await receive())["type"] != "http.disconnect":
        pass


def make_asgi_app(core: FakeAnarchyCore) -> Callable[[_Scope, Any, Any], Any]:
    """Wrap a core as an ASGI application."""

    async def app(scope: _Scope, receive: Any, send: Any) -> None:
        if scope["type"] == "lifespan":
            while True:
                message = await receive()
                if message["type"] == "lifespan.startup":
                    await send({"type": "lifespan.startup.complete"})
                elif message["type"] == "lifespan.shutdown":
                    await send({"type": "lifespan.shutdown.complete"})
                    return
        if scope["type"] != "http":
            return

        chunks: list[bytes] = []
        while True:
            message = await receive()
            if message["type"] == "http.request":
                chunks.append(message.get("body", b""))
                if not message.get("more_body", False):
                    break
            elif message["type"] == "http.disconnect":
                return
        headers = {k.decode("latin-1").lower(): v.decode("latin-1") for k, v in scope["headers"]}
        raw_path = scope.get("raw_path")
        path = raw_path.decode("ascii") if raw_path else quote(scope["path"])
        path = path.partition("?")[0]
        query = dict(
            parse_qsl(scope.get("query_string", b"").decode("ascii"), keep_blank_values=True)
        )
        client = scope.get("client") or ("127.0.0.1", 0)
        response = await core.handle_async(
            scope["method"], path, headers, query, b"".join(chunks), client_address=str(client[0])
        )

        if response.drop in ("reset", "protocol"):
            await send(
                {
                    "type": "http.response.start",
                    "status": 200,
                    "headers": [(b"content-length", b"4096")],
                }
            )
            await send({"type": "http.response.body", "body": b'{"anarchy', "more_body": False})
            return
        if response.drop == "timeout":
            # stall (no answer at all) until the client gives up, but never forever
            with contextlib.suppress(TimeoutError):
                await wait_within(_until_disconnect(receive), 60)
            return
        status, body, out_headers = response.status, response.body, response.headers
        if response.drop is not None:  # nothing to model on an accepted connection
            status, body, out_headers = 503, b"", {"Retry-After": "1"}
        await send(
            {
                "type": "http.response.start",
                "status": status,
                "headers": [
                    (k.lower().encode("latin-1"), v.encode("latin-1"))
                    for k, v in out_headers.items()
                ]
                + [(b"content-length", str(len(body)).encode("ascii"))],
            }
        )
        await send({"type": "http.response.body", "body": body})

    return app


@dataclass(frozen=True, slots=True)
class RunningServer:
    """A fake API listening on a local port."""

    host: str
    port: int

    @property
    def base_url(self) -> str:
        return f"http://{self.host}:{self.port}"


@contextmanager
def serve(app: Any, *, host: str = "127.0.0.1", port: int = 0) -> Generator[RunningServer]:
    """Run ``app`` under uvicorn in a daemon thread; yields once it accepts connections.

    ``port=0`` picks a free port.  Raises ``ImportError`` with an install hint if uvicorn is
    missing.
    """
    try:
        import uvicorn
    except ImportError as exc:  # pragma: no cover - environment dependent
        raise ImportError(
            "Serving the fake API on a real port needs uvicorn: pip install uvicorn"
        ) from exc

    config = uvicorn.Config(app, host=host, port=port, log_level="warning", lifespan="on")
    server = uvicorn.Server(config)
    failures: list[BaseException] = []

    def run() -> None:
        try:
            server.run()
        except BaseException as exc:  # incl. SystemExit on a bind error; reported below
            failures.append(exc)

    thread = threading.Thread(target=run, name="fake-anarchy-uvicorn", daemon=True)
    thread.start()
    deadline = time.monotonic() + 15
    while not server.started:
        if not thread.is_alive() or time.monotonic() > deadline:
            server.should_exit = True
            message = "the fake Anarchy server failed to start"
            raise RuntimeError(message) from (failures[0] if failures else None)
        time.sleep(0.01)
    actual_port = server.servers[0].sockets[0].getsockname()[1]
    try:
        yield RunningServer(host, int(actual_port))
    finally:
        server.should_exit = True
        thread.join(timeout=10)
