"""Built-in middleware: description, logging, timing, metrics, policy (fail closed), errors."""

from __future__ import annotations

import asyncio
import logging
from types import SimpleNamespace
from typing import Any

import pytest

from AnarchyBots.events import parse_event
from AnarchyBots.middleware import (
    ErrorMiddleware,
    LoggingMiddleware,
    MetricsMiddleware,
    MiddlewareStack,
    PolicyDecision,
    PolicyDeniedError,
    PolicyMiddleware,
    SubjectInfo,
    Suppress,
    TimingMiddleware,
    describe_subject,
)
from AnarchyBots.observability import InMemoryMetrics
from AnarchyBots.observability.metrics import EVENT_DURATION, EVENTS_PROCESSED, HANDLER_FAILURES
from AnarchyBots.testing.clock import FakeClock
from AnarchyBots.transport.spec import RequestSpec

BOT_ID = "6f1c2b9e-3d4a-4e5f-8a7b-1c2d3e4f5a6b"


def message_event(content: str = "!play lofi private text") -> Any:
    return parse_event(
        {
            "type": "message",
            "threadId": "48213",
            "message": {
                "messageId": "90210",
                "content": content,
                "author": {
                    "uid": "0a1b2c3d-4e5f-4a6b-8c7d-9e0f1a2b3c4d",
                    "nickname": "Ana",
                    "role": 101,
                },
            },
            "eventId": "7c8d9e0f-1a2b-4c3d-8e4f-000000000001",
            "eventTime": "2026-11-11T12:00:00.000Z",
            "botId": BOT_ID,
        }
    )


def request_spec() -> RequestSpec:
    return RequestSpec(
        method="GET", endpoint="GET /threads/:threadId", path="/threads/48213", thread_id="48213"
    )


def command_ctx() -> Any:
    return SimpleNamespace(command_name="mod warn", event=message_event())


def interaction_ctx() -> Any:
    return SimpleNamespace(route="vote-*", event=SimpleNamespace(type="interaction"))


async def ok(subject: Any) -> str:
    return "done"


async def boom(subject: Any) -> str:
    raise RuntimeError("private chat text in error")


class TestDescribe:
    def test_request(self) -> None:
        assert describe_subject(request_spec()) == SubjectInfo("request", "GET /threads/:threadId")

    def test_event(self) -> None:
        assert describe_subject(message_event()) == SubjectInfo("event", "message", "message")

    def test_command_and_interaction(self) -> None:
        assert describe_subject(command_ctx()) == SubjectInfo("command", "mod warn", "message")
        assert describe_subject(interaction_ctx()) == SubjectInfo(
            "interaction", "vote-*", "interaction"
        )

    def test_unknown_objects_use_the_type_name_only(self) -> None:
        class Weird:
            secret = "hunter2"

        info = describe_subject(Weird())
        assert info == SubjectInfo("Weird", "Weird")
        assert "hunter2" not in repr(info)

    def test_never_includes_content(self) -> None:
        text = repr(describe_subject(message_event("super secret chat message")))
        assert "secret" not in text


class TestLogging:
    async def test_logs_success_without_content(self, caplog: pytest.LogCaptureFixture) -> None:
        mw = LoggingMiddleware(clock=FakeClock())
        with caplog.at_level(logging.DEBUG, logger="AnarchyBots.middleware"):
            assert await MiddlewareStack([mw]).bind(ok)(message_event()) == "done"
        assert "event message ok in" in caplog.text
        assert "private text" not in caplog.text

    async def test_failure_logs_only_the_type(self, caplog: pytest.LogCaptureFixture) -> None:
        mw = LoggingMiddleware()
        with caplog.at_level(logging.DEBUG, logger="AnarchyBots.middleware"):
            with pytest.raises(RuntimeError):
                await MiddlewareStack([mw]).bind(boom)(command_ctx())
        assert "command mod warn failed" in caplog.text
        assert "RuntimeError" in caplog.text
        assert "private chat text" not in caplog.text

    async def test_message_only_when_asked(self, caplog: pytest.LogCaptureFixture) -> None:
        mw = LoggingMiddleware(include_error_message=True)
        with caplog.at_level(logging.DEBUG, logger="AnarchyBots.middleware"):
            with pytest.raises(RuntimeError):
                await MiddlewareStack([mw]).bind(boom)(command_ctx())
        assert "private chat text in error" in caplog.text

    async def test_cancellation_is_logged_and_propagated(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        async def cancelled(subject: Any) -> None:
            raise asyncio.CancelledError

        with caplog.at_level(logging.DEBUG, logger="AnarchyBots.middleware"):
            with pytest.raises(asyncio.CancelledError):
                await MiddlewareStack([LoggingMiddleware()]).bind(cancelled)(command_ctx())
        assert "cancelled" in caplog.text

    async def test_costs_nothing_when_logging_is_off(self) -> None:
        logger = logging.getLogger("AnarchyBots.test_off")
        logger.setLevel(logging.CRITICAL)
        mw = LoggingMiddleware(logger)
        assert await MiddlewareStack([mw]).bind(ok)(object()) == "done"

    async def test_custom_logger_and_levels(self, caplog: pytest.LogCaptureFixture) -> None:
        mw = LoggingMiddleware(logging.getLogger("my.app"), level=logging.INFO)
        with caplog.at_level(logging.INFO, logger="my.app"):
            await MiddlewareStack([mw]).bind(ok)(request_spec())
        assert any(r.name == "my.app" and r.levelno == logging.INFO for r in caplog.records)


class TestTiming:
    async def test_reports_duration_and_outcome(self) -> None:
        clock = FakeClock()
        reports: list[tuple[SubjectInfo, float, str]] = []

        async def slow(subject: Any) -> str:
            clock._now += 2.5
            return "done"

        mw = TimingMiddleware(
            lambda info, secs, outcome: reports.append((info, secs, outcome)), clock=clock
        )
        await MiddlewareStack([mw]).bind(slow)(request_spec())
        with pytest.raises(RuntimeError):
            await MiddlewareStack([mw]).bind(boom)(request_spec())
        assert [(r[1], r[2]) for r in reports] == [(2.5, "ok"), (0.0, "error")]
        assert reports[0][0].kind == "request"

    async def test_async_callback_and_failing_callback_are_isolated(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        seen: list[str] = []

        async def callback(info: SubjectInfo, secs: float, outcome: str) -> None:
            seen.append(outcome)

        await MiddlewareStack([TimingMiddleware(callback)]).bind(ok)(request_spec())
        assert seen == ["ok"]

        def broken(info: SubjectInfo, secs: float, outcome: str) -> None:
            raise RuntimeError("metrics backend down")

        with caplog.at_level(logging.WARNING, logger="AnarchyBots.middleware"):
            assert (
                await MiddlewareStack([TimingMiddleware(broken)]).bind(ok)(request_spec()) == "done"
            )
        assert "timing callback failed" in caplog.text

    async def test_cancellation_outcome(self) -> None:
        seen: list[str] = []

        async def cancelled(subject: Any) -> None:
            raise asyncio.CancelledError

        mw = TimingMiddleware(lambda i, s, o: seen.append(o))
        with pytest.raises(asyncio.CancelledError):
            await MiddlewareStack([mw]).bind(cancelled)(request_spec())
        assert seen == ["cancelled"]


class TestMetrics:
    async def test_records_events_with_bounded_labels(self) -> None:
        metrics = InMemoryMetrics()
        clock = FakeClock()

        async def slow(subject: Any) -> str:
            clock._now += 0.25
            return "done"

        mw = MetricsMiddleware(metrics, clock=clock)
        await MiddlewareStack([mw]).bind(slow)(message_event())
        assert metrics.counter(EVENTS_PROCESSED, ("message", "ok")) == 1
        assert metrics.series(EVENT_DURATION) == [("message",)]

    async def test_records_failures(self) -> None:
        metrics = InMemoryMetrics()
        with pytest.raises(RuntimeError):
            await MiddlewareStack([MetricsMiddleware(metrics)]).bind(boom)(message_event())
        assert metrics.counter(EVENTS_PROCESSED, ("message", "error")) == 1
        assert metrics.counter(HANDLER_FAILURES, ("message",)) == 1

    async def test_no_user_or_message_ids_become_labels(self) -> None:
        metrics = InMemoryMetrics()
        await MiddlewareStack([MetricsMiddleware(metrics)]).bind(ok)(message_event())
        for spec in (EVENTS_PROCESSED, EVENT_DURATION):
            for labels in metrics.series(spec):
                assert all("0a1b2c3d" not in label and "90210" not in label for label in labels)

    async def test_requests_are_left_to_the_transport_hooks(self) -> None:
        metrics = InMemoryMetrics()
        await MiddlewareStack([MetricsMiddleware(metrics)]).bind(ok)(request_spec())
        assert metrics.series_count == 0

    async def test_disabled_recorder_costs_nothing(self) -> None:
        from AnarchyBots.observability import NullMetrics

        assert (
            await MiddlewareStack([MetricsMiddleware(NullMetrics())]).bind(ok)(message_event())
            == "done"
        )

    async def test_unknown_event_types_are_bucketed(self) -> None:
        metrics = InMemoryMetrics()
        future = SimpleNamespace(command_name="x", event=SimpleNamespace(type="room.future-type"))
        await MiddlewareStack([MetricsMiddleware(metrics)]).bind(ok)(future)
        assert metrics.series(EVENTS_PROCESSED) == [("other", "ok")]

    async def test_cancellation_is_not_counted_as_a_failure(self) -> None:
        metrics = InMemoryMetrics()

        async def cancelled(subject: Any) -> None:
            raise asyncio.CancelledError

        with pytest.raises(asyncio.CancelledError):
            await MiddlewareStack([MetricsMiddleware(metrics)]).bind(cancelled)(message_event())
        assert metrics.series_count == 0


class TestPolicy:
    async def test_allow(self) -> None:
        mw = PolicyMiddleware(lambda s: True)
        assert await MiddlewareStack([mw]).bind(ok)(message_event()) == "done"

    async def test_deny_raises_with_reason(self) -> None:
        mw = PolicyMiddleware(lambda s: PolicyDecision.deny("tenant suspended"), name="tenant")
        with pytest.raises(PolicyDeniedError, match="tenant") as info:
            await MiddlewareStack([mw]).bind(ok)(message_event())
        assert info.value.reason == "tenant suspended"

    async def test_deny_skip_for_events(self) -> None:
        calls: list[int] = []

        async def terminal(subject: Any) -> str:
            calls.append(1)
            return "ran"

        mw = PolicyMiddleware(lambda s: False, deny="skip")
        assert await MiddlewareStack([mw]).bind(terminal)(message_event()) is None
        assert calls == []

    async def test_skip_never_applies_to_requests(self) -> None:
        mw = PolicyMiddleware(lambda s: False, deny="skip")
        with pytest.raises(PolicyDeniedError):
            await MiddlewareStack([mw]).bind(ok)(request_spec())

    async def test_async_predicate(self) -> None:
        async def predicate(subject: Any) -> bool:
            return describe_subject(subject).kind == "event"

        mw = PolicyMiddleware(predicate)
        assert await MiddlewareStack([mw]).bind(ok)(message_event()) == "done"
        with pytest.raises(PolicyDeniedError):
            await MiddlewareStack([mw]).bind(ok)(request_spec())

    @pytest.mark.parametrize("value", [False, None, 0, 1, "yes", [], object()])
    async def test_anything_but_a_clear_allow_denies(self, value: Any) -> None:
        mw = PolicyMiddleware(lambda s: value)
        with pytest.raises(PolicyDeniedError):
            await MiddlewareStack([mw]).bind(ok)(message_event())

    async def test_predicate_exception_denies_and_is_logged(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        def broken(subject: Any) -> bool:
            raise RuntimeError("tenant db unreachable")

        mw = PolicyMiddleware(broken)
        with caplog.at_level(logging.WARNING, logger="AnarchyBots.middleware"):
            with pytest.raises(PolicyDeniedError) as info:
                await MiddlewareStack([mw]).bind(ok)(message_event())
        assert info.value.reason == "policy check failed"
        assert "predicate raised; denying (fail closed)" in caplog.text

    async def test_cancellation_propagates(self) -> None:
        async def predicate(subject: Any) -> bool:
            raise asyncio.CancelledError

        with pytest.raises(asyncio.CancelledError):
            await MiddlewareStack([PolicyMiddleware(predicate)]).bind(ok)(message_event())

    def test_invalid_deny_mode(self) -> None:
        with pytest.raises(ValueError, match="deny"):
            PolicyMiddleware(lambda s: True, deny="ignore")  # type: ignore[arg-type]

    def test_decision_helpers(self) -> None:
        assert PolicyDecision.allow().allowed is True
        assert PolicyDecision.deny("x") == PolicyDecision(False, "x")


class TestErrorMiddleware:
    async def test_none_reraises_the_original(self) -> None:
        mw = ErrorMiddleware(lambda exc, subject: None)
        with pytest.raises(RuntimeError, match="private chat text"):
            await MiddlewareStack([mw]).bind(boom)(message_event())

    async def test_translation_is_chained(self) -> None:
        mw = ErrorMiddleware(lambda exc, subject: ValueError("translated"))
        with pytest.raises(ValueError, match="translated") as info:
            await MiddlewareStack([mw]).bind(boom)(message_event())
        assert isinstance(info.value.__cause__, RuntimeError)

    async def test_explicit_suppression_is_logged_with_its_reason(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        mw = ErrorMiddleware(
            lambda exc, subject: Suppress("known flaky handler", result="fallback")
        )
        with caplog.at_level(logging.WARNING, logger="AnarchyBots.middleware"):
            assert await MiddlewareStack([mw]).bind(boom)(message_event()) == "fallback"
        assert "suppressed RuntimeError" in caplog.text
        assert "known flaky handler" in caplog.text
        assert "private chat text" not in caplog.text

    async def test_async_handler(self) -> None:
        async def handler(exc: Exception, subject: Any) -> Suppress:
            return Suppress("async decision")

        assert await MiddlewareStack([ErrorMiddleware(handler)]).bind(boom)(message_event()) is None

    async def test_a_raising_handler_propagates_chained(self) -> None:
        def handler(exc: Exception, subject: Any) -> None:
            raise KeyError("handler bug")

        with pytest.raises(KeyError) as info:
            await MiddlewareStack([ErrorMiddleware(handler)]).bind(boom)(message_event())
        assert isinstance(info.value.__cause__, RuntimeError)

    async def test_bad_handler_return_is_a_type_error(self) -> None:
        with pytest.raises(TypeError, match="must return"):
            await MiddlewareStack([ErrorMiddleware(lambda e, s: "swallow")]).bind(boom)(
                message_event()
            )

    async def test_cancellation_and_base_exceptions_are_never_offered_to_the_handler(self) -> None:
        offered: list[BaseException] = []

        def handler(exc: Exception, subject: Any) -> Suppress:
            offered.append(exc)
            return Suppress("x")

        async def cancelled(subject: Any) -> None:
            raise asyncio.CancelledError

        async def interrupted(subject: Any) -> None:
            raise KeyboardInterrupt

        stack: MiddlewareStack[Any, Any] = MiddlewareStack([ErrorMiddleware(handler)])
        with pytest.raises(asyncio.CancelledError):
            await stack.bind(cancelled)(message_event())
        with pytest.raises(KeyboardInterrupt):
            await stack.bind(interrupted)(message_event())
        assert offered == []

    def test_suppress_needs_a_reason(self) -> None:
        with pytest.raises(ValueError, match="reason"):
            Suppress("")


class TestComposition:
    async def test_logging_policy_error_stack(self, caplog: pytest.LogCaptureFixture) -> None:
        stack: MiddlewareStack[Any, Any] = MiddlewareStack(
            [
                LoggingMiddleware(),
                ErrorMiddleware(
                    lambda e, s: (
                        Suppress("policy denial is expected")
                        if isinstance(e, PolicyDeniedError)
                        else None
                    )
                ),
                PolicyMiddleware(lambda s: False),
            ]
        )
        with caplog.at_level(logging.DEBUG, logger="AnarchyBots.middleware"):
            assert await stack.bind(ok)(message_event()) is None
        assert "denied" in caplog.text
        assert "suppressed PolicyDeniedError" in caplog.text
