"""Structured logging: never global, redacted, content off by default."""

from __future__ import annotations

import io
import json
import logging
import sys
import uuid
from typing import Any

import pytest

from AnarchyBots.config import LoggingConfig
from AnarchyBots.observability.logging import (
    LOGGER_ROOT,
    InstanceLogger,
    JsonFormatter,
    RedactingFilter,
    StructuredMessage,
    configure_library_logging,
    ensure_null_handler,
    get_logger,
    log_kv,
    logger_from_config,
    parse_level,
)

from .conftest import TOKEN, fields_of


def _isolated_logger(name: str) -> logging.Logger:
    """A fresh, non-propagating DEBUG logger with a unique name (never shared between tests)."""
    logger = logging.getLogger(f"anarchy_test.{name}.{uuid.uuid4().hex}")
    logger.setLevel(logging.DEBUG)
    logger.propagate = False
    return logger


BOT = "6f1c2b9e-3d4a-4e5f-8a7b-1c2d3e4f5a6b"


class _Secret:
    """Looks like auth.SecretToken: exposes ``reveal()``, hides itself in repr."""

    def reveal(self) -> str:
        return "super-secret-value-123"

    def __repr__(self) -> str:
        return "Secret(***)"


class TestGetLogger:
    def test_names(self) -> None:
        assert get_logger().name == LOGGER_ROOT
        assert get_logger("transport").name == "AnarchyBots.transport"
        assert get_logger("AnarchyBots.events").name == "AnarchyBots.events"
        assert get_logger("AnarchyBots").name == "AnarchyBots"
        assert get_logger(".live.").name == "AnarchyBots.live"

    def test_null_handler_once_and_root_logger_untouched(self) -> None:
        root = logging.getLogger()
        before = (list(root.handlers), root.level)
        get_logger("a")
        get_logger("b")
        lib = logging.getLogger(LOGGER_ROOT)
        assert sum(isinstance(h, logging.NullHandler) for h in lib.handlers) == 1
        assert (list(root.handlers), root.level) == before

    def test_ensure_null_handler_is_idempotent(self) -> None:
        logger = _isolated_logger("tmp.test")
        ensure_null_handler(logger)
        ensure_null_handler(logger)
        assert len(logger.handlers) == 1


class TestParseLevel:
    def test_accepts_names_and_ints(self) -> None:
        assert parse_level("debug") == logging.DEBUG
        assert parse_level(" Warning ") == logging.WARNING
        assert parse_level(25) == 25

    @pytest.mark.parametrize("bad", ["nope", ""])
    def test_rejects_unknown_names(self, bad: str) -> None:
        with pytest.raises(ValueError, match="unknown log level"):
            parse_level(bad)

    def test_bool_is_a_type_error_not_a_level(self) -> None:
        with pytest.raises(TypeError):
            parse_level(True)


class TestStructuredMessage:
    def test_rendering(self) -> None:
        msg = StructuredMessage(
            "http.response",
            {"status": 200, "dur": 0.123456789, "who": "two words", "ok": True, "x": None},
        )
        assert str(msg) == "http.response status=200 dur=0.123457 who='two words' ok=True x=None"
        assert str(StructuredMessage("bare", {})) == "bare"
        assert "StructuredMessage" in repr(msg)

    def test_long_values_are_truncated(self) -> None:
        text = str(StructuredMessage("e", {"v": "a" * 1000, "o": ["b"] * 500}))
        assert len(text) < 700
        assert "…" in text

    def test_hostile_str_is_contained(self) -> None:
        class Hostile:
            def __str__(self) -> str:
                raise RuntimeError

        assert "unprintable Hostile" in str(StructuredMessage("e", {"h": Hostile()}))

    def test_redacted_returns_a_copy(self) -> None:
        original = StructuredMessage("e", {"a": 1})
        copy = original.redacted(lambda f: {**f, "b": 2})
        assert original.fields == {"a": 1}
        assert copy.fields == {"a": 1, "b": 2}


class TestLogKv:
    def test_disabled_level_does_nothing(self) -> None:
        class Spy:
            calls = 0

            def isEnabledFor(self, level: int) -> bool:
                return False

            def log(self, *a: Any, **k: Any) -> None:
                Spy.calls += 1

        log_kv(Spy(), logging.INFO, "x", a=1)
        assert Spy.calls == 0

    def test_plain_logger_emits_structured_message(self, caplog: pytest.LogCaptureFixture) -> None:
        logger = get_logger("kv")
        with caplog.at_level(logging.INFO, logger="AnarchyBots"):
            log_kv(logger, logging.INFO, "thing.happened", count=3)
        (record,) = caplog.records
        assert record.getMessage() == "thing.happened count=3"
        assert fields_of(record) == {"count": 3}
        assert record.funcName == "test_plain_logger_emits_structured_message"

    def test_logger_adapter(self, caplog: pytest.LogCaptureFixture) -> None:
        adapter = logging.LoggerAdapter(get_logger("kv"), {"extra": 1})
        with caplog.at_level(logging.INFO, logger="AnarchyBots"):
            log_kv(adapter, logging.INFO, "via.adapter", n=1)  # type: ignore[arg-type]
        assert caplog.records[0].getMessage() == "via.adapter n=1"

    def test_instance_logger_path_keeps_caller_location(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        il = InstanceLogger(get_logger("kv"), level="DEBUG")
        with caplog.at_level(logging.DEBUG, logger="AnarchyBots"):
            log_kv(il, logging.INFO, "via.instance", token=TOKEN)
        (record,) = caplog.records
        assert TOKEN not in record.getMessage()
        assert record.funcName == "test_instance_logger_path_keeps_caller_location"


class TestInstanceLogger:
    def test_level_floor_and_stdlib_have_to_agree(self, caplog: pytest.LogCaptureFixture) -> None:
        il = InstanceLogger(get_logger("t"), level="WARNING")
        with caplog.at_level(logging.DEBUG, logger="AnarchyBots"):
            il.info("below.floor")
            il.warning("at.floor")
        assert [r.getMessage() for r in caplog.records] == ["at.floor"]
        caplog.clear()
        loud = InstanceLogger(get_logger("t"), level="DEBUG")
        with caplog.at_level(
            logging.ERROR, logger="AnarchyBots"
        ):  # the application silenced the library
            loud.warning("silenced.by.app")
            loud.error("still.allowed")
        assert [r.getMessage() for r in caplog.records] == ["still.allowed"]

    def test_enabled_matches_emission(self, caplog: pytest.LogCaptureFixture) -> None:
        il = InstanceLogger(get_logger("t"), level="INFO")
        with caplog.at_level(logging.DEBUG, logger="AnarchyBots"):
            assert il.enabled(logging.INFO)
            assert il.isEnabledFor(logging.ERROR)
            assert not il.enabled(logging.DEBUG)

    def test_bot_id_is_attached_and_can_change(self, caplog: pytest.LogCaptureFixture) -> None:
        il = InstanceLogger(get_logger("t"), level="INFO")
        with caplog.at_level(logging.INFO, logger="AnarchyBots"):
            il.info("before")
            il.set_bot_id(BOT)
            il.info("after")
            il.info("explicit", bot_id="other")
        first, second, third = (fields_of(r) for r in caplog.records)
        assert "bot_id" not in first
        assert second["bot_id"] == BOT
        assert il.bot_id == BOT
        assert third["bot_id"] == "other"

    def test_content_is_masked_by_default_and_opt_in_shows_it(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        with caplog.at_level(logging.INFO, logger="AnarchyBots"):
            InstanceLogger(get_logger("t"), level="INFO").info(
                "msg", content="hello private world", nickname="Ana"
            )
            InstanceLogger(get_logger("t"), level="INFO", log_content=True).info(
                "msg", content="hello visible world"
            )
        masked, shown = (fields_of(r) for r in caplog.records)
        assert masked["content"] == "<content redacted len=19>"
        assert masked["nickname"] == "<content redacted len=3>"
        assert shown["content"] == "hello visible world"

    def test_secrets_patterns_and_literals_are_removed_before_the_record_exists(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        il = InstanceLogger(get_logger("t"), level="INFO", secrets=[TOKEN, _Secret(), "x", None])
        with caplog.at_level(logging.INFO, logger="AnarchyBots"):
            il.info(
                f"event {TOKEN}",
                detail="got super-secret-value-123 back",
                authorization=f"Bot {TOKEN}",
            )
        (record,) = caplog.records
        assert TOKEN not in record.getMessage()
        assert "super-secret-value-123" not in record.getMessage()
        assert TOKEN not in repr(record.msg.fields)  # type: ignore[union-attr]
        assert TOKEN not in repr(il)
        assert "super-secret" not in repr(il)

    def test_add_secrets_later(self, caplog: pytest.LogCaptureFixture) -> None:
        il = InstanceLogger(get_logger("t"), level="INFO")
        il.add_secrets(["rotated-token-value"])
        il.add_secrets(["rotated-token-value"])  # no duplicates
        with caplog.at_level(logging.INFO, logger="AnarchyBots"):
            il.info("e", detail="rotated-token-value")
        assert "rotated-token-value" not in caplog.records[0].getMessage()

    def test_exception_logs_a_redacted_traceback(self, caplog: pytest.LogCaptureFixture) -> None:
        il = InstanceLogger(get_logger("t"), level="INFO")
        # the standard formatter prints exc_info; attach the redacting filter like an app would
        handler = logging.StreamHandler(stream := io.StringIO())
        handler.addFilter(RedactingFilter())
        lib = logging.getLogger(LOGGER_ROOT)
        lib.addHandler(handler)
        try:
            with caplog.at_level(logging.INFO, logger="AnarchyBots"):
                try:
                    raise RuntimeError(f"failed with Authorization: Bot {TOKEN}")
                except RuntimeError:
                    il.exception("handler.crashed")
        finally:
            lib.removeHandler(handler)
        assert "handler.crashed" in stream.getvalue()
        assert TOKEN not in stream.getvalue()
        assert "RuntimeError" in stream.getvalue()

    def test_convenience_methods_and_caller_attribution(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        il = InstanceLogger(get_logger("t"), level="DEBUG")
        with caplog.at_level(logging.DEBUG, logger="AnarchyBots"):
            il.debug("d")
            il.info("i")
            il.warning("w")
            il.error("e")
            il.log(logging.CRITICAL, "c")
        assert [r.levelno for r in caplog.records] == [10, 20, 30, 40, 50]
        assert {r.funcName for r in caplog.records} == {
            "test_convenience_methods_and_caller_attribution"
        }

    def test_child_shares_policy(self) -> None:
        il = InstanceLogger(level="DEBUG", bot_id=BOT, log_content=True, secrets=["abcdefgh"])
        child = il.child("events")
        assert child.logger.name == "AnarchyBots.events"
        assert (child.level, child.bot_id, child.log_content) == (logging.DEBUG, BOT, True)
        child.add_secrets(["zzzzzzzz"])  # does not leak back to the parent
        assert il._secrets == ("abcdefgh",)

    def test_content_helper(self) -> None:
        assert InstanceLogger().content("hello") == "<content redacted len=5>"
        assert InstanceLogger(log_content=True).content("hello") == "hello"

    def test_repr(self) -> None:
        assert "AnarchyBots" in repr(InstanceLogger(bot_id=BOT))


class TestLoggerFromConfig:
    def test_applies_config_without_touching_the_stdlib_logger(self) -> None:
        stdlib = logging.getLogger("anarchy_test_cfg")
        before = (stdlib.level, list(stdlib.handlers), stdlib.propagate)
        il = logger_from_config(
            LoggingConfig(level="debug", logger_name="anarchy_test_cfg", log_content=True),
            bot_id=BOT,
            area="events",
            secrets=[TOKEN],
        )
        assert il.logger.name == "anarchy_test_cfg.events"
        assert il.level == logging.DEBUG
        assert il.log_content is True
        assert il.bot_id == BOT
        assert (stdlib.level, stdlib.propagate) == before[0::2]
        assert logging.getLogger("anarchy_test_cfg.events").level == logging.NOTSET

    def test_defaults(self) -> None:
        il = logger_from_config(LoggingConfig())
        assert il.logger.name == "AnarchyBots"
        assert il.level == logging.WARNING
        assert il.log_content is False


class TestRedactingFilter:
    def _logger(self, secrets: Any = ()) -> tuple[logging.Logger, io.StringIO]:
        stream = io.StringIO()
        handler = logging.StreamHandler(stream)
        handler.addFilter(RedactingFilter(secrets))
        handler.setFormatter(logging.Formatter("%(message)s"))
        logger = _isolated_logger("filter")
        logger.addHandler(handler)
        return logger, stream

    def test_redacts_msg_args_extra_and_traceback(self) -> None:
        logger, stream = self._logger([_Secret()])
        try:
            raise ValueError("Authorization: Bot anb_exception_token_value_1")
        except ValueError:
            logger.exception(
                "a %s b super-secret-value-123",
                f"Bot {TOKEN}",
                extra={"webhook_secret": "w"},
            )
        out = stream.getvalue()
        assert TOKEN not in out
        assert "anb_exception_token_value_1" not in out
        assert "super-secret-value-123" not in out
        assert "ValueError" in out

    def test_never_drops_records(self) -> None:
        assert RedactingFilter().filter(logging.LogRecord("n", 10, "p", 1, "m", (), None)) is True

    def test_content_masking_in_extra_unless_opted_in(self) -> None:
        rec = logging.LogRecord("n", 20, "p", 1, "m", (), None)
        rec.content = "private chat text"
        RedactingFilter().filter(rec)
        assert rec.content == "<content redacted len=17>"
        rec2 = logging.LogRecord("n", 20, "p", 1, "m", (), None)
        rec2.content = "visible chat text"
        RedactingFilter(log_content=True).filter(rec2)
        assert rec2.content == "visible chat text"

    def test_add_secrets_and_repr(self) -> None:
        flt = RedactingFilter(["abcd1234"])
        flt.add_secrets(["efgh5678"])
        assert "secrets=2" in repr(flt)
        assert "abcd1234" not in repr(flt)


class TestJsonFormatter:
    def _emit(
        self, formatter: JsonFormatter, msg: Any, *args: Any, **kwargs: Any
    ) -> dict[str, Any]:
        logger = _isolated_logger("json.test")
        stream = io.StringIO()
        handler = logging.StreamHandler(stream)
        handler.setFormatter(formatter)
        logger.addHandler(handler)
        logger.error(msg, *args, **kwargs)
        line = stream.getvalue()
        assert line.count("\n") == 1  # exactly one record per line
        parsed: dict[str, Any] = json.loads(line)
        return parsed

    def test_structured_record(self) -> None:
        data = self._emit(
            JsonFormatter(),
            StructuredMessage("http.failed", {"status": 503, "token": TOKEN, "content": "private"}),
        )
        assert data["event"] == "http.failed"
        assert data["level"] == "ERROR"
        assert data["logger"].startswith("anarchy_test.json.test.")
        assert data["ts"].endswith("Z")
        assert data["fields"]["status"] == 503
        assert data["fields"]["token"] == "***"
        assert data["fields"]["content"] == "<content redacted len=7>"

    def test_plain_record_extra_static_and_exception(self) -> None:
        formatter = JsonFormatter(static_fields={"service": "worker-1"}, secrets=[TOKEN])
        try:
            raise RuntimeError(f"nope {TOKEN}")
        except RuntimeError:
            data = self._emit(
                formatter,
                "plain %s",
                TOKEN,
                extra={"tenant": "t1", "webhook_secret": "s"},
                exc_info=True,
                stack_info=True,
            )
        assert data["message"] == "plain ***"
        assert data["extra"] == {"tenant": "t1", "webhook_secret": "***"}
        assert data["static"] == {"service": "worker-1"}
        assert TOKEN not in data["exc"]
        assert "RuntimeError" in data["exc"]
        assert "stack" in data

    def test_include_extra_off(self) -> None:
        data = self._emit(JsonFormatter(include_extra=False), "m", extra={"a": 1})
        assert "extra" not in data

    def test_non_finite_floats_and_unknown_objects_stay_valid_json(self) -> None:
        class Weird:
            def __repr__(self) -> str:
                return "Weird(token=anb_abcdefghijklmnop)"

        data = self._emit(
            JsonFormatter(),
            StructuredMessage(
                "e", {"nan": float("nan"), "inf": float("inf"), "w": Weird(), "s": {1, 2}}
            ),
        )
        assert data["fields"]["nan"] == "nan"
        assert data["fields"]["inf"] == "inf"
        assert "anb_abcdefghijklmnop" not in data["fields"]["w"]
        assert sorted(data["fields"]["s"]) == [1, 2]

    def test_ensure_ascii_option(self) -> None:
        raw = JsonFormatter(ensure_ascii=True).format(
            logging.LogRecord("n", 20, "p", 1, "héllo", (), None)
        )
        assert "\\u00e9" in raw
        raw2 = JsonFormatter().format(logging.LogRecord("n", 20, "p", 1, "héllo", (), None))
        assert "héllo" in raw2

    def test_exc_text_branch(self) -> None:
        rec = logging.LogRecord("n", 20, "p", 1, "m", (), None)
        rec.exc_text = f"cached traceback {TOKEN}"
        assert TOKEN not in json.loads(JsonFormatter().format(rec))["exc"]


class TestConfigureLibraryLogging:
    def test_installs_one_managed_redacting_handler(
        self, anarchy_logger_state: logging.Logger
    ) -> None:
        root = logging.getLogger()
        root_before = (list(root.handlers), root.level)
        stream = io.StringIO()
        handler = configure_library_logging("DEBUG", stream=stream, secrets=[TOKEN])
        again = configure_library_logging("INFO", stream=stream, secrets=[TOKEN])
        managed = [
            h
            for h in anarchy_logger_state.handlers
            if getattr(h, "_anarchy_bot_managed_handler", False)
        ]
        assert managed == [again]
        assert handler is not again
        assert anarchy_logger_state.level == logging.INFO
        get_logger("cfg").warning("saw %s", TOKEN)
        assert "saw ***" in stream.getvalue()
        assert TOKEN not in stream.getvalue()
        assert (list(root.handlers), root.level) == root_before

    def test_application_handlers_survive(self, anarchy_logger_state: logging.Logger) -> None:
        mine = logging.NullHandler()
        anarchy_logger_state.addHandler(mine)
        configure_library_logging(stream=io.StringIO())
        configure_library_logging(stream=io.StringIO())
        assert mine in anarchy_logger_state.handlers
        anarchy_logger_state.removeHandler(mine)

    def test_json_mode_and_default_stream(
        self, anarchy_logger_state: logging.Logger, capsys: pytest.CaptureFixture[str]
    ) -> None:
        handler = configure_library_logging("INFO", json_format=True)
        assert isinstance(handler.formatter, JsonFormatter)
        get_logger("cfgjson").error("boom")
        err = capsys.readouterr().err
        assert json.loads(err.strip().splitlines()[-1])["message"] == "boom"
        assert sys.stderr is not None
