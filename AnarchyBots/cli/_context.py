"""CLI runtime context: streams, environment, credentials and configuration.

Security rules enforced here (see ``docs/cli.md``):

* The bot token comes **only** from an environment variable (default ``ANARCHY_BOT_TOKEN``, name
  configurable with ``--token-env``) or a hidden interactive prompt (``--prompt-token``, TTY only).
  The parser defines no ``--token``-style option at all, and :func:`find_forbidden_flag` rejects such
  arguments before argparse could echo their values.
* The CLI never reads ``ANARCHY_API`` or any other environment variable that could redirect the token
  to another server. A different origin needs ``--base-url`` *together with* ``--admin-approved-network``
  (the same trusted-administrator policy as ``NetworkConfig``); a configuration file can never approve its
  own network settings.
"""

from __future__ import annotations

import getpass
import json
import os
import re
import sys
import tomllib
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any, Final, TextIO

from AnarchyBots.exceptions import ConfigurationError
from AnarchyBots.utils.time import utcnow

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping, Sequence
    from datetime import datetime

    from AnarchyBots.async_client import AsyncAnarchyClient
    from AnarchyBots.auth import SecretToken
    from AnarchyBots.client import AnarchyClient
    from AnarchyBots.config import ClientConfig

    #: ``factory(token, config, hooks) -> client``; the default builds a real :class:`AnarchyClient`.
    ClientFactory = Callable[[SecretToken, ClientConfig, Sequence[object]], AnarchyClient]
    #: same, for the asynchronous client used by ``serve``.
    AsyncClientFactory = Callable[[SecretToken, ClientConfig, Sequence[object]], AsyncAnarchyClient]

__all__ = [
    "MAX_CONFIG_BYTES",
    "CliContext",
    "CliUsageError",
    "build_config",
    "default_async_client_factory",
    "default_client_factory",
    "find_forbidden_flag",
    "is_tty",
    "load_config_file",
    "make_context",
    "resolve_secret",
    "resolve_token",
]

MAX_CONFIG_BYTES: Final = 1_048_576
_ENV_NAME_RE: Final = re.compile(r"[A-Za-z_][A-Za-z0-9_]{0,127}")
# Option spellings that would put a secret on the command line (never accepted, never echoed).
_FORBIDDEN_FLAG_RE: Final = re.compile(
    r"-{1,2}(token|bot-token|secret|webhook-secret|ngrok-token|ngrok-authtoken|ngrok-auth|authtoken"
    r"|password|passwd|api-?key|auth|authorization)"
    r"(=.*)?",
    re.IGNORECASE | re.DOTALL,
)


class CliUsageError(Exception):
    """Wrong or unsafe command-line usage (exit status 2). The message never contains secrets."""


def find_forbidden_flag(argv: Sequence[str]) -> str | None:
    """Return the canonical name of a secret-carrying option found in ``argv`` (never its value)."""
    for arg in argv:
        if arg == "--":
            break
        match = _FORBIDDEN_FLAG_RE.fullmatch(arg)
        if match:
            return "--" + match.group(1).lower()
    return None


def is_tty(stream: object) -> bool:
    """``True`` if ``stream`` is an interactive terminal (tolerates objects without ``isatty``)."""
    isatty = getattr(stream, "isatty", None)
    try:
        return bool(isatty()) if callable(isatty) else False
    except (ValueError, OSError):
        return False


def default_client_factory(
    token: SecretToken, config: ClientConfig, hooks: Sequence[object]
) -> AnarchyClient:
    """Build the real synchronous client (imported lazily so ``--version`` stays instant)."""
    from AnarchyBots.client import AnarchyClient

    return AnarchyClient(token=token, config=config, hooks=list(hooks))


def default_async_client_factory(
    token: SecretToken, config: ClientConfig, hooks: Sequence[object]
) -> AsyncAnarchyClient:
    """Build the real asynchronous client (imported lazily)."""
    from AnarchyBots.async_client import AsyncAnarchyClient

    return AsyncAnarchyClient(token=token, config=config, hooks=list(hooks))


@dataclass(slots=True)
class CliContext:
    """Everything a command needs from its environment; injectable so tests never touch the real world."""

    stdout: TextIO
    stderr: TextIO
    stdin: TextIO
    environ: Mapping[str, str]
    client_factory: ClientFactory
    prompt_secret: Callable[[str], str]
    confirm: Callable[[str], bool]
    utcnow: Callable[[], datetime]
    async_client_factory: AsyncClientFactory = default_async_client_factory


def make_context(
    *,
    stdout: TextIO | None,
    stderr: TextIO | None,
    stdin: TextIO | None,
    environ: Mapping[str, str] | None,
    client_factory: ClientFactory | None,
    prompt_secret: Callable[[str], str] | None,
    confirm: Callable[[str], bool] | None,
    now: Callable[[], datetime] | None,
    async_client_factory: AsyncClientFactory | None = None,
) -> CliContext:
    """Assemble a :class:`CliContext`, defaulting to the real process streams / environment."""
    out = stdout if stdout is not None else sys.stdout
    err = stderr if stderr is not None else sys.stderr
    inp = stdin if stdin is not None else sys.stdin

    def _prompt(prompt: str) -> str:
        return getpass.getpass(prompt, stream=err)

    def _confirm(question: str) -> bool:
        err.write(f"{question} [y/N]: ")
        err.flush()
        answer = inp.readline().strip().lower()
        return answer in {"y", "yes"}

    return CliContext(
        stdout=out,
        stderr=err,
        stdin=inp,
        environ=environ if environ is not None else os.environ,
        client_factory=client_factory or default_client_factory,
        prompt_secret=prompt_secret or _prompt,
        confirm=confirm or _confirm,
        utcnow=now or utcnow,
        async_client_factory=async_client_factory or default_async_client_factory,
    )


# --------------------------------------------------------------------------- credentials


def resolve_token(args: Any, ctx: CliContext) -> SecretToken:
    """Get the bot token from the environment or a hidden prompt (never from argv).

    Raises:
        CliUsageError: no token available, or ``--prompt-token`` without an interactive terminal.
        ConfigurationError: the token is syntactically unusable (message never contains it).
    """
    from AnarchyBots.auth import validate_token

    name: str = args.token_env
    if not _ENV_NAME_RE.fullmatch(name):
        raise CliUsageError("--token-env must be the NAME of an environment variable")
    if args.prompt_token:
        if not is_tty(ctx.stdin):
            raise CliUsageError(
                "--prompt-token needs an interactive terminal (stdin is not a TTY); "
                f"set the {name} environment variable instead"
            )
        raw = ctx.prompt_secret("Bot token (input hidden): ")
    else:
        raw = ctx.environ.get(name, "")
        if not raw.strip():
            raise CliUsageError(
                f"no bot token: set the {name} environment variable (or use --prompt-token on a "
                "terminal). The token is never accepted as a command-line argument."
            )
    return validate_token(raw.strip())


def resolve_secret(ctx: CliContext, *, env_name: str, label: str, prompt: bool) -> str | None:
    """Read a secret from the environment (or a hidden prompt); ``None`` if it is not available.

    Unlike :func:`resolve_token` this never raises for a missing value, so a command can collect every
    missing secret and explain them all at once.

    Raises:
        CliUsageError: ``env_name`` is not a plausible environment variable name.
    """
    if not _ENV_NAME_RE.fullmatch(env_name):
        raise CliUsageError(
            "an option that names an environment variable must be given the NAME only"
        )
    value = ctx.environ.get(env_name, "").strip()
    if value:
        return value
    if prompt and is_tty(ctx.stdin):
        return ctx.prompt_secret(f"{label} (input hidden): ").strip() or None
    return None


# --------------------------------------------------------------------------- configuration


def load_config_file(path: Path) -> dict[str, Any]:
    """Read a ``.toml`` or ``.json`` file holding :class:`~AnarchyBots.config.ClientConfig` fields.

    Raises:
        CliUsageError: unsupported file extension.
        ConfigurationError: unreadable, too large, not valid UTF-8 / TOML / JSON, or not a table.
    """
    suffix = path.suffix.lower()
    if suffix not in {".toml", ".json"}:
        raise CliUsageError(
            f"unsupported config file type {suffix or '(none)'!r}: use a .toml or .json file"
        )
    try:
        with path.open("rb") as handle:
            data = handle.read(MAX_CONFIG_BYTES + 1)
    except OSError as exc:
        raise ConfigurationError(
            f"cannot read config file {path.name!r}: {exc.strerror or type(exc).__name__}"
        ) from None
    if len(data) > MAX_CONFIG_BYTES:
        raise ConfigurationError("config file is larger than 1 MiB")
    try:
        text = data.decode("utf-8")
        parsed: Any = tomllib.loads(text) if suffix == ".toml" else json.loads(text)
    except UnicodeDecodeError:
        raise ConfigurationError("config file is not valid UTF-8") from None
    except tomllib.TOMLDecodeError as exc:
        raise ConfigurationError(f"invalid TOML in config file: {exc}") from None
    except json.JSONDecodeError as exc:
        raise ConfigurationError(
            f"invalid JSON in config file: {exc.msg} (line {exc.lineno}, column {exc.colno})"
        ) from None
    except RecursionError:
        raise ConfigurationError("config file is nested too deeply") from None
    if not isinstance(parsed, dict):
        raise ConfigurationError("config file must contain a table/object at the top level")
    return dict(parsed)  # pyright: ignore[reportUnknownArgumentType]


def _section(raw: dict[str, Any], name: str) -> dict[str, Any]:
    value = raw.get(name)
    if value is None:
        return {}
    if not isinstance(value, dict):
        raise ConfigurationError(f"config section {name!r} must be a table/object")
    return dict(value)  # pyright: ignore[reportUnknownArgumentType]


def build_config(args: Any, *, long_poll_wait: int = 0) -> ClientConfig:
    """Build the :class:`ClientConfig`: optional ``--config`` file, then the command-line flags.

    Network policy: ``--base-url`` needs ``--admin-approved-network``; plain ``http://`` additionally
    needs ``--allow-insecure-http``. The file's own ``network.admin_approved`` is ignored: only the
    flag can grant it.

    Raises:
        CliUsageError: unsafe/inconsistent flags.
        ConfigurationError: invalid configuration (messages never echo values).
    """
    from AnarchyBots.config import ClientConfig

    raw: dict[str, Any] = load_config_file(Path(args.config)) if args.config else {}
    network = _section(raw, "network")
    http = _section(raw, "http")
    network["admin_approved"] = bool(args.admin_approved_network)

    if args.base_url is not None:
        if not args.admin_approved_network:
            raise CliUsageError(
                "--base-url would send your bot token to a different server; it is only accepted "
                "together with --admin-approved-network (you are the administrator and intend it)"
            )
        http["base_url"] = args.base_url
        network["allow_custom_base_url"] = True
        network["allow_insecure_http"] = bool(args.allow_insecure_http)
    elif args.allow_insecure_http:
        raise CliUsageError("--allow-insecure-http only applies together with --base-url")
    if args.timeout is not None:
        http["total_timeout"] = args.timeout
    raw["http"] = http
    raw["network"] = network

    try:
        config = ClientConfig(**raw)
    except ConfigurationError as exc:
        if "admin_approved" in str(exc):
            raise ConfigurationError(
                f"{exc}. If you are the administrator and intend this network setting, "
                "pass --admin-approved-network."
            ) from None
        raise
    if long_poll_wait:
        needed = long_poll_wait + config.http.long_poll_margin + 5.0
        total = config.http.total_timeout
        if total is not None and total < needed:
            config = config.model_copy(
                update={"http": config.http.model_copy(update={"total_timeout": needed})}
            )
    return config
