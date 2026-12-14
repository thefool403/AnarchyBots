"""Graceful shutdown: SIGTERM / SIGINT stop polling, let in-flight handlers finish, cancel workers, close clients.

A production bot gets SIGTERM from Docker / systemd / Kubernetes. This example shows the whole sequence:

1. install signal handlers (``loop.add_signal_handler`` on POSIX; a Windows-safe ``signal.signal`` fallback
   that hops into the loop with ``call_soon_threadsafe``),
2. stop *polling* first (``await bot.stop_polling(timeout=..., drain=True)``): no new events are taken, the
   handlers already running are allowed to finish, and the cursor of what was fully processed is stored,
3. cancel your own background tasks and await them (nothing is left running),
4. close the client (``async with`` / ``aclose()``): the HTTP pool is released.

``--demo`` makes the process signal itself (SIGTERM on POSIX, SIGINT on Windows) while a slow handler is still
running, then prints what happened. The handler's own work is NOT lost: it completes during the drain.

Run (zero setup, no network):      python examples/graceful_shutdown.py --demo
Run against the real API:          ANARCHY_BOT_TOKEN=anb_... python examples/graceful_shutdown.py
    Polls the bot's events and posts NOTHING; press Ctrl-C (or send SIGTERM) to see the shutdown sequence.
    Use a bot without a webhook. The default in-memory storage forgets the cursor on exit: for restart
    recovery configure ``StorageConfig(backend="sqlite", sqlite_path="cursor.db")`` (see docs/events.md).

Dependencies: the core package only.
"""

from __future__ import annotations

import asyncio
import contextlib
import signal
import sys
from collections.abc import Callable, Sequence

from _demo_support import main_guard, open_async, parse_demo_args

from AnarchyBots import AsyncAnarchyClient
from AnarchyBots.events import MessageEvent


def install_signal_handlers(
    loop: asyncio.AbstractEventLoop, stop: asyncio.Event
) -> tuple[Callable[[], None], signal.Signals]:
    """Make SIGINT/SIGTERM set ``stop``. Returns ``(restore, signal_to_self_send)``.

    POSIX: ``loop.add_signal_handler`` (the loop is woken safely). Windows: asyncio does not implement
    ``add_signal_handler``, so use ``signal.signal`` and cross into the loop thread-safely. SIGTERM is not
    delivered by Windows service managers the way it is on POSIX; Ctrl-C (SIGINT) and Ctrl-Break are.
    """
    received: list[str] = []

    def request_stop(name: str) -> None:
        received.append(name)
        stop.set()

    if sys.platform != "win32":
        signals = (signal.SIGINT, signal.SIGTERM)
        for sig in signals:
            loop.add_signal_handler(sig, request_stop, sig.name)

        def restore_posix() -> None:
            for sig in signals:
                loop.remove_signal_handler(sig)

        return restore_posix, signal.SIGTERM

    previous: dict[int, object] = {}
    windows_signals = [signal.SIGINT, getattr(signal, "SIGBREAK", signal.SIGINT)]
    for sig in windows_signals:
        previous[sig] = signal.signal(
            sig,
            lambda signum, _frame: loop.call_soon_threadsafe(
                request_stop, signal.Signals(signum).name
            ),
        )

    def restore_windows() -> None:
        for sig, handler in previous.items():
            signal.signal(sig, handler)  # type: ignore[arg-type]

    return restore_windows, signal.SIGINT


async def main(argv: Sequence[str] | None = None) -> int:
    args = parse_demo_args(__doc__, argv=argv)
    async with open_async(
        args, will="poll events and shut down cleanly on SIGINT/SIGTERM", needs_thread=False
    ) as session:
        bot: AsyncAnarchyClient = session.bot
        stop = asyncio.Event()
        loop = asyncio.get_running_loop()
        restore, self_signal = install_signal_handlers(loop, stop)

        started = asyncio.Event()
        completed: list[str] = []

        @bot.on("message")
        async def slow_handler(event: MessageEvent) -> None:
            started.set()
            await asyncio.sleep(0.5)  # pretend to do real work (a database write, an HTTP call ...)
            completed.append(event.message.content)

        # An example of YOUR OWN background task: it must be cancelled and awaited on shutdown.
        async def heartbeat() -> None:
            while True:  # noqa: ASYNC110 - a periodic task, not a wait for a condition
                await asyncio.sleep(0.1)

        background = asyncio.create_task(heartbeat(), name="heartbeat")
        try:
            demo = session.demo
            if demo is not None:
                demo.say("!slow job")
            # demo: replay what the scripted chat queued (see polling_echo_bot.py); real: continue from the cursor
            await bot.start_polling(after="0" if demo is not None else None)
            if demo is not None:
                await asyncio.wait_for(started.wait(), timeout=args.seconds + 5)
                print(f"handler is running; sending myself {self_signal.name} ...")
                signal.raise_signal(self_signal)
            await stop.wait()
            print("signal received: shutting down")

            await bot.stop_polling(
                timeout=10, drain=True
            )  # 2. stop taking events, let handlers finish
            print(f"in-flight handlers completed: {completed}")
        finally:
            background.cancel()  # 3. your own tasks
            with contextlib.suppress(asyncio.CancelledError):
                await background
            restore()
        print(f"background task cancelled: {background.cancelled()}")
    # 4. leaving `async with` closed the client
    print("clean exit")
    return 0


if __name__ == "__main__":
    main_guard(main, sys.argv[1:])
