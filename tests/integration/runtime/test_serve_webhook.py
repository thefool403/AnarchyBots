"""``serve_webhook``: a real local server, signed deliveries over HTTP, a fake tunnel and a fake keyboard."""

# ruff: noqa: PT018

from __future__ import annotations

import asyncio
import json
import queue
import socket
from typing import TYPE_CHECKING, Any, TextIO, cast

import httpx
import pytest

from AnarchyBots.testing.signing import sign_webhook
from AnarchyBots.webhook.serve import ServeConsole, ServeError, serve_webhook
from AnarchyBots.webhook.tunnel import TunnelError, TunnelInfo

if TYPE_CHECKING:
    from collections.abc import Callable

pytestmark = pytest.mark.integration

SECRET = "whsec_test_0123456789abcdef"


def free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return int(probe.getsockname()[1])


class FakeTunnel:
    """Stands in for ngrok: no program, no network."""

    name = "fake-tunnel"

    def __init__(self, *, fail: Exception | None = None) -> None:
        self.fail = fail
        self.started_on: int | None = None
        self.stopped = False

    def start(self, port: int) -> TunnelInfo:
        if self.fail is not None:
            raise self.fail
        self.started_on = port
        return TunnelInfo("fake", "https://fake-1.example.test", "http://127.0.0.1:4040")

    def stop(self) -> None:
        self.stopped = True


class Keyboard:
    """A blocking ``readline`` fed by the test, like a terminal."""

    def __init__(self) -> None:
        self._lines: queue.Queue[str] = queue.Queue()

    def type(self, text: str) -> None:
        self._lines.put(text + "\n")

    def eof(self) -> None:
        self._lines.put("")

    def readline(self) -> str:
        return self._lines.get()

    def as_stream(self) -> TextIO:
        return cast("TextIO", self)


def delivery(harness: Any, client: Any, text: str, event_id: str) -> tuple[bytes, dict[str, str]]:
    wire = harness.server.build_event(
        harness.bot,
        "message",
        harness.thread,
        message={
            "messageId": "90210",
            "content": text,
            "createdTime": "2026-12-01T00:00:00.000Z",
            "mentions": [],
            "author": {"uid": harness.ana.uid, "nickname": "Ana", "role": 101, "level": 1},
        },
    )
    wire["eventId"] = event_id
    body = json.dumps(wire, separators=(",", ":")).encode()
    return body, sign_webhook(body, SECRET, timestamp=int(client.clock.time()), event_id=event_id)


def seen(lines: list[str], needle: str) -> Callable[[], bool]:
    return lambda: any(needle in line for line in lines)


async def test_the_whole_flow_through_a_fake_tunnel(harness: Any) -> None:
    lines: list[str] = []
    console = ServeConsole(out=lines.append)
    client = harness.client(hooks=[console.transport_hooks])
    handled: list[str] = []
    client.add_handler(lambda e: handled.append(e.message.content), "message")
    tunnel, keyboard, port = FakeTunnel(), Keyboard(), free_port()
    task = harness.spawn(
        serve_webhook(
            client,
            secrets=[SECRET],
            port=port,
            tunnel=tunnel,
            console=console,
            command_input=keyboard.as_stream(),
        )
    )
    await harness.until(seen(lines, "Type  help"), timeout=20)

    # the mandatory setup guide is on screen, with the public URL and the numbered steps
    screen = "\n".join(lines)
    assert tunnel.started_on == port
    assert "https://fake-1.example.test/hook" in screen
    assert "http://127.0.0.1:4040" in screen
    assert "1. Open the Anarchy app" in screen and "3. Type  test" in screen

    body, headers = delivery(
        harness, client, "from the phone", "7c8d9e0f-1a2b-4c3d-8e4f-000000000001"
    )
    async with httpx.AsyncClient(base_url=f"http://127.0.0.1:{port}") as http:
        assert (await http.get("/healthz")).json() == {"ok": True}
        assert (await http.post("/hook", content=body, headers=headers)).status_code == 200
        await harness.until(lambda: handled)
        assert handled == ["from the phone"]

        forged = {**headers, "X-Anarchy-Bot-Signature": "v1=" + "0" * 64}
        assert (await http.post("/hook", content=body, headers=forged)).status_code == 401
        assert (
            await http.post("/hook", content=body, headers=headers)
        ).status_code == 200  # duplicate
        assert (await http.post("/hook", content=b"x" * 300_000)).status_code == 413
        assert (await http.post("/nope", content=b"{}")).status_code == 404

        # the console shows what happened
        assert seen(lines, "<- POST /hook 200 accepted id=7c8d9e0f")()
        assert seen(lines, "<- POST /hook 401 rejected reason=bad_signature")()
        assert seen(lines, "<- POST /hook 200 duplicate")()
        assert seen(lines, "EVENT   handled message")()
        assert not seen(lines, "from the phone")()  # chat text is hidden by default

        # keyboard commands: counters, toggles, help and typos
        keyboard.type("status")
        await harness.until(seen(lines, "1 accepted, 1 duplicates, 2 rejected"))
        keyboard.type("logs webhook off")
        await harness.until(seen(lines, "logs on: events, api | off: webhook"))
        before = len(lines)
        body2, headers2 = delivery(
            harness, client, "second", "7c8d9e0f-1a2b-4c3d-8e4f-000000000002"
        )
        assert (await http.post("/hook", content=body2, headers=headers2)).status_code == 200
        await harness.until(lambda: "second" in handled)
        assert not any(
            "WEBHOOK" in line for line in lines[before:]
        )  # switched off, still processed
        keyboard.type("logs on")
        keyboard.type("help")
        await harness.until(seen(lines, "Commands (type one here"))
        keyboard.type("bogus")
        await harness.until(seen(lines, "unknown command 'bogus'"))
        keyboard.type("logs sideways")
        await harness.until(seen(lines, "unknown log setting"))

    keyboard.type("quit")
    await asyncio.wait_for(task, timeout=20)
    assert tunnel.stopped
    assert lines[-1].startswith("Stopped.")
    keyboard.eof()


async def test_the_test_command_explains_a_bot_without_a_saved_webhook(harness: Any) -> None:
    lines: list[str] = []
    console = ServeConsole(out=lines.append)
    client = harness.client(hooks=[console.transport_hooks])
    keyboard = Keyboard()
    task = harness.spawn(
        serve_webhook(
            client,
            secrets=[SECRET],
            port=free_port(),
            tunnel=FakeTunnel(),
            console=console,
            command_input=keyboard.as_stream(),
        )
    )
    await harness.until(seen(lines, "Type  help"), timeout=20)
    keyboard.type("test")
    await harness.until(seen(lines, "NOT sent to a URL"))
    assert seen(lines, "paste the public URL in the Anarchy app")()
    assert seen(lines, "API     -> POST /events/test 200")()  # the API request log shows the call
    keyboard.type("quit")
    await asyncio.wait_for(task, timeout=20)
    keyboard.eof()


async def test_the_test_command_explains_a_failed_delivery(harness: Any) -> None:
    harness.server.set_webhook(
        harness.bot, "https://bot.example/hook", secret=SECRET, handler=lambda _raw, _h: 500
    )
    lines: list[str] = []
    console = ServeConsole(out=lines.append)
    client = harness.client(hooks=[console.transport_hooks])
    keyboard = Keyboard()
    task = harness.spawn(
        serve_webhook(
            client,
            secrets=[SECRET],
            port=free_port(),
            tunnel=FakeTunnel(),
            console=console,
            command_input=keyboard.as_stream(),
        )
    )
    await harness.until(seen(lines, "Type  help"), timeout=20)
    keyboard.type("test")
    await harness.until(seen(lines, "test FAILED: http_error (HTTP 500)"))
    assert seen(lines, "your server answered with an HTTP error status")()
    assert seen(lines, "is the URL in the Anarchy app exactly the one shown above")()
    keyboard.type("quit")
    await asyncio.wait_for(task, timeout=20)
    keyboard.eof()


async def test_without_a_keyboard_it_still_serves_and_stops_on_cancel(harness: Any) -> None:
    lines: list[str] = []
    console = ServeConsole(out=lines.append)
    client = harness.client()
    port = free_port()
    task = harness.spawn(serve_webhook(client, secrets=[SECRET], port=port, console=console))
    await harness.until(seen(lines, "No keyboard input attached"), timeout=20)
    assert seen(lines, "No tunnel")()
    assert seen(lines, "http://127.0.0.1:" + str(port) + "/hook")()
    async with httpx.AsyncClient(base_url=f"http://127.0.0.1:{port}") as http:
        assert (await http.get("/healthz")).status_code == 200
    await harness.cancel(task)
    assert lines[-1].startswith("Stopped.")


async def test_a_busy_port_is_explained_before_anything_starts(harness: Any) -> None:
    client = harness.client()
    with socket.socket() as holder:
        holder.bind(("127.0.0.1", 0))
        holder.listen()
        port = holder.getsockname()[1]
        with pytest.raises(ServeError, match=f"port {port} is already in use") as excinfo:
            await serve_webhook(
                client, secrets=[SECRET], port=port, console=ServeConsole(out=lambda _l: None)
            )
    assert f"--port {port + 1}" in str(excinfo.value)


async def test_a_tunnel_failure_stops_the_server_and_frees_the_port(harness: Any) -> None:
    client = harness.client()
    port = free_port()
    lines: list[str] = []
    with pytest.raises(TunnelError, match="rejected the authtoken"):
        await serve_webhook(
            client,
            secrets=[SECRET],
            port=port,
            tunnel=FakeTunnel(fail=TunnelError("ngrok rejected the authtoken (ERR_NGROK_4018)")),
            console=ServeConsole(out=lines.append),
        )
    with socket.socket() as probe:  # the local server is gone: the port can be bound again
        probe.bind(("127.0.0.1", port))
    assert not seen(lines, "YOUR PUBLIC WEBHOOK URL")()


async def test_a_non_local_host_gets_a_warning(harness: Any) -> None:
    lines: list[str] = []
    client = harness.client()
    port = free_port()
    task = harness.spawn(
        serve_webhook(
            client,
            secrets=[SECRET],
            host="0.0.0.0",  # noqa: S104 - the point of the test: a non-loopback address must warn
            port=port,
            console=ServeConsole(out=lines.append),
        )
    )
    await harness.until(seen(lines, "No keyboard input attached"), timeout=20)
    assert seen(lines, "reachable from your whole network")()
    await harness.cancel(task)


async def test_a_missing_server_package_names_the_serve_extra(
    harness: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    import sys

    from AnarchyBots.exceptions import MissingDependencyError

    monkeypatch.setitem(sys.modules, "uvicorn", None)  # `import uvicorn` now fails
    with pytest.raises(MissingDependencyError, match=r"AnarchyBots\[serve\]"):
        await serve_webhook(harness.client(), secrets=[SECRET], port=free_port())


async def test_the_banner_shows_the_discord_link_and_an_update_notice(
    harness: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    notice = "Update available: 0.3.0 -> 0.3.1. Install it with: anarchy-bot update"
    monkeypatch.setattr("AnarchyBots.webhook.serve._update_notice", lambda: notice)
    lines: list[str] = []
    console = ServeConsole(out=lines.append)
    keyboard = Keyboard()
    task = harness.spawn(
        serve_webhook(
            harness.client(),
            secrets=[SECRET],
            port=free_port(),
            tunnel=FakeTunnel(),
            console=console,
            command_input=keyboard.as_stream(),
        )
    )
    await harness.until(seen(lines, "Type  help"), timeout=20)
    assert seen(lines, "Questions or ideas? Join our Discord: https://discord.gg/")()
    assert seen(lines, notice)()
    keyboard.type("url")  # the steps can be shown again, with the same extra lines
    await harness.until(lambda: sum("Join our Discord" in line for line in lines) == 2)
    keyboard.type("quit")
    await asyncio.wait_for(task, timeout=20)
    keyboard.eof()


async def test_update_lookup_can_be_switched_off(
    harness: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    def must_not_run() -> str:
        raise AssertionError("the update lookup ran")

    monkeypatch.setattr("AnarchyBots.webhook.serve._update_notice", must_not_run)
    lines: list[str] = []
    task = harness.spawn(
        serve_webhook(
            harness.client(),
            secrets=[SECRET],
            port=free_port(),
            console=ServeConsole(out=lines.append),
            check_updates=False,
        )
    )
    await harness.until(seen(lines, "No keyboard input attached"), timeout=20)
    assert seen(lines, "Join our Discord")()
    await harness.cancel(task)
