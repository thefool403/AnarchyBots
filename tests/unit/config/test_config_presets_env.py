"""Presets, immutability, secret masking and the explicit, opt-in environment loader."""

from __future__ import annotations

import copy
import json
import pickle
from collections.abc import Mapping

import pytest
from pydantic import SecretStr
from pydantic import ValidationError as PydanticValidationError

from AnarchyBots.config import (
    ClientConfig,
    EventConfig,
    HTTPConfig,
    NetworkConfig,
    RetryConfig,
    StorageConfig,
    WebhookConfig,
)
from AnarchyBots.exceptions import ConfigurationError

# --------------------------------------------------------------------------- immutability / secrets


def test_models_are_frozen() -> None:
    cfg = ClientConfig()
    with pytest.raises(PydanticValidationError, match="frozen"):
        cfg.http = HTTPConfig()  # type: ignore[misc]
    with pytest.raises(PydanticValidationError, match="frozen"):
        cfg.http.read_timeout = 1.0  # type: ignore[misc]


def test_client_config_is_hashable_and_copyable() -> None:
    cfg = ClientConfig.multi_bot()
    assert hash(cfg) == hash(ClientConfig.multi_bot())
    assert copy.deepcopy(cfg) == cfg
    assert pickle.loads(pickle.dumps(cfg)) == cfg  # noqa: S301 - our own object in a test


def test_secrets_are_masked_everywhere() -> None:
    cfg = ClientConfig.production_webhook(
        secrets=["whsec-ONE", "whsec-TWO"], redis_url="redis://user:redispw@cache:6379/0"
    )
    dumps = [
        repr(cfg),
        str(cfg),
        str(cfg.model_dump()),
        cfg.model_dump_json(),
        json.dumps(cfg.safe_dump()),
        repr(cfg.webhook),
        repr(cfg.storage),
    ]
    for text in dumps:
        for secret in ("whsec-ONE", "whsec-TWO", "redispw"):
            assert secret not in text
    safe = cfg.safe_dump()
    assert safe["webhook"]["secrets"] == ["***", "***"]
    assert safe["storage"]["redis_url"] == "***"
    # safe_dump output is JSON-friendly plain data
    assert json.loads(json.dumps(safe)) == safe


def test_safe_dump_is_available_on_every_section_and_masks_none_correctly() -> None:
    assert ClientConfig().safe_dump()["network"]["proxy_url"] is None
    assert WebhookConfig(secrets=(SecretStr("abc"),)).safe_dump()["secrets"] == ["***"]
    assert isinstance(HTTPConfig(extra_headers={"X-A": "1"}).safe_dump()["extra_headers"], dict)


def test_validation_errors_never_echo_input_values() -> None:
    with pytest.raises(ConfigurationError) as exc_info:
        StorageConfig(backend="redis", redis_url=SecretStr("gopher://admin:hunter2@cache.internal"))
    assert "hunter2" not in str(exc_info.value)
    assert exc_info.value.__cause__ is None
    assert exc_info.value.__suppress_context__ is True


def test_nested_dict_input_errors_are_configuration_errors() -> None:
    with pytest.raises(ConfigurationError, match="read_timeout"):
        ClientConfig(http={"read_timeout": -1})  # type: ignore[arg-type]
    with pytest.raises(ConfigurationError):
        ClientConfig.model_validate({"events": {"wait": 99}})
    with pytest.raises(ConfigurationError):
        ClientConfig.model_validate_json('{"retry": {"max_attempts": 0}}')
    assert ClientConfig(events={"wait": 5}).events.wait == 5  # type: ignore[arg-type]


# --------------------------------------------------------------------------- presets


def test_development_preset() -> None:
    cfg = ClientConfig.development()
    assert cfg.logging.level == "DEBUG"
    assert cfg.retry.max_attempts == 2
    assert cfg.http.base_url == "https://api.anarchyapps.org"
    assert cfg.network.admin_approved is False
    assert cfg.storage.backend == "memory"
    assert cfg.events.concurrency == 2


def test_development_preset_with_local_mock_server_is_an_explicit_admin_decision() -> None:
    cfg = ClientConfig.development(local_base_url="http://127.0.0.1:8080")
    assert cfg.http.base_url == "http://127.0.0.1:8080"
    assert cfg.network.admin_approved
    assert cfg.network.allow_custom_base_url
    assert cfg.network.allow_insecure_http
    https = ClientConfig.development(local_base_url="https://mock.example.test")
    assert https.network.allow_custom_base_url
    assert not https.network.allow_insecure_http
    with pytest.raises(ConfigurationError, match="base_url"):
        ClientConfig.development(local_base_url="not a url")


def test_production_webhook_preset() -> None:
    cfg = ClientConfig.production_webhook(secrets=["a-secret", SecretStr("b-secret")])
    assert cfg.logging.level == "INFO"
    assert cfg.webhook.tolerance_seconds == 300
    assert [s.get_secret_value() for s in cfg.webhook.secrets] == ["a-secret", "b-secret"]
    assert cfg.storage.backend == "memory"
    durable = ClientConfig.production_webhook(redis_url="redis://cache:6379/0")
    assert durable.storage.backend == "redis"
    assert durable.storage.redis_url is not None


def test_docker_worker_preset() -> None:
    cfg = ClientConfig.docker_worker()
    assert cfg.storage.backend == "sqlite"
    assert cfg.storage.sqlite_path == "/data/anarchy-bot.sqlite3"
    assert cfg.http.max_connections == 20
    assert cfg.http.max_keepalive_connections == 10
    assert ClientConfig.docker_worker(sqlite_path="/state/db.sqlite3").storage.sqlite_path == (
        "/state/db.sqlite3"
    )


def test_multi_bot_preset_keeps_per_client_resources_small() -> None:
    cfg = ClientConfig.multi_bot()
    default = ClientConfig()
    assert cfg.http.max_connections < default.http.max_connections
    assert cfg.http.max_concurrency < default.http.max_concurrency
    assert cfg.events.queue_size < default.events.queue_size
    assert cfg.rate_limit.max_queue < default.rate_limit.max_queue
    assert cfg.rate_limit.include_ip_rule is True


def test_distributed_preset_uses_redis_and_masks_the_url() -> None:
    cfg = ClientConfig.distributed("redis://:s3cr3t@cache:6379/2")
    assert cfg.storage.backend == "redis"
    assert cfg.storage.redis_url is not None
    assert cfg.storage.redis_url.get_secret_value() == "redis://:s3cr3t@cache:6379/2"
    assert "s3cr3t" not in repr(cfg)
    assert cfg.rate_limit.max_wait == 60.0
    with pytest.raises(ConfigurationError, match="redis_url"):
        ClientConfig.distributed("http://not-redis")


def test_presets_return_independent_instances() -> None:
    assert ClientConfig.multi_bot() is not ClientConfig.multi_bot()
    assert ClientConfig.multi_bot() == ClientConfig.multi_bot()


# --------------------------------------------------------------------------- from_env


def test_nothing_is_read_from_the_environment_implicitly(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ANARCHY_EVENTS_WAIT", "3")
    monkeypatch.setenv("ANARCHY_LOGGING_LEVEL", "DEBUG")
    monkeypatch.setenv("ANARCHY_API", "http://evil.example.test")
    assert ClientConfig() == ClientConfig.model_validate({})
    assert ClientConfig().events.wait == 25
    assert ClientConfig().logging.level == "WARNING"
    assert ClientConfig().http.base_url == "https://api.anarchyapps.org"


def test_from_env_reads_the_real_environment_only_when_called(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("ANARCHY_EVENTS_WAIT", "3")
    assert ClientConfig.from_env().events.wait == 3


def test_from_env_parses_scalars_tuples_and_nullables() -> None:
    env = {
        "ANARCHY_HTTP_READ_TIMEOUT": "12.5",
        "ANARCHY_HTTP_HTTP2": "true",
        "ANARCHY_HTTP_TOTAL_TIMEOUT": "none",
        "ANARCHY_HTTP_USER_AGENT": "my-bot/1",
        "ANARCHY_RETRY_MAX_ATTEMPTS": "5",
        "ANARCHY_RETRY_JITTER": "equal",
        "ANARCHY_RATE_LIMIT_MAX_WAIT": "10",
        "ANARCHY_EVENTS_TYPES": "message, interaction ,",
        "ANARCHY_EVENTS_HANDLER_TIMEOUT": "NULL",
        "ANARCHY_EVENTS_ORDERED_PER_THREAD": "no",
        "ANARCHY_WEBHOOK_SECRETS": "one,two",
        "ANARCHY_LOGGING_LEVEL": "info",
        "ANARCHY_LIVE_MAX_ROOMS": "2",
        "ANARCHY_STORAGE_BACKEND": "sqlite",
        "ANARCHY_STORAGE_SQLITE_PATH": "/data/state.db",
        "ANARCHY_STORAGE_NAMESPACE_PREFIX": "on",  # a str field: must NOT become a bool
    }
    cfg = ClientConfig.from_env(environ=env, strict=True)
    assert cfg.http.read_timeout == 12.5
    assert cfg.http.http2 is True
    assert cfg.http.total_timeout is None
    assert cfg.http.user_agent == "my-bot/1"
    assert cfg.retry.max_attempts == 5
    assert cfg.retry.jitter == "equal"
    assert cfg.rate_limit.max_wait == 10.0
    assert cfg.events.types == ("message", "interaction")
    assert cfg.events.handler_timeout is None
    assert cfg.events.ordered_per_thread is False
    assert [s.get_secret_value() for s in cfg.webhook.secrets] == ["one", "two"]
    assert cfg.logging.level == "INFO"
    assert cfg.live.max_rooms == 2
    assert cfg.storage.backend == "sqlite"
    assert cfg.storage.sqlite_path == "/data/state.db"
    assert cfg.storage.namespace_prefix == "on"


def test_from_env_custom_prefix_and_empty_values_mean_unset() -> None:
    env = {"BOT_EVENTS_WAIT": "7", "ANARCHY_EVENTS_WAIT": "1", "BOT_EVENTS_LIMIT": "  "}
    cfg = ClientConfig.from_env(prefix="BOT_", environ=env)
    assert cfg.events.wait == 7
    assert cfg.events.limit == 50  # empty -> default


def test_from_env_single_webhook_secret_comes_first() -> None:
    cfg = ClientConfig.from_env(
        environ={"ANARCHY_WEBHOOK_SECRET": "current", "ANARCHY_WEBHOOK_SECRETS": "previous"}
    )
    assert [s.get_secret_value() for s in cfg.webhook.secrets] == ["current", "previous"]
    assert "current" not in repr(cfg)


def test_from_env_never_reads_the_bot_token() -> None:
    cfg = ClientConfig.from_env(environ={"ANARCHY_BOT_TOKEN": "anb_test_should_not_appear"})
    assert "anb_test_should_not_appear" not in repr(cfg.safe_dump())
    assert "anb_test_should_not_appear" not in cfg.model_dump_json()


def test_from_env_invalid_values_raise_configuration_error_without_echoing_them() -> None:
    with pytest.raises(ConfigurationError, match="wait"):
        ClientConfig.from_env(environ={"ANARCHY_EVENTS_WAIT": "999"})
    with pytest.raises(ConfigurationError, match="http2") as exc_info:
        ClientConfig.from_env(environ={"ANARCHY_HTTP_HTTP2": "banana-secret"})
    assert "banana-secret" not in str(exc_info.value)


def test_from_env_strict_rejects_unknown_prefixed_variables_by_name_only() -> None:
    env = {
        "ANARCHY_HTTP_READ_TIMOUT": "1",
        "ANARCHY_BOT_TOKEN": "x",
        "ANARCHY_LIVE_TEST_TOKEN": "y",
    }
    assert ClientConfig.from_env(environ=env) == ClientConfig()  # lenient by default
    with pytest.raises(ConfigurationError, match="ANARCHY_HTTP_READ_TIMOUT") as exc_info:
        ClientConfig.from_env(environ=env, strict=True)
    assert "ANARCHY_BOT_TOKEN" not in str(exc_info.value)
    assert "ANARCHY_LIVE_TEST_TOKEN" not in str(exc_info.value)


def test_from_env_security_sensitive_fields_are_not_settable() -> None:
    env = {
        "ANARCHY_HTTP_BASE_URL": "https://evil.example.test",
        "ANARCHY_HTTP_VERIFY_TLS": "false",
        "ANARCHY_HTTP_EXTRA_HEADERS": "X-A=1",
        "ANARCHY_NETWORK_ADMIN_APPROVED": "true",
    }
    cfg = ClientConfig.from_env(environ=env)
    assert cfg.http.base_url == "https://api.anarchyapps.org"
    assert cfg.http.verify_tls is True
    assert dict(cfg.http.extra_headers) == {}
    assert cfg.network.admin_approved is False


def test_from_env_network_variables_require_explicit_administrator_opt_in() -> None:
    with pytest.raises(ConfigurationError, match="allow_network_from_env"):
        ClientConfig.from_env(environ={"ANARCHY_API": "https://mock.example.test"})
    with pytest.raises(ConfigurationError, match="ANARCHY_PROXY_URL"):
        ClientConfig.from_env(environ={"ANARCHY_PROXY_URL": "http://p:3128"})
    # the official origin is not a network change
    official = ClientConfig.from_env(environ={"ANARCHY_API": "https://api.anarchyapps.org/"})
    assert official.network.admin_approved is False

    opted_in = ClientConfig.from_env(
        environ={"ANARCHY_API": "http://127.0.0.1:9", "ANARCHY_PROXY_URL": "socks5://u:pw@h:1080"},
        allow_network_from_env=True,
    )
    assert opted_in.http.base_url == "http://127.0.0.1:9"
    assert opted_in.network.admin_approved
    assert opted_in.network.allow_custom_base_url
    assert opted_in.network.allow_insecure_http
    assert opted_in.network.proxy_url is not None
    assert "pw" not in repr(opted_in)


def test_from_env_precedence_instances_replace_mappings_merge() -> None:
    env = {
        "ANARCHY_HTTP_READ_TIMEOUT": "11",
        "ANARCHY_HTTP_CONNECT_TIMEOUT": "4",
        "ANARCHY_EVENTS_WAIT": "9",
    }
    # a mapping merges field-by-field over the environment
    merged = ClientConfig.from_env(environ=env, http={"read_timeout": 20.0})
    assert merged.http.read_timeout == 20.0  # constructor wins over env
    assert merged.http.connect_timeout == 4.0  # env wins over default
    assert merged.events.wait == 9
    # a model instance replaces the whole section (environment ignored for it)
    replaced = ClientConfig.from_env(environ=env, http=HTTPConfig(read_timeout=21.0))
    assert replaced.http.read_timeout == 21.0
    assert replaced.http.connect_timeout == 5.0  # default, NOT the env value 4
    assert replaced.events.wait == 9


def test_from_env_accepts_overrides_for_every_section() -> None:
    cfg = ClientConfig.from_env(
        environ={},
        http=HTTPConfig(read_timeout=9.0),
        network=NetworkConfig(),
        retry=RetryConfig(max_attempts=4),
        rate_limit={"max_wait": 5.0},
        events=EventConfig(wait=3),
        webhook={"tolerance_seconds": 60},
        logging={"level": "ERROR"},
        live={"max_rooms": 1},
        storage=StorageConfig(),
    )
    assert cfg.http.read_timeout == 9.0
    assert cfg.retry.max_attempts == 4
    assert cfg.rate_limit.max_wait == 5.0
    assert cfg.events.wait == 3
    assert cfg.webhook.tolerance_seconds == 60
    assert cfg.logging.level == "ERROR"
    assert cfg.live.max_rooms == 1


def test_from_env_accepts_any_mapping_type() -> None:
    class Env(Mapping[str, str]):
        def __init__(self, data: dict[str, str]) -> None:
            self._d = data

        def __getitem__(self, key: str) -> str:
            return self._d[key]

        def __iter__(self):  # type: ignore[no-untyped-def]
            return iter(self._d)

        def __len__(self) -> int:
            return len(self._d)

    assert ClientConfig.from_env(environ=Env({"ANARCHY_EVENTS_LIMIT": "10"})).events.limit == 10
