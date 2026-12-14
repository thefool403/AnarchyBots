"""``main()``: exit statuses, Ctrl-C handling, stream warnings and failure containment."""

from __future__ import annotations

import io
from typing import TYPE_CHECKING, Any

from AnarchyBot.cli import main
from AnarchyBot.events.poller import MissedEvents, PollerError
from AnarchyBot.exceptions import NetworkError

if TYPE_CHECKING:
    import pytest

TOKEN = "anb_test_stubstubstubstub"
ENV = {"ANARCHY_BOT_TOKEN": TOKEN}


class StubEvents:
    def __init__(self, stream: Any) -> None:
        self._stream = stream

    def stream(self, **kwargs: Any) -> Any:
        return self._stream(**kwargs)


class StubClient:
    """Just enough client for the commands under test; ``on_me`` supplies ``me()``'s behaviour."""

    def __init__(self, *, stream: Any = None, on_me: Any = None) -> None:
        self.events = StubEvents(stream)
        self._on_me = on_me
        self.closed = False

    def __enter__(self) -> StubClient:
        return self

    def __exit__(self, *_exc: object) -> None:
        self.closed = True

    def me(self) -> Any:
        if self._on_me is None:
            raise AssertionError("not expected")
        return self._on_me()


def run(client: StubClient, *argv: str) -> tuple[int, str, str]:
    out, err = io.StringIO(), io.StringIO()
    code = main(
        list(argv),
        client_factory=lambda *_a: client,  # type: ignore[arg-type,return-value]
        stdout=out,
        stderr=err,
        stdin=io.StringIO(),
        environ=ENV,
    )
    return code, out.getvalue(), err.getvalue()


class TestInterrupts:
    def test_ctrl_c_in_a_normal_command_exits_130(self) -> None:
        def interrupted() -> Any:
            raise KeyboardInterrupt

        client = StubClient(on_me=interrupted)
        code, _, err = run(client, "me")
        assert code == 130
        assert "interrupted" in err
        assert "Traceback" not in err
        assert client.closed

    def test_ctrl_c_in_follow_is_a_clean_stop_and_closes_the_stream(self) -> None:
        closed: list[bool] = []

        class Stream:
            def __iter__(self) -> Stream:
                return self

            def __next__(self) -> Any:
                raise KeyboardInterrupt

            def close(self) -> None:
                closed.append(True)

        client = StubClient(stream=lambda **_kw: Stream())
        code, out, err = run(client, "events", "--follow")
        assert code == 0
        assert out == ""
        assert "stopped (Ctrl-C)" in err
        assert closed == [True]
        assert client.closed

    def test_streams_without_close_are_tolerated(self) -> None:
        client = StubClient(stream=lambda **_kw: iter(()))
        assert run(client, "events", "--follow")[0] == 0


class TestStreamWarnings:
    def test_poll_errors_and_missed_events_are_reported_on_stderr(self) -> None:
        def stream(**kwargs: Any) -> Any:
            kwargs["on_error"](PollerError(NetworkError("down"), "retry", delay=4.0))
            kwargs["on_error"](PollerError(NetworkError("down"), "terminal"))
            kwargs["on_missed"](MissedEvents(None, "9", 0))
            return iter(())

        code, out, err = run(StubClient(stream=stream), "events", "--follow")
        assert code == 0
        assert out == ""
        assert "poll failed" in err
        assert "retrying in 4 s" in err
        assert "missed=true" in err
        assert "cursor 9" in err

    def test_the_stream_is_asked_not_to_persist_a_cursor(self) -> None:
        seen: dict[str, Any] = {}

        def stream(**kwargs: Any) -> Any:
            seen.update(kwargs)
            return iter(())

        run(
            StubClient(stream=stream),
            "events",
            "--follow",
            "--after",
            "5",
            "--types",
            "message",
            "--limit",
            "7",
        )
        assert seen["persist_cursor"] is False
        assert seen["after"] == "5"
        assert seen["types"] == ["message"]
        assert seen["limit"] == 7
        assert seen["wait"] == 25


class TestFailureContainment:
    def test_an_sdk_error_is_reported_without_a_traceback(self) -> None:
        def boom() -> Any:
            raise NetworkError("connection refused")

        code, out, err = run(StubClient(on_me=boom), "me")
        assert code == 1
        assert out == ""
        assert err.startswith("error: could not reach the API")
        assert "Traceback" not in err

    def test_an_unexpected_exception_is_contained(self) -> None:
        def boom() -> Any:
            raise ZeroDivisionError("oops")

        code, _, err = run(StubClient(on_me=boom), "me")
        assert code == 1
        assert "unexpected ZeroDivisionError" in err
        assert "Traceback" not in err
        assert "--debug" in err

    def test_debug_prints_the_traceback_on_stderr_only(self) -> None:
        def boom() -> Any:
            raise ZeroDivisionError("oops")

        code, out, err = run(StubClient(on_me=boom), "me", "--debug")
        assert code == 1
        assert out == ""
        assert "Traceback" in err
        assert "ZeroDivisionError" in err

    def test_json_errors_go_to_stderr_as_json(self) -> None:
        def boom() -> Any:
            raise NetworkError("x")

        code, out, err = run(StubClient(on_me=boom), "me", "--json")
        assert code == 1
        assert out == ""
        assert '"type":"NetworkError"' in err.replace(" ", "")


class TestDefaultStreams:
    def test_main_without_injected_streams_uses_the_process_streams(
        self, capsys: pytest.CaptureFixture[str]
    ) -> None:
        assert main(["--version"]) == 0
        captured = capsys.readouterr()
        assert "anarchy-bot-sdk" in captured.out
        assert captured.err == ""

    def test_usage_errors_use_stderr(self, capsys: pytest.CaptureFixture[str]) -> None:
        assert main(["bogus-command"]) == 2
        captured = capsys.readouterr()
        assert captured.out == ""
        assert "invalid choice" in captured.err

    def test_argv_defaults_to_sys_argv(
        self, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        monkeypatch.setattr("sys.argv", ["anarchy-bot", "--version"])
        assert main() == 0
        assert "anarchy-bot-sdk" in capsys.readouterr().out
