"""Entry point of the ``anarchy-bot`` developer CLI: :func:`main`.

``main`` is a plain function of its inputs (arguments, streams, environment, a client factory), so the
whole CLI is testable without touching the real process, terminal, environment or network:

>>> main(["--version"], stdout=out)          # doctest: +SKIP
0

Exit status: ``0`` success, ``1`` failure (API/network/config problem, failed diagnostic), ``2``
usage error (bad arguments, missing token, unsafe flag combination), ``130`` interrupted (Ctrl-C;
``events --follow`` treats Ctrl-C as its normal end and returns ``0``).
"""

from __future__ import annotations

import contextlib
import sys
import traceback
from typing import TYPE_CHECKING, Any, TextIO

from AnarchyBots import _updates as updates
from AnarchyBots.cli._context import CliUsageError, find_forbidden_flag, is_tty, make_context
from AnarchyBots.cli._errors import describe_error
from AnarchyBots.cli._output import Printer
from AnarchyBots.cli._parser import build_parser, parse_arguments
from AnarchyBots.exceptions import AnarchyError
from AnarchyBots.utils.redact import redact_text

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping, Sequence
    from datetime import datetime

    from AnarchyBots.cli._context import AsyncClientFactory, CliContext, ClientFactory

__all__ = ["main"]


def _exit_status(code: object) -> int:
    if code is None:
        return 0
    return code if isinstance(code, int) else 1


def _report_error(out: Printer, exc: BaseException, *, debug: bool) -> None:
    report = describe_error(exc)
    if out.json_mode:
        out.err(out.dumps(report.as_dict(), compact=True))
    else:
        out.err(f"error: {report.summary}")
        if report.hint:
            out.err(f"hint: {report.hint}")
    if debug:
        out.err("".join(traceback.format_exception(exc)))
    elif not isinstance(exc, AnarchyError) and not out.json_mode:
        out.err(
            "hint: this looks like a bug; re-run with --debug and report it (secrets are redacted)."
        )


def main(
    argv: Sequence[str] | None = None,
    *,
    client_factory: ClientFactory | None = None,
    stdout: TextIO | None = None,
    stderr: TextIO | None = None,
    stdin: TextIO | None = None,
    environ: Mapping[str, str] | None = None,
    prompt_secret: Callable[[str], str] | None = None,
    confirm: Callable[[str], bool] | None = None,
    now: Callable[[], datetime] | None = None,
    async_client_factory: AsyncClientFactory | None = None,
) -> int:
    """Run the CLI and return the exit status.

    Args:
        argv: Arguments without the program name (default: ``sys.argv[1:]``).
        client_factory: ``(token, config, hooks) -> AnarchyClient``; tests inject a client bound to a
            ``FakeAnarchyServer``. The default builds a real client.
        stdout / stderr / stdin: Streams (default: the process streams).
        environ: Environment used to find the token (default: ``os.environ``).
        prompt_secret: Hidden prompt used by ``--prompt-token`` (default: ``getpass``).
        confirm: Yes/no prompt used by commands with an external effect (default: reads stdin).
        now: Clock for the ``doctor`` checks.
        async_client_factory: ``(token, config, hooks) -> AsyncAnarchyClient`` used by ``serve``
            (tests inject a client bound to a ``FakeAnarchyServer``).
    """
    ctx = make_context(
        stdout=stdout,
        stderr=stderr,
        stdin=stdin,
        environ=environ,
        client_factory=client_factory,
        prompt_secret=prompt_secret,
        confirm=confirm,
        now=now,
        async_client_factory=async_client_factory,
    )
    args_list = list(sys.argv[1:] if argv is None else argv)

    # A secret on the command line is a mistake we refuse to even parse (argparse would echo it).
    forbidden = find_forbidden_flag(args_list)
    if forbidden is not None:
        ctx.stderr.write(
            f"error: {forbidden} is not accepted: secrets must never be passed as command-line "
            "arguments (they leak into shell history and process lists). Set the ANARCHY_BOT_TOKEN "
            "environment variable (or pick another name with --token-env), or use --prompt-token "
            "on a terminal. For `serve` the same goes for ANARCHY_WEBHOOK_SECRET and NGROK_AUTHTOKEN "
            "(or use --prompt-secrets).\n"
        )
        return 2

    parser = build_parser(ctx.stdout, ctx.stderr)
    try:
        args: Any = parse_arguments(parser, args_list)
    except SystemExit as exc:
        return _exit_status(exc.code)

    if args.command is None:
        parser.print_help(sys.stderr)
        return 2

    args.original_argv = args_list
    status = _dispatch(args, ctx)
    with contextlib.suppress(Exception):  # the footer must never change the result
        _footer(args, ctx)
    return status


def _footer(args: Any, ctx: CliContext) -> None:
    """On a terminal, end the run with the Discord link and any update notice."""
    if args.json or args.command in {"update", "serve"} or not is_tty(ctx.stderr):
        return
    lines = [f"Questions or ideas? Join our Discord: {updates.community_link(ctx.environ)}"]
    notice = updates.update_notice(updates.latest_release(ctx.environ))
    if notice:
        lines.append(notice)
    ctx.stderr.write("\n".join(lines) + "\n")


def _dispatch(args: Any, ctx: CliContext) -> int:
    """Run the selected command, mapping every failure to an exit status and a redacted message."""
    out = Printer(
        ctx.stdout,
        ctx.stderr,
        json_mode=args.json,
        color=not args.no_color and "NO_COLOR" not in ctx.environ,
    )
    from AnarchyBots.cli._commands import COMMANDS  # lazy: keeps `--version`/`--help` instant

    try:
        return COMMANDS[args.command](args, ctx, out)
    except KeyboardInterrupt:
        out.err("interrupted")
        return 130
    except CliUsageError as exc:
        out.err(f"error: {redact_text(str(exc))}")
        out.err("Try `anarchy-bot --help`.")
        return 2
    except Exception as exc:  # last line of defence: never show a raw traceback by default
        _report_error(out, exc, debug=args.debug)
        return 1
