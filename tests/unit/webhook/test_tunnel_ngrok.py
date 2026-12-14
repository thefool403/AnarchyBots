"""The ngrok tunnel adapter, against a fake ``pyngrok`` (no network, no ngrok program)."""

from __future__ import annotations

import inspect
import sys
from types import SimpleNamespace
from typing import Any

import pytest

from AnarchyBot.exceptions import ConfigurationError
from AnarchyBot.webhook.tunnel import NgrokTunnel, TunnelError, explain_ngrok_error

TOKEN = "2abcDEFghiJKLmnoPQRstuVWXyz_0123456789abcdefghijkl"


class PyngrokError(Exception):
    pass


class FakePyngrok:
    """Records what the adapter asks pyngrok to do."""

    def __init__(
        self,
        *,
        public_url: str = "https://abcd-12-34.ngrok-free.app",
        fail: Exception | None = None,
    ) -> None:
        self.public_url = public_url
        self.fail = fail
        self.connected: list[tuple[Any, ...]] = []
        self.disconnected: list[str] = []
        self.kills = 0
        self.configs: list[SimpleNamespace] = []

    def modules(self) -> dict[str, Any]:
        def config(**kwargs: Any) -> SimpleNamespace:
            made = SimpleNamespace(**kwargs)
            self.configs.append(made)
            return made

        def connect(addr: str, proto: str, **kwargs: Any) -> SimpleNamespace:
            if self.fail is not None:
                raise self.fail
            self.connected.append((addr, proto, kwargs))
            return SimpleNamespace(public_url=self.public_url)

        return {
            "pyngrok.conf": SimpleNamespace(PyngrokConfig=config),
            "pyngrok.exception": SimpleNamespace(PyngrokError=PyngrokError),
            "pyngrok.ngrok": SimpleNamespace(
                connect=connect,
                disconnect=lambda url, pyngrok_config=None: self.disconnected.append(url),
                kill=lambda pyngrok_config=None: setattr(self, "kills", self.kills + 1),
                get_ngrok_process=lambda cfg: SimpleNamespace(api_url="http://127.0.0.1:4040"),
            ),
        }


@pytest.fixture
def fake(monkeypatch: pytest.MonkeyPatch) -> FakePyngrok:
    fake = FakePyngrok()
    for name, module in fake.modules().items():
        monkeypatch.setitem(sys.modules, name, module)
    return fake


class TestValidation:
    @pytest.mark.parametrize("token", ["", "abc12", "has a space in the middle 12345", "x" * 600])
    def test_a_bad_authtoken_is_refused_without_echoing_it(self, token: str) -> None:
        with pytest.raises(ConfigurationError, match="authtoken looks wrong") as excinfo:
            NgrokTunnel(authtoken=token)
        assert token not in str(excinfo.value) or token == ""

    def test_domain_is_normalised_and_checked(self) -> None:
        assert (
            NgrokTunnel(authtoken=TOKEN, domain="https://My-Bot.ngrok-free.app/").domain
            == "My-Bot.ngrok-free.app"
        )
        with pytest.raises(ConfigurationError, match="host name"):
            NgrokTunnel(authtoken=TOKEN, domain="not a domain")

    def test_region_and_timeout_are_checked(self) -> None:
        with pytest.raises(ConfigurationError, match="region"):
            NgrokTunnel(authtoken=TOKEN, region="mars")
        with pytest.raises(ConfigurationError, match="startup_timeout"):
            NgrokTunnel(authtoken=TOKEN, startup_timeout=0)

    def test_the_authtoken_is_not_in_the_repr(self) -> None:
        text = repr(NgrokTunnel(authtoken=TOKEN, domain="my.ngrok-free.app"))
        assert TOKEN not in text
        assert "<hidden>" in text
        assert NgrokTunnel(authtoken=TOKEN).name == "ngrok"

    def test_the_port_is_checked(self, fake: FakePyngrok) -> None:
        with pytest.raises(ConfigurationError, match="port"):
            NgrokTunnel(authtoken=TOKEN).start(70000)
        assert fake.connected == []


class TestStart:
    def test_it_opens_an_http_tunnel_to_the_local_port_and_returns_the_https_url(
        self, fake: FakePyngrok
    ) -> None:
        tunnel = NgrokTunnel(
            authtoken=TOKEN, region="eu", ngrok_path="C:/tools/ngrok.exe", startup_timeout=30
        )
        info = tunnel.start(8080)
        assert info.provider == "ngrok"
        assert info.public_url == "https://abcd-12-34.ngrok-free.app"
        assert info.inspector_url == "http://127.0.0.1:4040"
        addr, proto, kwargs = fake.connected[0]
        assert (addr, proto) == ("8080", "http")
        assert set(kwargs) == {"pyngrok_config"}  # no static domain requested
        config = fake.configs[0]
        assert config.auth_token == TOKEN
        assert (config.region, config.ngrok_path, config.startup_timeout) == (
            "eu",
            "C:/tools/ngrok.exe",
            30,
        )

    def test_a_static_domain_is_requested_as_the_endpoint_url(self, fake: FakePyngrok) -> None:
        NgrokTunnel(authtoken=TOKEN, domain="my-bot.ngrok-free.app").start(9000)
        assert fake.connected[0][2]["url"] == "https://my-bot.ngrok-free.app"

    def test_a_trailing_slash_is_removed_from_the_url(self, fake: FakePyngrok) -> None:
        fake.public_url = "https://x.ngrok-free.app/"
        assert NgrokTunnel(authtoken=TOKEN).start(8080).public_url == "https://x.ngrok-free.app"

    def test_a_non_https_address_is_refused_and_ngrok_is_stopped(self, fake: FakePyngrok) -> None:
        fake.public_url = "http://x.ngrok-free.app"
        with pytest.raises(TunnelError, match="https"):
            NgrokTunnel(authtoken=TOKEN).start(8080)
        assert fake.kills == 1

    def test_starting_twice_is_refused(self, fake: FakePyngrok) -> None:
        tunnel = NgrokTunnel(authtoken=TOKEN)
        tunnel.start(8080)
        with pytest.raises(TunnelError, match="already running"):
            tunnel.start(8080)


class TestFailures:
    @pytest.mark.parametrize(
        ("raw", "expected"),
        [
            ("ERR_NGROK_4018 authentication failed", "rejected the authtoken"),
            ("ERR_NGROK_108 limited to 1 session", "only one running agent"),
            ("ERR_NGROK_334 endpoint already online", "already online"),
            ("failed to download ngrok: timed out", "check the internet connection"),
            ("something else entirely", "something else entirely"),
        ],
    )
    def test_known_ngrok_errors_become_instructions(self, raw: str, expected: str) -> None:
        assert expected in explain_ngrok_error(raw)

    def test_a_pyngrok_error_becomes_a_tunnel_error_without_the_token(
        self, fake: FakePyngrok
    ) -> None:
        fake.fail = PyngrokError(f"ERR_NGROK_4018 bad token {TOKEN}")
        with pytest.raises(TunnelError) as excinfo:
            NgrokTunnel(authtoken=TOKEN).start(8080)
        assert "rejected the authtoken" in str(excinfo.value)
        assert TOKEN not in str(excinfo.value)
        assert fake.kills == 1  # a half-started ngrok program is not left running

    def test_an_os_error_is_reported_too(self, fake: FakePyngrok) -> None:
        fake.fail = PermissionError("ngrok.exe is blocked by antivirus")
        with pytest.raises(TunnelError, match="blocked by antivirus"):
            NgrokTunnel(authtoken=TOKEN).start(8080)


class TestStop:
    def test_stop_closes_the_tunnel_and_the_program(self, fake: FakePyngrok) -> None:
        tunnel = NgrokTunnel(authtoken=TOKEN)
        tunnel.start(8080)
        tunnel.stop()
        assert fake.disconnected == ["https://abcd-12-34.ngrok-free.app"]
        assert fake.kills == 1

    def test_stop_is_safe_before_start_and_twice(self, fake: FakePyngrok) -> None:
        tunnel = NgrokTunnel(authtoken=TOKEN)
        tunnel.stop()
        tunnel.start(8080)
        tunnel.stop()
        tunnel.stop()
        assert fake.kills == 1

    def test_a_failing_disconnect_still_stops_the_program_and_is_reported(
        self, fake: FakePyngrok, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        seen: list[tuple[str, str]] = []
        tunnel = NgrokTunnel(
            authtoken=TOKEN, on_log=lambda level, message: seen.append((level, message))
        )
        tunnel.start(8080)

        def boom(url: str, pyngrok_config: Any = None) -> None:
            raise PyngrokError(f"cannot close, token {TOKEN}")

        monkeypatch.setattr(sys.modules["pyngrok.ngrok"], "disconnect", boom)
        tunnel.stop()
        assert fake.kills == 1
        assert seen
        assert TOKEN not in seen[0][1]


class TestLogForwarding:
    def log(self, level: str, msg: str) -> SimpleNamespace:
        return SimpleNamespace(lvl=level, msg=msg, err=None, line=msg)

    def test_only_warnings_and_errors_are_forwarded_and_scrubbed(self) -> None:
        seen: list[tuple[str, str]] = []
        tunnel = NgrokTunnel(
            authtoken=TOKEN, on_log=lambda level, message: seen.append((level, message))
        )
        tunnel._forward_log(self.log("INFO", "started tunnel"))
        tunnel._forward_log(self.log("WARN", f"slow connection {TOKEN}"))
        tunnel._forward_log(self.log("EROR", "session closed"))
        assert [level for level, _ in seen] == ["warning", "error"]
        assert TOKEN not in seen[0][1]


def test_pyngrok_still_has_the_functions_and_options_the_adapter_uses() -> None:
    """Contract check against the REAL pyngrok (offline): catches an upstream rename at upgrade time."""
    conf = pytest.importorskip("pyngrok.conf")
    ngrok = pytest.importorskip("pyngrok.ngrok")
    exception = pytest.importorskip("pyngrok.exception")
    config_params = set(inspect.signature(conf.PyngrokConfig).parameters)
    assert {
        "auth_token",
        "ngrok_path",
        "region",
        "startup_timeout",
        "log_event_callback",
    } <= config_params
    connect = inspect.signature(ngrok.connect)
    assert list(connect.parameters)[:2] == ["addr", "proto"]
    assert "pyngrok_config" in connect.parameters
    assert "pyngrok_config" in inspect.signature(ngrok.disconnect).parameters
    assert "pyngrok_config" in inspect.signature(ngrok.kill).parameters
    assert hasattr(ngrok, "get_ngrok_process")
    assert issubclass(exception.PyngrokError, Exception)


def test_a_missing_pyngrok_is_reported_when_the_tunnel_is_created(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from AnarchyBot.exceptions import MissingDependencyError

    for name in [n for n in sys.modules if n == "pyngrok" or n.startswith("pyngrok.")]:
        monkeypatch.delitem(sys.modules, name)
    monkeypatch.setitem(
        sys.modules, "pyngrok", None
    )  # makes `import pyngrok` fail like an uninstalled package
    with pytest.raises(MissingDependencyError, match=r"anarchy-bot-sdk\[ngrok\]"):
        NgrokTunnel(authtoken=TOKEN)
