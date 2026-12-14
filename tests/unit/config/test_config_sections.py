"""Retry, rate-limit, event, webhook, logging, live and storage sections."""

from __future__ import annotations

import pytest
from pydantic import SecretStr

from AnarchyBots.config import (
    CircuitBreakerConfig,
    EventConfig,
    LiveConfig,
    LoggingConfig,
    RateLimitConfig,
    RetryConfig,
    RuleOverride,
    StorageConfig,
    WebhookConfig,
)
from AnarchyBots.exceptions import ConfigurationError

# --------------------------------------------------------------------------- retry


def test_retry_defaults() -> None:
    cfg = RetryConfig()
    assert cfg.max_attempts == 3
    assert (cfg.base_delay, cfg.max_delay, cfg.multiplier) == (0.5, 30.0, 2.0)
    assert cfg.jitter == "full"
    assert cfg.max_elapsed == 60.0
    assert cfg.max_retry_after == 60.0
    assert cfg.retry_reads is True
    assert cfg.retry_unsafe_on_503 is False
    assert cfg.allow_retry_beyond_dedup is False
    assert cfg.circuit_breaker is None


@pytest.mark.parametrize(
    "kwargs",
    [
        {"max_attempts": 0},
        {"max_attempts": 101},
        {"base_delay": -0.1},
        {"base_delay": float("nan")},
        {"max_delay": float("inf")},
        {"multiplier": 0.5},
        {"jitter": "wild"},
        {"max_elapsed": 0},
        {"max_retry_after": -1},
    ],
)
def test_retry_validation(kwargs: dict[str, object]) -> None:
    with pytest.raises(ConfigurationError):
        RetryConfig(**kwargs)


def test_retry_max_delay_must_not_be_below_base_delay() -> None:
    with pytest.raises(ConfigurationError, match="max_delay must be >= base_delay"):
        RetryConfig(base_delay=5.0, max_delay=1.0)
    assert RetryConfig(max_attempts=1).max_attempts == 1  # 1 disables retries


def test_circuit_breaker_config() -> None:
    cb = CircuitBreakerConfig()
    assert (cb.failure_threshold, cb.recovery_timeout, cb.half_open_max_calls) == (5, 30.0, 1)
    assert RetryConfig(circuit_breaker=cb).circuit_breaker == cb
    for bad in ({"failure_threshold": 0}, {"recovery_timeout": 0}, {"half_open_max_calls": 0}):
        with pytest.raises(ConfigurationError):
            CircuitBreakerConfig(**bad)


# --------------------------------------------------------------------------- rate limits


def test_rate_limit_defaults() -> None:
    cfg = RateLimitConfig()
    assert cfg.enabled is True
    assert cfg.max_wait == 30.0
    assert cfg.max_queue == 1000
    assert cfg.include_ip_rule is True
    assert dict(cfg.rule_overrides) == {}


@pytest.mark.parametrize("kwargs", [{"max_wait": -1}, {"max_queue": 0}, {"max_wait": float("nan")}])
def test_rate_limit_validation(kwargs: dict[str, float]) -> None:
    with pytest.raises(ConfigurationError):
        RateLimitConfig(**kwargs)


def test_rule_overrides_validated_and_immutable() -> None:
    cfg = RateLimitConfig(
        rule_overrides={"bot-send": RuleOverride(burst=2, refill_interval=2.0, window_cap=100)}
    )
    assert cfg.rule_overrides["bot-send"].burst == 2
    with pytest.raises(TypeError, match="immutable"):
        cfg.rule_overrides["x"] = RuleOverride()  # type: ignore[index]
    # plain dicts are accepted for the nested override too
    assert (
        RateLimitConfig(rule_overrides={"bot-read": {"burst": 3}}).rule_overrides["bot-read"].burst
        == 3
    )


@pytest.mark.parametrize("name", ["Bot-Send", "bot send", "", "1bot", "bot_send"])
def test_rule_override_names(name: str) -> None:
    with pytest.raises(ConfigurationError, match="rule_overrides"):
        RateLimitConfig(rule_overrides={name: RuleOverride(burst=1)})


@pytest.mark.parametrize(
    "kwargs", [{"burst": 0}, {"refill_interval": 0}, {"refill_interval": -2.0}, {"window_cap": 0}]
)
def test_rule_override_values(kwargs: dict[str, float]) -> None:
    with pytest.raises(ConfigurationError):
        RuleOverride(**kwargs)


# --------------------------------------------------------------------------- events


def test_event_defaults() -> None:
    cfg = EventConfig()
    assert (cfg.wait, cfg.limit) == (25, 50)
    assert cfg.types == ()
    assert (cfg.idle_pause_min, cfg.idle_pause_max) == (1.0, 2.0)
    assert (cfg.error_backoff_initial, cfg.error_backoff_max) == (1.0, 30.0)
    assert (cfg.queue_size, cfg.concurrency) == (1000, 8)
    assert cfg.ordered_per_thread is True
    assert (cfg.dedup_capacity, cfg.dedup_ttl) == (10_000, 86_400.0)
    assert cfg.ack == "after_handle"
    assert cfg.handler_timeout == 60.0


@pytest.mark.parametrize(
    "kwargs",
    [
        {"wait": -1},
        {"wait": 26},
        {"limit": 0},
        {"limit": 101},
        {"idle_pause_min": 0.5},  # upstream: never poll in a tight loop (sleep 1-2 s)
        {"idle_pause_min": 3.0, "idle_pause_max": 2.0},
        {"error_backoff_initial": 0},
        {"error_backoff_initial": 5.0, "error_backoff_max": 1.0},
        {"queue_size": 0},
        {"concurrency": 0},
        {"concurrency": 1025},
        {"dedup_capacity": 0},
        {"dedup_ttl": 0},
        {"ack": "never"},
        {"handler_timeout": 0},
    ],
)
def test_event_validation(kwargs: dict[str, object]) -> None:
    with pytest.raises(ConfigurationError):
        EventConfig(**kwargs)


def test_event_boundaries_are_accepted() -> None:
    assert EventConfig(wait=0, limit=1).wait == 0
    assert EventConfig(wait=25, limit=100).limit == 100
    assert EventConfig(handler_timeout=None).handler_timeout is None
    assert EventConfig(ack="on_enqueue").ack == "on_enqueue"


def test_event_types_validation_allows_unknown_types() -> None:
    assert EventConfig(types=("message", "interaction", "future.type")).types == (
        "message",
        "interaction",
        "future.type",
    )
    for bad in ("a,b", "with space", "", "x" * 65, "new\nline"):
        with pytest.raises(ConfigurationError, match="event types"):
            EventConfig(types=(bad,))
    with pytest.raises(ConfigurationError, match="unique"):
        EventConfig(types=("message", "message"))
    with pytest.raises(ConfigurationError, match="at most 64"):
        EventConfig(types=tuple(f"t{i}" for i in range(65)))


# --------------------------------------------------------------------------- webhook


def test_webhook_defaults() -> None:
    cfg = WebhookConfig()
    assert cfg.tolerance_seconds == 300
    assert cfg.max_body_bytes == 262_144
    assert cfg.secrets == ()
    assert cfg.require_https_proxy_header is False


@pytest.mark.parametrize(
    "kwargs",
    [
        {"tolerance_seconds": 0},
        {"tolerance_seconds": 301},  # never weaker than the upstream 5 minutes
        {"max_body_bytes": 10},
        {"max_body_bytes": 2 * 1024 * 1024},
    ],
)
def test_webhook_validation(kwargs: dict[str, int]) -> None:
    with pytest.raises(ConfigurationError):
        WebhookConfig(**kwargs)


def test_webhook_secrets_support_rotation_and_stay_secret() -> None:
    cfg = WebhookConfig(secrets=(SecretStr("new-secret"), SecretStr("old-secret")))
    assert [s.get_secret_value() for s in cfg.secrets] == ["new-secret", "old-secret"]
    assert "new-secret" not in repr(cfg)
    assert "old-secret" not in cfg.model_dump_json()
    assert WebhookConfig(secrets=["plain"]).secrets[0].get_secret_value() == "plain"  # type: ignore[arg-type]


@pytest.mark.parametrize("secret", ["", "has space", "new\nline", "tab\t", "é", "x" * 513])
def test_webhook_secret_shape(secret: str) -> None:
    with pytest.raises(ConfigurationError, match="webhook secrets"):
        WebhookConfig(secrets=(SecretStr(secret),))


def test_webhook_secrets_must_be_unique_and_errors_do_not_echo_them() -> None:
    with pytest.raises(ConfigurationError, match="unique") as exc_info:
        WebhookConfig(secrets=(SecretStr("dupe-secret"), SecretStr("dupe-secret")))
    assert "dupe-secret" not in str(exc_info.value)


# --------------------------------------------------------------------------- logging


def test_logging_defaults_and_normalization() -> None:
    cfg = LoggingConfig()
    assert (cfg.level, cfg.logger_name, cfg.log_content) == ("WARNING", "AnarchyBots", False)
    assert LoggingConfig(level=" debug ").level == "DEBUG"
    assert LoggingConfig(logger_name="my.app.bot").logger_name == "my.app.bot"


@pytest.mark.parametrize("kwargs", [{"level": "LOUD"}, {"level": 10}, {"logger_name": "9bad"}])
def test_logging_validation(kwargs: dict[str, object]) -> None:
    with pytest.raises(ConfigurationError):
        LoggingConfig(**kwargs)


@pytest.mark.parametrize("name", ["", "a..b", "a.", ".a", "with space", "x" * 129])
def test_logger_name_must_be_a_dotted_identifier(name: str) -> None:
    with pytest.raises(ConfigurationError, match="logger_name"):
        LoggingConfig(logger_name=name)


# --------------------------------------------------------------------------- live


def test_live_defaults() -> None:
    cfg = LiveConfig()
    assert cfg.max_rooms == 3
    assert cfg.grant_safety_margin == 10.0
    assert cfg.ready_timeout == 30.0
    assert cfg.ffmpeg_path is None
    assert (cfg.sample_rate, cfg.channels, cfg.frame_ms) == (48_000, 1, 20)


@pytest.mark.parametrize(
    "kwargs",
    [
        {"max_rooms": 0},
        {"max_rooms": 4},  # upstream: up to 3 rooms at a time
        {"grant_safety_margin": -1},
        {"grant_safety_margin": 60},  # the grant itself only lives 60 s
        {"ready_timeout": 0},
        {"sample_rate": 100},
        {"channels": 3},
        {"frame_ms": 7},
        {"ffmpeg_path": " "},
        {"ffmpeg_path": "ff\x00mpeg"},
    ],
)
def test_live_validation(kwargs: dict[str, object]) -> None:
    with pytest.raises(ConfigurationError):
        LiveConfig(**kwargs)


def test_live_accepts_valid_custom_values() -> None:
    cfg = LiveConfig(max_rooms=1, channels=2, frame_ms=10, ffmpeg_path="/usr/bin/ffmpeg")
    assert (cfg.max_rooms, cfg.channels, cfg.frame_ms) == (1, 2, 10)


# --------------------------------------------------------------------------- storage


def test_storage_defaults() -> None:
    cfg = StorageConfig()
    assert cfg.backend == "memory"
    assert cfg.namespace_prefix == "anarchy"
    assert cfg.sqlite_path is None
    assert cfg.redis_url is None


def test_storage_backend_requirements() -> None:
    with pytest.raises(ConfigurationError, match="requires sqlite_path"):
        StorageConfig(backend="sqlite")
    with pytest.raises(ConfigurationError, match="requires redis_url"):
        StorageConfig(backend="redis")
    with pytest.raises(ConfigurationError, match="only valid with backend='sqlite'"):
        StorageConfig(backend="memory", sqlite_path="x.db")
    with pytest.raises(ConfigurationError, match="only valid with backend='redis'"):
        StorageConfig(backend="memory", redis_url=SecretStr("redis://localhost"))
    assert StorageConfig(backend="sqlite", sqlite_path=":memory:").sqlite_path == ":memory:"
    assert (
        StorageConfig(backend="redis", redis_url=SecretStr("rediss://h:6380/1")).backend == "redis"
    )


@pytest.mark.parametrize("url", ["http://redis", "redis://", "redis", "redis://h x"])
def test_storage_redis_url_validation_hides_the_url(url: str) -> None:
    with pytest.raises(ConfigurationError, match="redis_url") as exc_info:
        StorageConfig(backend="redis", redis_url=SecretStr(url))
    assert url not in str(exc_info.value) or url == "redis"


@pytest.mark.parametrize("prefix", ["", "has:colon", "has space", "x" * 65, "é"])
def test_storage_namespace_prefix(prefix: str) -> None:
    with pytest.raises(ConfigurationError, match="namespace_prefix"):
        StorageConfig(namespace_prefix=prefix)


@pytest.mark.parametrize("path", ["", "  ", "a\x00b"])
def test_storage_sqlite_path(path: str) -> None:
    with pytest.raises(ConfigurationError, match="sqlite_path"):
        StorageConfig(backend="sqlite", sqlite_path=path)


def test_explicit_none_for_optional_fields_is_accepted() -> None:
    assert LiveConfig(ffmpeg_path=None).ffmpeg_path is None
    assert StorageConfig(sqlite_path=None, redis_url=None).sqlite_path is None
