"""The ``argparse`` parser of the ``anarchy-bot`` CLI.

Design notes:

* **No option can carry a secret.** There is deliberately no ``--token`` / ``--secret`` option; the
  token comes from the environment or a hidden prompt (see :mod:`AnarchyBots.cli._context`).
* ``allow_abbrev=False`` everywhere (``--tok`` must not silently mean something else).
* argparse echoes unexpected arguments in its error messages; :class:`_Parser` never does (it reports
  *that* something was unrecognised, not *what*), and scrubs anything that looks like a token.
* Options shared by every command (``--json``, ``--config``, ...) are accepted before **or** after the
  sub-command (``anarchy-bot --json me`` == ``anarchy-bot me --json``).
"""

from __future__ import annotations

import argparse
import re
import sys
from typing import TYPE_CHECKING, Any, Final, NoReturn, TextIO

from AnarchyBots._updates import DISCORD_URL
from AnarchyBots._version import __version__
from AnarchyBots.utils.redact import redact_text

if TYPE_CHECKING:
    from collections.abc import Callable, Sequence

__all__ = ["COMMAND_NAMES", "DEFAULT_TOKEN_ENV", "build_parser", "parse_arguments", "version_text"]

COMMAND_NAMES: Final = (
    "doctor",
    "me",
    "threads",
    "events",
    "webhook-test",
    "webhook-failures",
    "validate-config",
    "capabilities",
    "serve",
    "update",
)
DEFAULT_TOKEN_ENV: Final = "ANARCHY_BOT_TOKEN"  # noqa: S105 - the NAME of an env var, not a secret
_EVENT_TYPE_RE: Final = re.compile(r"[a-z0-9._-]{1,64}")
_CURSOR_RE: Final = re.compile(r"[0-9]{1,20}")


def version_text() -> str:
    """The ``--version`` line."""
    return f"AnarchyBots {__version__} (unofficial SDK; targets Anarchy Bot API v1)"


class _Parser(argparse.ArgumentParser):
    """ArgumentParser writing to injected streams and never echoing user-supplied values."""

    def __init__(self, *args: Any, out: TextIO, err: TextIO, **kwargs: Any) -> None:
        kwargs.setdefault("allow_abbrev", False)
        if sys.version_info >= (
            3,
            14,
        ):  # no ANSI colour in help/usage (output may be a pipe or a test buffer)
            kwargs.setdefault("color", False)
        super().__init__(*args, **kwargs)
        self._out = out
        self._err = err

    def _print_message(self, message: str, file: Any = None) -> None:
        if not message:
            return
        stream = self._err if file is sys.stderr else self._out
        stream.write(redact_text(message))

    def error(self, message: str) -> NoReturn:
        if message.startswith("unrecognized arguments"):
            message = "unrecognized arguments (values hidden)"
        self.print_usage(sys.stderr)
        self.exit(2, f"{self.prog}: error: {redact_text(message)}\n")


def _bound_parser(out: TextIO, err: TextIO) -> type[_Parser]:
    """A ``_Parser`` subclass that already knows the output streams (for ``add_subparsers``)."""

    class _SubParser(_Parser):
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            super().__init__(*args, out=out, err=err, **kwargs)

    return _SubParser


def _bounded_int(low: int, high: int) -> Callable[[str], int]:
    def parse(text: str) -> int:
        try:
            value = int(text)
        except ValueError:
            raise argparse.ArgumentTypeError("expected an integer") from None
        if not low <= value <= high:
            raise argparse.ArgumentTypeError(f"must be between {low} and {high}")
        return value

    return parse


def _positive_float(text: str) -> float:
    try:
        value = float(text)
    except ValueError:
        raise argparse.ArgumentTypeError("expected a number") from None
    if not 0 < value <= 3600 or value != value:  # noqa: PLR0124 - NaN check
        raise argparse.ArgumentTypeError("must be a number of seconds between 0 and 3600")
    return value


def _cursor(text: str) -> str:
    if not _CURSOR_RE.fullmatch(text):
        raise argparse.ArgumentTypeError(
            "a cursor is a number such as 17 (use 0 for everything kept)"
        )
    return text


def _event_types(text: str) -> list[str]:
    items = [item.strip() for item in text.split(",") if item.strip()]
    if not items or len(items) > 20 or not all(_EVENT_TYPE_RE.fullmatch(i) for i in items):
        raise argparse.ArgumentTypeError(
            "expected a comma-separated list of event types such as message,interaction"
        )
    return items


def _common_options(out: TextIO, err: TextIO) -> _Parser:
    """Options shared by the main parser and every sub-command (defaults are SUPPRESSed so a value
    given before the sub-command is not overwritten by the sub-command's missing one)."""
    common = _Parser(add_help=False, allow_abbrev=False, out=out, err=err)
    group = common.add_argument_group("global options")
    sup = argparse.SUPPRESS
    group.add_argument(
        "--json", action="store_true", default=sup, help="machine-readable JSON output"
    )
    group.add_argument(
        "--no-color", action="store_true", default=sup, help="never use colour or rich tables"
    )
    group.add_argument(
        "--debug", action="store_true", default=sup, help="print a redacted traceback on errors"
    )
    group.add_argument(
        "--config", metavar="FILE", default=sup, help="TOML/JSON file with ClientConfig settings"
    )
    group.add_argument(
        "--timeout",
        type=_positive_float,
        metavar="SECONDS",
        default=sup,
        help="total time budget per API call, retries included",
    )
    group.add_argument(
        "--token-env",
        metavar="NAME",
        default=sup,
        help=f"environment variable holding the bot token (default {DEFAULT_TOKEN_ENV})",
    )
    group.add_argument(
        "--prompt-token",
        action="store_true",
        default=sup,
        help="ask for the token on a terminal (input hidden)",
    )
    group.add_argument(
        "--base-url",
        metavar="URL",
        default=sup,
        help="custom API origin; requires --admin-approved-network",
    )
    group.add_argument(
        "--admin-approved-network",
        action="store_true",
        default=sup,
        help="confirm that you, the administrator, approve custom network settings",
    )
    group.add_argument(
        "--allow-insecure-http",
        action="store_true",
        default=sup,
        help="allow plain http:// for --base-url (local mock servers only)",
    )
    return common


# Defaults of the shared options. Boolean flags are built with ``dict.fromkeys`` (not one literal
# ``"...token...": False`` entry per flag), which also keeps secret-name heuristics from misreading
# the ``--prompt-token`` flag default as a hard-coded password.
_BOOLEAN_FLAGS: Final = (
    "json",
    "no_color",
    "debug",
    "prompt_token",
    "admin_approved_network",
    "allow_insecure_http",
)
_DEFAULTS: Final[dict[str, Any]] = {
    **dict.fromkeys(_BOOLEAN_FLAGS, False),
    "config": None,
    "timeout": None,
    "token_env": DEFAULT_TOKEN_ENV,
    "base_url": None,
}


def parse_arguments(parser: argparse.ArgumentParser, argv: Sequence[str]) -> argparse.Namespace:
    """Parse ``argv`` and fill the defaults of the shared options that were not given.

    Raises:
        SystemExit: argparse usage errors / ``--version`` / ``--help`` (status already printed).
    """
    args = parser.parse_args(list(argv))
    for name, value in _DEFAULTS.items():
        if not hasattr(args, name):
            setattr(args, name, value)
    return args


def build_parser(out: TextIO, err: TextIO) -> argparse.ArgumentParser:
    """Build the parser writing help/usage to ``out`` and errors to ``err``."""
    common = _common_options(out, err)
    parser = _Parser(
        prog="anarchy-bot",
        parents=[common],
        out=out,
        err=err,
        description=(
            "Developer CLI for the Anarchy Bot API v1 (unofficial SDK). Read-only by default: "
            "it never sends chat messages. The token is read from the environment, never from arguments."
        ),
        epilog=(
            "Documentation: docs/cli.md. Upstream reference: https://api.anarchyapps.org/developers/bots. "
            f"Questions? Join our Discord: {DISCORD_URL}"
        ),
    )
    parser.add_argument("--version", action="version", version=version_text())
    # NOTE: no ``parser.set_defaults(...)`` here. ``parents=[common]`` shares the *same* Action objects
    # with every sub-parser, so set_defaults() would overwrite their SUPPRESS defaults and make a value
    # given before the sub-command (``--json me``) be reset by the sub-parser. See parse_arguments().
    subs = parser.add_subparsers(
        dest="command",
        metavar="COMMAND",
        parser_class=_bound_parser(out, err),
    )

    def add(name: str, help_text: str) -> argparse.ArgumentParser:
        return subs.add_parser(name, parents=[common], help=help_text, description=help_text)

    add("doctor", "offline checks, then ONE read-only GET /me; never sends or changes anything")
    add("me", "show the bot (GET /me): kind, events mode, prefix, chats, webhook health")
    add("threads", "list the chats the bot is in (from GET /me)")
    add("capabilities", "show what this bot may do (derived from GET /me)")

    events = add("events", "read events by polling (GET /events); exclusive with webhook mode")
    events.add_argument(
        "--after",
        type=_cursor,
        metavar="CURSOR",
        help="continue after this cursor; 0 = everything kept; omit = newest",
    )
    events.add_argument(
        "--types",
        type=_event_types,
        metavar="LIST",
        help="comma-separated event types, e.g. message,interaction",
    )
    events.add_argument(
        "--limit",
        type=_bounded_int(1, 100),
        metavar="N",
        help="events per page (1-100, default 50)",
    )
    events.add_argument(
        "--wait",
        type=_bounded_int(0, 25),
        metavar="SECONDS",
        help="long-poll seconds (0-25; default 0, or 25 with --follow)",
    )
    events.add_argument(
        "--follow", action="store_true", help="keep polling until Ctrl-C (JSON Lines with --json)"
    )
    events.add_argument(
        "--count",
        type=_bounded_int(1, 1_000_000),
        metavar="N",
        help="with --follow: stop after N events",
    )
    events.add_argument(
        "--show-content",
        action="store_true",
        help="show chat text and nicknames (hidden by default)",
    )

    test = add("webhook-test", "send a ping (POST /events/test) and report how the delivery went")
    test.add_argument(
        "--yes", action="store_true", help="confirm the external effect without asking"
    )

    failures = add(
        "webhook-failures", "list webhook deliveries that failed in the last 24 h (read-only)"
    )
    failures.add_argument(
        "--limit", type=_bounded_int(1, 50), metavar="N", help="failures to show (1-50, default 20)"
    )

    serve = add(
        "serve",
        "run the webhook on THIS device with a live console; --tunnel ngrok gives it a public URL (no VPS)",
    )
    serve.add_argument(
        "--tunnel",
        choices=("ngrok", "none"),
        help="ngrok = public https URL through ngrok; none = you provide your own public URL "
        "(asked on a terminal when omitted)",
    )
    serve.add_argument(
        "--port",
        type=_bounded_int(1, 65535),
        default=8080,
        metavar="N",
        help="local port (default 8080)",
    )
    serve.add_argument(
        "--host",
        default="127.0.0.1",
        help="local address (default 127.0.0.1; keep it with a tunnel)",
    )
    serve.add_argument(
        "--path", default="/hook", metavar="PATH", help="URL path of the endpoint (default /hook)"
    )
    serve.add_argument(
        "--webhook-secret-env",
        metavar="NAME",
        default="ANARCHY_WEBHOOK_SECRET",
        help="environment variable holding the webhook secret (default ANARCHY_WEBHOOK_SECRET)",
    )
    serve.add_argument(
        "--ngrok-token-env",
        metavar="NAME",
        default="NGROK_AUTHTOKEN",
        help="environment variable holding your ngrok authtoken (default NGROK_AUTHTOKEN)",
    )
    serve.add_argument(
        "--prompt-secrets",
        action="store_true",
        help="ask (hidden) for any missing secret on a terminal instead of reading the environment",
    )
    serve.add_argument(
        "--ngrok-domain",
        metavar="HOST",
        help="your ngrok domain, so the URL is the same on every run",
    )
    serve.add_argument(
        "--ngrok-region", choices=("us", "eu", "ap", "au", "sa", "jp", "in"), help="ngrok region"
    )
    serve.add_argument(
        "--ngrok-bin", metavar="PATH", help="use this ngrok program instead of downloading one"
    )
    serve.add_argument(
        "--logs",
        default="webhook,events,api",
        metavar="LIST",
        help="logs shown at start: any of webhook,events,api, or none (change live with `logs` commands)",
    )
    serve.add_argument(
        "--show-content",
        action="store_true",
        help="show chat text of events in the log (hidden by default)",
    )
    serve.add_argument(
        "--auto-update",
        action="store_true",
        help="install small bug-fix releases (for example 0.3.0 to 0.3.1) on start, then restart",
    )

    update = add("update", "check PyPI for a newer version and install it")
    update.add_argument("--check", action="store_true", help="only report; do not install")
    update.add_argument("--yes", action="store_true", help="install without asking")

    validate = add(
        "validate-config",
        "validate a TOML/JSON configuration file offline (exit 0 ok, 1 invalid, 2 usage)",
    )
    validate.add_argument(
        "file", nargs="?", metavar="FILE", help="configuration file (same as --config)"
    )
    return parser
