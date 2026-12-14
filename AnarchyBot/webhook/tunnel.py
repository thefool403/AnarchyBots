"""Public https URL for a webhook server running on this device, through ngrok.

Anarchy delivers webhooks to a **public https URL**. A phone, a laptop or a home PC has none, so without
a server (VPS) the bot could only poll. A tunnel solves that: ngrok opens an outbound connection and gives
your local port a public ``https://<name>.ngrok-free.app`` address.

>>> tunnel = NgrokTunnel(authtoken=os.environ["NGROK_AUTHTOKEN"])
>>> info = tunnel.start(8080)          # blocking: starts ngrok (downloads it on first use)
>>> info.public_url                    # 'https://abcd-12-34.ngrok-free.app'
>>> tunnel.stop()

Requires ``pip install "anarchy-bot-sdk[ngrok]"`` (the `pyngrok <https://pypi.org/project/pyngrok/>`_
package, MIT, pure Python). pyngrok downloads the official ``ngrok`` program from ngrok on first use unless
you point ``ngrok_path`` at one you already installed.

Security: the authtoken is a secret. It is never part of ``repr`` or of an error message, and the CLI
only reads it from an environment variable or a hidden prompt, never from an argument.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Final, Protocol

from AnarchyBot.exceptions import AnarchyError, ConfigurationError
from AnarchyBot.utils.optional import require
from AnarchyBot.utils.redact import redact_text

if TYPE_CHECKING:
    from collections.abc import Callable

__all__ = ["NGROK_AUTHTOKEN_URL", "NgrokTunnel", "Tunnel", "TunnelError", "TunnelInfo"]

NGROK_AUTHTOKEN_URL: Final = "https://dashboard.ngrok.com/get-started/your-authtoken"
_DOMAIN_RE: Final = re.compile(r"(?:[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?\.)+[A-Za-z]{2,}")
_TOKEN_RE: Final = re.compile(r"[\x21-\x7e]{8,512}")  # printable ASCII, no spaces
_REGIONS: Final = frozenset({"us", "eu", "ap", "au", "sa", "jp", "in"})

# ngrok error code -> what it means for the person running the bot and what to do about it.
_KNOWN_ERRORS: Final = (
    (
        "ERR_NGROK_4018",
        (
            "ngrok rejected the authtoken (missing, mistyped or revoked). Copy the current one from "
            f"{NGROK_AUTHTOKEN_URL} and set it again."
        ),
    ),
    (
        "ERR_NGROK_105",
        f"ngrok rejected the authtoken (it is not valid). Copy it again from {NGROK_AUTHTOKEN_URL}.",
    ),
    (
        "ERR_NGROK_108",
        (
            "ngrok allows only one running agent per account on the free plan, and another one is online "
            "(maybe on another device, or a previous run that is still open). Stop it, or end its session "
            "from the Agents page of your ngrok dashboard, then try again."
        ),
    ),
    (
        "ERR_NGROK_334",
        (
            "that ngrok domain is already online in another tunnel. Stop the other tunnel or use a "
            "different domain."
        ),
    ),
)


class TunnelError(AnarchyError):
    """The public tunnel could not be opened. The message says what to fix and never holds a secret."""


@dataclass(frozen=True, slots=True)
class TunnelInfo:
    """What a started tunnel exposes."""

    provider: str
    public_url: str
    """``https://host`` of the tunnel, without a path."""
    inspector_url: str | None = None
    """Local web page that lists every request that went through the tunnel (ngrok's inspector)."""


class Tunnel(Protocol):
    """A tunnel provider. :class:`NgrokTunnel` is the built-in one; anything with this shape works."""

    @property
    def name(self) -> str:
        """Short provider name shown in the console (``"ngrok"``)."""
        ...

    def start(self, port: int) -> TunnelInfo:
        """Expose ``localhost:port`` publicly (blocking). Raises :class:`TunnelError`."""
        ...

    def stop(self) -> None:
        """Close the tunnel and stop the helper program (idempotent)."""
        ...


def explain_ngrok_error(message: str) -> str:
    """Turn an ngrok/pyngrok failure into a short instruction (known codes) or the raw text."""
    for code, advice in _KNOWN_ERRORS:
        if code in message:
            return f"{advice} [{code}]"
    lowered = message.lower()
    if "download" in lowered or "urlopen" in lowered or "timed out" in lowered:
        return (
            "could not download or reach ngrok: check the internet connection (pyngrok downloads the "
            "ngrok program on first use). To use an already installed ngrok, pass its path "
            f"(--ngrok-bin). Details: {message[:300]}"
        )
    return message[:400]


@dataclass(slots=True, repr=False)
class NgrokTunnel:
    """Open an ngrok https tunnel to a local port.

    Args:
        authtoken: Your ngrok authtoken (a secret; free account at https://dashboard.ngrok.com).
        ngrok_path: Use this ``ngrok`` program instead of letting pyngrok download one.
        domain: A domain you own on ngrok (for example your free static domain) so the public URL is
            the same on every run. Without it ngrok picks the address and it may change per run.
        region: ngrok region code (``us``, ``eu``, ``ap``, ``au``, ``sa``, ``jp``, ``in``).
        startup_timeout: Seconds to wait for ngrok to come online.
        on_log: ``(level, message)`` receiver for warnings and errors printed by ngrok itself.
    """

    authtoken: str
    ngrok_path: str | None = None
    domain: str | None = None
    region: str | None = None
    startup_timeout: int = 20
    on_log: Callable[[str, str], None] | None = None

    _config: Any = field(default=None, init=False)
    _public_url: str | None = field(default=None, init=False)

    def __post_init__(self) -> None:
        require(
            "pyngrok.ngrok", extra="ngrok", package="pyngrok"
        )  # fail now, not after the server started
        if not _TOKEN_RE.fullmatch(self.authtoken):
            raise ConfigurationError(
                "The ngrok authtoken looks wrong (empty, too short or it contains spaces). "
                f"Copy it again from {NGROK_AUTHTOKEN_URL}."
            )
        if self.domain is not None:
            self.domain = self.domain.strip().removeprefix("https://").rstrip("/")
            if not _DOMAIN_RE.fullmatch(self.domain):
                raise ConfigurationError(
                    "The ngrok domain must be a host name such as my-bot.ngrok-free.app."
                )
        if self.region is not None and self.region not in _REGIONS:
            raise ConfigurationError(
                f"The ngrok region must be one of: {', '.join(sorted(_REGIONS))}."
            )
        if not 1 <= self.startup_timeout <= 120:
            raise ConfigurationError("startup_timeout must be between 1 and 120 seconds.")

    @property
    def name(self) -> str:
        """Provider name shown in the console."""
        return "ngrok"

    def __repr__(self) -> str:
        return f"NgrokTunnel(domain={self.domain!r}, region={self.region!r}, authtoken=<hidden>)"

    # ------------------------------------------------------------------ lifecycle
    def start(self, port: int) -> TunnelInfo:
        """Start ngrok (downloading it on first use) and open an https tunnel to ``localhost:port``."""
        if not 1 <= port <= 65535:
            raise ConfigurationError("port must be between 1 and 65535.")
        if self._public_url is not None:
            raise TunnelError("This tunnel is already running; call stop() first.")
        conf = require("pyngrok.conf", extra="ngrok", package="pyngrok")
        ngrok = require("pyngrok.ngrok", extra="ngrok", package="pyngrok")
        failure = require("pyngrok.exception", extra="ngrok", package="pyngrok")

        config = conf.PyngrokConfig(
            auth_token=self.authtoken,
            ngrok_path=self.ngrok_path,
            region=self.region,
            startup_timeout=self.startup_timeout,
            log_event_callback=self._forward_log,
        )
        options: dict[str, Any] = {}
        if self.domain:
            options["url"] = f"https://{self.domain}"
        try:
            tunnel = ngrok.connect(str(port), "http", pyngrok_config=config, **options)
        except failure.PyngrokError as exc:
            self._kill(ngrok, config)
            raise TunnelError(
                explain_ngrok_error(redact_text(str(exc), [self.authtoken]))
            ) from None
        except OSError as exc:  # missing/blocked ngrok program, no permission, no network
            self._kill(ngrok, config)
            raise TunnelError(
                explain_ngrok_error(redact_text(str(exc), [self.authtoken]))
            ) from None

        url = str(tunnel.public_url or "")
        if not url.startswith("https://"):
            self._kill(ngrok, config)
            raise TunnelError("ngrok did not return an https address, which Anarchy requires.")
        self._config = config
        self._public_url = url.rstrip("/")
        return TunnelInfo("ngrok", self._public_url, self._inspector_url(ngrok, config))

    def stop(self) -> None:
        """Close the tunnel and stop the ngrok program. Safe to call twice or after a failed start."""
        config, url = self._config, self._public_url
        self._config, self._public_url = None, None
        if config is None:
            return
        ngrok = require("pyngrok.ngrok", extra="ngrok", package="pyngrok")
        try:
            if url is not None:
                ngrok.disconnect(url, pyngrok_config=config)
        except Exception as exc:  # cleanup must continue to kill the process
            self._forward(("warning", f"could not close the tunnel cleanly: {exc}"))
        self._kill(ngrok, config)

    # ------------------------------------------------------------------ helpers
    def _kill(self, ngrok: Any, config: Any) -> None:
        try:
            ngrok.kill(pyngrok_config=config)
        except Exception as exc:  # nothing else can be done; report it
            self._forward(("warning", f"could not stop the ngrok program: {exc}"))

    @staticmethod
    def _inspector_url(ngrok: Any, config: Any) -> str | None:
        try:
            return str(ngrok.get_ngrok_process(config).api_url)
        except Exception:
            return None

    def _forward(self, event: tuple[str, str]) -> None:
        if self.on_log is not None:
            self.on_log(event[0], redact_text(event[1], [self.authtoken]))

    def _forward_log(self, log: Any) -> None:
        """pyngrok callback: pass warnings and errors from the ngrok program to ``on_log``."""
        level = str(getattr(log, "lvl", "") or "").lower()
        if level not in {"warn", "warning", "eror", "error", "crit", "critical"}:
            return
        message = getattr(log, "err", None) or getattr(log, "msg", None) or getattr(log, "line", "")
        if message:
            self._forward(("error" if level.startswith(("er", "cr")) else "warning", str(message)))
