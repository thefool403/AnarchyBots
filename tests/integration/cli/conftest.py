"""Fixtures: the real CLI ``main()`` driven against the in-process ``FakeAnarchyServer``.

No network, no real environment, no real terminal: streams, environment, prompts and the client
factory are all injected.
"""

from __future__ import annotations

import io
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

import pytest

from AnarchyBots import AnarchyClient
from AnarchyBots.cli import main
from AnarchyBots.testing import FakeAnarchyServer, FakeClock

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping, Sequence

    from AnarchyBots.auth import SecretToken
    from AnarchyBots.config import ClientConfig
    from AnarchyBots.testing import FakeBot, FakeThread, FakeUser


class TtyIO(io.StringIO):
    """A StringIO that claims to be a terminal."""

    def isatty(self) -> bool:
        return True


@dataclass(frozen=True)
class CliResult:
    code: int
    out: str
    err: str

    @property
    def both(self) -> str:
        return self.out + self.err


@dataclass
class World:
    server: FakeAnarchyServer
    bot: FakeBot
    thread: FakeThread
    user: FakeUser

    def factory(
        self, *, transport: Any = None, no_retry: bool = True
    ) -> Callable[[SecretToken, ClientConfig, Sequence[object]], AnarchyClient]:
        def build(
            token: SecretToken, config: ClientConfig, hooks: Sequence[object]
        ) -> AnarchyClient:
            if no_retry:  # error-path tests must not sleep on Retry-After
                config = config.model_copy(
                    update={"retry": config.retry.model_copy(update={"max_attempts": 1})}
                )
            return AnarchyClient(
                token=token,
                config=config,
                hooks=list(hooks),
                httpx_transport=transport or self.server.sync_transport(),
            )

        return build

    def run(
        self,
        *argv: str,
        env: Mapping[str, str] | None = None,
        stdin: str = "",
        tty: bool = False,
        stdout_tty: bool = False,
        confirm: Callable[[str], bool] | None = None,
        prompt_secret: Callable[[str], str] | None = None,
        factory: Any = None,
    ) -> CliResult:
        out = TtyIO() if stdout_tty else io.StringIO()
        err = io.StringIO()
        stdin_stream: io.StringIO = TtyIO(stdin) if tty else io.StringIO(stdin)
        environ = {"ANARCHY_BOT_TOKEN": self.bot.token} if env is None else dict(env)
        code = main(
            list(argv),
            client_factory=factory or self.factory(),
            stdout=out,
            stderr=err,
            stdin=stdin_stream,
            environ=environ,
            confirm=confirm,
            prompt_secret=prompt_secret,
        )
        return CliResult(code, out.getvalue(), err.getvalue())


@pytest.fixture
def world() -> World:
    server = FakeAnarchyServer(seed=7, clock=FakeClock(), long_poll_scale=0.01)
    bot = server.create_bot(name="DJ")
    thread = server.add_thread(title="General")
    server.add_bot_to_thread(bot, thread)
    user = server.create_user("Ana", role=101, level=7)
    return World(server, bot, thread, user)
