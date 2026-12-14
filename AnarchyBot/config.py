"""Validated, immutable configuration for :class:`~AnarchyBot.AsyncAnarchyClient` and friends.

Every model in this module is a *frozen* pydantic v2 model (``extra="forbid"``) with documented
defaults.
Derive variants with :meth:`model_copy` - it **re-validates** (including the cross-section network
policy of
:class:`ClientConfig`), unlike stock pydantic where ``model_copy(update=...)`` skips validation.

Design rules:

* Construction errors are always :class:`~AnarchyBot.exceptions.ConfigurationError`; the message
  names the
  offending field but **never echoes the offending value** (it could be a secret).
* Environment variables are read **only** by :meth:`ClientConfig.from_env`, which you must call
  explicitly.
  The bot token is never part of the configuration (see :mod:`AnarchyBot.auth`).
* Networking changes that could redirect credentials or traffic (custom ``base_url``, proxy, plain
  ``http://``,
  disabled/custom TLS verification) are rejected unless a *trusted administrator* opted in in code
  via
  :class:`NetworkConfig`.
* Mapping fields are stored as read-only ``dict`` subclasses so a "frozen" config really is
  immutable.

See ``docs/configuration.md`` for every field, default and preset.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping, Sequence
from typing import TYPE_CHECKING, Annotated, Any, Literal, NoReturn, Self, TypeVar, cast
from urllib.parse import urlsplit

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    SecretStr,
    field_validator,
    model_validator,
)
from pydantic import (
    ValidationError as _PydanticValidationError,
)

from AnarchyBot.constants import API_PREFIX, DEFAULT_BASE_URL, Limits
from AnarchyBot.exceptions import ConfigurationError
from AnarchyBot.utils.redact import REDACTED

__all__ = [
    "CircuitBreakerConfig",
    "ClientConfig",
    "EventConfig",
    "HTTPConfig",
    "LiveConfig",
    "LoggingConfig",
    "NetworkConfig",
    "RateLimitConfig",
    "RetryConfig",
    "RuleOverride",
    "SecretStr",
    "StorageConfig",
    "WebhookConfig",
]

_V = TypeVar("_V")

# --------------------------------------------------------------------------- helpers

PositiveFloat = Annotated[float, Field(gt=0, allow_inf_nan=False)]
NonNegativeFloat = Annotated[float, Field(ge=0, allow_inf_nan=False)]
"""Finite float constraints (``nan``/``inf`` are never valid timeouts)."""

_RESERVED_HEADERS = frozenset(
    {
        "authorization",
        "proxy-authorization",
        "content-type",
        "content-length",
        "content-encoding",
        "idempotency-key",
        "host",
        "cookie",
        "transfer-encoding",
        "connection",
        "upgrade",
        "te",
        "trailer",
    }
)
_HEADER_NAME_RE = re.compile(r"^[!#$%&'*+\-.^_`|~0-9A-Za-z]{1,128}\Z")
_EVENT_TYPE_RE = re.compile(r"^[A-Za-z0-9_.\-]{1,64}\Z")
_RULE_NAME_RE = re.compile(r"^[a-z][a-z0-9\-]{0,63}\Z")
_NAMESPACE_RE = re.compile(r"^[A-Za-z0-9_.\-]{1,64}\Z")
_LOGGER_NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*(\.[A-Za-z_][A-Za-z0-9_]*)*\Z")
_DEFAULT_PORTS = {"http": 80, "https": 443}


class _FrozenDict(dict[str, _V]):
    """A ``dict`` that refuses mutation (so frozen models stay deeply immutable and hashable).

    It *is* a ``dict`` subclass because pydantic can only serialize real dicts.
    """

    __slots__ = ()

    def __setitem__(self, key: str, value: _V) -> NoReturn:
        raise TypeError("this mapping is immutable")

    def __delitem__(self, key: str) -> NoReturn:
        raise TypeError("this mapping is immutable")

    def __ior__(self, other: Any) -> NoReturn:  # type: ignore[misc]
        raise TypeError("this mapping is immutable")

    def clear(self) -> NoReturn:
        raise TypeError("this mapping is immutable")

    def pop(self, *args: Any, **kwargs: Any) -> NoReturn:
        raise TypeError("this mapping is immutable")

    def popitem(self) -> NoReturn:
        raise TypeError("this mapping is immutable")

    def setdefault(self, *args: Any, **kwargs: Any) -> NoReturn:
        raise TypeError("this mapping is immutable")

    def update(self, *args: Any, **kwargs: Any) -> NoReturn:
        raise TypeError("this mapping is immutable")

    def __hash__(self) -> int:  # type: ignore[override]
        return hash(frozenset(self.items()))

    def __reduce__(self) -> tuple[Any, ...]:
        return (type(self), (dict(self),))

    def __copy__(self) -> Self:
        return self

    def __deepcopy__(self, memo: dict[int, Any]) -> Self:
        return self


def _format_errors(model: str, exc: _PydanticValidationError) -> str:
    """Render pydantic errors without echoing any input value (inputs may be secrets)."""
    parts: list[str] = []
    for err in exc.errors(include_url=False, include_context=False, include_input=False):
        loc = ".".join(str(p) for p in err["loc"])
        msg = str(err["msg"]).removeprefix("Value error, ")
        parts.append(f"{loc}: {msg}" if loc else msg)
    return f"invalid {model}: " + "; ".join(parts)


class _ConfigModel(BaseModel):
    """Base for all configuration sections."""

    model_config = ConfigDict(frozen=True, extra="forbid", protected_namespaces=())

    if not TYPE_CHECKING:
        # Hidden from type checkers so the pydantic plugin keeps the typed, field-based init.
        # pydantic calls a custom ``__init__`` for ``model_validate``, nested models and JSON too,
        # and (unlike a ``wrap`` model validator) it also sees errors raised by subclass ``after``
        # validators.
        def __init__(self, /, **data: Any) -> None:
            try:
                super().__init__(**data)
            except _PydanticValidationError as exc:
                # ``from None``: the pydantic exception text contains the rejected input values.
                raise ConfigurationError(_format_errors(type(self).__name__, exc)) from None

    def model_copy(self, *, update: Mapping[str, Any] | None = None, deep: bool = False) -> Self:
        """Copy, optionally applying ``update``; **the result is re-validated** (unlike stock
        pydantic)."""
        base = super().model_copy(deep=deep)
        if not update:
            return base
        unknown = set(update) - set(type(self).model_fields)
        if unknown:
            raise ConfigurationError(
                f"invalid {type(self).__name__}: unknown field(s): {', '.join(sorted(unknown))}"
            )
        data = {name: getattr(base, name) for name in type(self).model_fields}
        data.update(update)
        return type(self)(**data)

    def safe_dump(self) -> dict[str, Any]:
        """A JSON-friendly ``dict`` of this config with every secret replaced by ``"***"``."""
        return {str(key): _mask(value) for key, value in self.model_dump().items()}


def _mask(value: object) -> object:
    if isinstance(value, SecretStr):
        return REDACTED
    if isinstance(value, Mapping):
        mapping = cast("Mapping[object, object]", value)
        return {str(k): _mask(v) for k, v in mapping.items()}
    if isinstance(value, (tuple, list, set, frozenset)):
        items = cast("Iterable[object]", value)
        return [_mask(v) for v in items]
    return value


def _normalize_origin(value: str) -> str:
    """Validate and normalize ``scheme://host[:port]``; reject paths, query, userinfo and
    whitespace."""
    if value != value.strip() or any(
        ch.isspace() or ord(ch) < 0x20 or ord(ch) == 0x7F for ch in value
    ):
        raise ValueError("base_url must not contain whitespace or control characters")
    try:
        parts = urlsplit(value)
        port = parts.port
    except ValueError:
        raise ValueError("base_url is not a valid URL") from None
    scheme = parts.scheme.lower()
    if scheme not in _DEFAULT_PORTS:
        raise ValueError("base_url must use the http or https scheme")
    if not parts.hostname:
        raise ValueError("base_url must include a host")
    if parts.username is not None or parts.password is not None:
        raise ValueError("base_url must not contain credentials")
    if parts.path not in ("", "/") or parts.query or parts.fragment:
        raise ValueError(f"base_url must be an origin only (the SDK appends {API_PREFIX})")
    host = parts.hostname.lower()
    if ":" in host:  # IPv6 literal
        host = f"[{host}]"
    if port is not None and port != _DEFAULT_PORTS[scheme]:
        host = f"{host}:{port}"
    return f"{scheme}://{host}"


_OFFICIAL_ORIGIN = _normalize_origin(DEFAULT_BASE_URL)


def _check_secret_url(
    secret: SecretStr | None, schemes: frozenset[str], what: str
) -> SecretStr | None:
    """Validate a URL held in a ``SecretStr`` without ever putting it into an error message."""
    if secret is None:
        return None
    raw = secret.get_secret_value()
    if not raw or any(ch.isspace() or ord(ch) < 0x20 or ord(ch) == 0x7F for ch in raw):
        raise ValueError(f"{what} must be a URL without whitespace or control characters")
    try:
        parts = urlsplit(raw)
        _ = parts.port
    except ValueError:
        raise ValueError(f"{what} is not a valid URL") from None
    if parts.scheme.lower() not in schemes or not parts.hostname:
        raise ValueError(
            f"{what} must have a host and one of the schemes: {', '.join(sorted(schemes))}"
        )
    return secret


# --------------------------------------------------------------------------- HTTP


class HTTPConfig(_ConfigModel):
    """HTTP transport settings (one connection pool per client).

    ``base_url`` is the API *origin*; the SDK appends :data:`~AnarchyBot.constants.API_PREFIX`.
    Changing it away from the official origin needs :class:`NetworkConfig` approval (enforced by
    :class:`ClientConfig`).
    """

    base_url: str = DEFAULT_BASE_URL
    connect_timeout: Annotated[float, Field(gt=0, le=3600, allow_inf_nan=False)] = 5.0
    read_timeout: Annotated[float, Field(gt=0, le=3600, allow_inf_nan=False)] = 30.0
    write_timeout: Annotated[float, Field(gt=0, le=3600, allow_inf_nan=False)] = 30.0
    pool_timeout: Annotated[float, Field(gt=0, le=3600, allow_inf_nan=False)] = 5.0
    long_poll_margin: Annotated[float, Field(gt=0, le=3600, allow_inf_nan=False)] = 10.0
    """Read timeout of ``GET /events`` is ``wait + long_poll_margin`` seconds."""
    total_timeout: Annotated[float, Field(gt=0, le=86_400, allow_inf_nan=False)] | None = 120.0
    """Ceiling for one *logical* request including retries and rate-limit waits (``None`` =
    unlimited)."""
    max_connections: Annotated[int, Field(ge=1, le=10_000)] = 100
    max_keepalive_connections: Annotated[int, Field(ge=0, le=10_000)] = 20
    keepalive_expiry: Annotated[float, Field(gt=0, le=3600, allow_inf_nan=False)] = 30.0
    http2: bool = False
    """HTTP/2 needs the optional ``h2`` package (``pip install "anarchy-bot-sdk[http2]"``)."""
    verify_tls: bool | str = True
    """``True`` verifies certificates; a ``str`` is a CA-bundle path (needs admin approval);
    ``False`` is
    only possible with ``NetworkConfig(admin_approved=True, allow_insecure_tls=True)``."""
    max_response_bytes: Annotated[int, Field(ge=1024, le=64 * 1024 * 1024)] = 4 * 1024 * 1024
    max_concurrency: Annotated[int, Field(ge=1, le=10_000)] = 64
    """Bounded number of in-flight requests per client."""
    user_agent: str | None = None
    """``None`` → ``anarchy-bot-sdk/<version> (unofficial)``."""
    extra_headers: Mapping[str, str] = Field(default_factory=dict, validate_default=True)
    """Extra headers for every request; may not override authentication/framing headers."""

    @field_validator("base_url")
    @classmethod
    def _validate_base_url(cls, value: str) -> str:
        return _normalize_origin(value)

    @field_validator("verify_tls")
    @classmethod
    def _validate_verify_tls(cls, value: bool | str) -> bool | str:
        if isinstance(value, str) and (not value.strip() or "\x00" in value or len(value) > 4096):
            raise ValueError("verify_tls must be a bool or a non-empty CA bundle path")
        return value

    @field_validator("user_agent")
    @classmethod
    def _validate_user_agent(cls, value: str | None) -> str | None:
        if value is None:
            return None
        if not value or len(value) > 256 or any(not 0x20 <= ord(c) < 0x7F for c in value):
            raise ValueError("user_agent must be 1-256 printable ASCII characters")
        return value

    @field_validator("extra_headers")
    @classmethod
    def _validate_extra_headers(cls, value: Mapping[str, str]) -> Mapping[str, str]:
        seen: set[str] = set()
        for name, val in value.items():
            lowered = name.lower()
            if not _HEADER_NAME_RE.match(name):
                raise ValueError("extra_headers contains an invalid header name")
            if lowered in _RESERVED_HEADERS:
                raise ValueError(f"extra_headers may not set the reserved header {lowered!r}")
            if lowered in seen:
                raise ValueError(f"extra_headers contains {lowered!r} more than once")
            seen.add(lowered)
            if any(not (0x20 <= ord(c) < 0x7F or c == "\t") for c in val):
                raise ValueError(
                    f"extra_headers[{lowered!r}] has an invalid value (CR/LF/control/non-ASCII)"
                )
        return _FrozenDict(value)

    @model_validator(mode="after")
    def _check_pool(self) -> Self:
        if self.max_keepalive_connections > self.max_connections:
            raise ValueError("max_keepalive_connections must be <= max_connections")
        return self

    @property
    def api_base_url(self) -> str:
        """Origin plus API prefix, e.g. ``https://api.anarchyapps.org/bot-api/v1``."""
        return f"{self.base_url}{API_PREFIX}"

    def long_poll_read_timeout(self, wait: int) -> float:
        """Read timeout to use for a long-poll of ``wait`` seconds."""
        return float(wait) + self.long_poll_margin


# --------------------------------------------------------------------------- network policy


class NetworkConfig(_ConfigModel):
    """Administrator-approved networking policy.

    Anything that changes *where* credentials and traffic go requires ``admin_approved=True``
    **and** the
    specific ``allow_*`` flag (or ``proxy_url``). ``admin_approved`` must be set by trusted
    application code;
    :meth:`ClientConfig.from_env` never sets it unless called with ``allow_network_from_env=True``.
    The SDK never rotates proxies and quotas are enforced regardless of the proxy.
    """

    admin_approved: bool = False
    proxy_url: SecretStr | None = None
    """``http(s)://`` or ``socks5(h)://`` proxy (credentials allowed, never shown in repr/logs)."""
    allow_custom_base_url: bool = False
    allow_insecure_http: bool = False
    allow_insecure_tls: bool = False

    @field_validator("proxy_url")
    @classmethod
    def _validate_proxy(cls, value: SecretStr | None) -> SecretStr | None:
        return _check_secret_url(
            value, frozenset({"http", "https", "socks5", "socks5h"}), "proxy_url"
        )

    @model_validator(mode="after")
    def _require_admin(self) -> Self:
        wants = [
            name
            for name, on in (
                ("proxy_url", self.proxy_url is not None),
                ("allow_custom_base_url", self.allow_custom_base_url),
                ("allow_insecure_http", self.allow_insecure_http),
                ("allow_insecure_tls", self.allow_insecure_tls),
            )
            if on
        ]
        if wants and not self.admin_approved:
            raise ValueError(
                f"{', '.join(wants)} require admin_approved=True "
                "(set by trusted application code, never by end users)"
            )
        return self


# --------------------------------------------------------------------------- retry


class CircuitBreakerConfig(_ConfigModel):
    """Optional circuit breaker; it never hides persistent failures (``CircuitOpenError`` chains
    the cause)."""

    failure_threshold: Annotated[int, Field(ge=1, le=10_000)] = 5
    recovery_timeout: PositiveFloat = 30.0
    half_open_max_calls: Annotated[int, Field(ge=1, le=1000)] = 1


class RetryConfig(_ConfigModel):
    """Retry policy (architecture §4.6.1 lists what is retried per request safety class)."""

    max_attempts: Annotated[int, Field(ge=1, le=100)] = 3
    """Total attempts including the first one (``1`` disables retries)."""
    base_delay: NonNegativeFloat = 0.5
    max_delay: NonNegativeFloat = 30.0
    multiplier: Annotated[float, Field(ge=1, le=100, allow_inf_nan=False)] = 2.0
    jitter: Literal["none", "full", "equal"] = "full"
    max_elapsed: PositiveFloat = 60.0
    """Maximum total time spent on one logical request including waits."""
    max_retry_after: NonNegativeFloat = 60.0
    """A ``Retry-After`` above this makes the call fail instead of sleeping."""
    retry_reads: bool = True
    retry_unsafe_on_503: bool = False
    """Retry a bare 503 on requests without any idempotency guarantee (may duplicate the effect)."""
    allow_retry_beyond_dedup: bool = False
    """Allow retrying a keyed send after the 10-minute server dedup window elapsed (may
    duplicate)."""
    circuit_breaker: CircuitBreakerConfig | None = None

    @model_validator(mode="after")
    def _check_delays(self) -> Self:
        if self.max_delay < self.base_delay:
            raise ValueError("max_delay must be >= base_delay")
        return self


# --------------------------------------------------------------------------- rate limits


class RuleOverride(_ConfigModel):
    """Local override of one upstream rate rule. The server stays authoritative: raising a value
    here does
    **not** raise the server's limit; use overrides to leave headroom or to follow an upstream
    change."""

    burst: Annotated[int, Field(ge=1, le=1_000_000)] | None = None
    refill_interval: Annotated[float, Field(gt=0, allow_inf_nan=False)] | None = None
    """Seconds per refilled token (the upstream ``1 / 2 s`` is ``2.0``)."""
    window_cap: Annotated[int, Field(ge=1, le=100_000_000)] | None = None


class RateLimitConfig(_ConfigModel):
    """Client-side rate limiting (the server's 429 always wins)."""

    enabled: bool = True
    max_wait: NonNegativeFloat = 30.0
    """Maximum time one call may wait for quota before ``RateLimitWaitTimeoutError``."""
    max_queue: Annotated[int, Field(ge=1, le=1_000_000)] = 1000
    """Maximum number of waiters before ``RateLimitQueueFullError``."""
    include_ip_rule: bool = True
    """Also account the per-address ``bot-api-ip`` rule (shared via an ``IPCoordinator``)."""
    rule_overrides: Mapping[str, RuleOverride] = Field(default_factory=dict, validate_default=True)

    @field_validator("rule_overrides")
    @classmethod
    def _validate_overrides(cls, value: Mapping[str, RuleOverride]) -> Mapping[str, RuleOverride]:
        for name in value:
            if not _RULE_NAME_RE.match(name):
                raise ValueError(
                    "rule_overrides keys must look like 'bot-send' (lowercase letters, digits, '-')"
                )
        return _FrozenDict(value)


# --------------------------------------------------------------------------- events / webhook


class EventConfig(_ConfigModel):
    """Polling, dispatching and de-duplication settings."""

    wait: Annotated[int, Field(ge=0, le=Limits.LONG_POLL_MAX_S)] = Limits.LONG_POLL_MAX_S
    limit: Annotated[int, Field(ge=1, le=Limits.EVENTS_PAGE_MAX)] = Limits.EVENTS_PAGE_DEFAULT
    types: tuple[str, ...] = ()
    """Event-type filter sent as ``types=`` (empty = all). Unknown types are allowed (forward
    compatible)."""
    idle_pause_min: Annotated[float, Field(ge=1.0, le=3600, allow_inf_nan=False)] = 1.0
    """Pause after an *empty page that came back in under 1 s* (upstream: never poll in a tight
    loop)."""
    idle_pause_max: Annotated[float, Field(ge=1.0, le=3600, allow_inf_nan=False)] = 2.0
    error_backoff_initial: PositiveFloat = 1.0
    error_backoff_max: PositiveFloat = 30.0
    queue_size: Annotated[int, Field(ge=1, le=1_000_000)] = 1000
    concurrency: Annotated[int, Field(ge=1, le=1024)] = 8
    ordered_per_thread: bool = True
    dedup_capacity: Annotated[int, Field(ge=1, le=100_000_000)] = 10_000
    dedup_ttl: PositiveFloat = 86_400.0
    ack: Literal["after_handle", "on_enqueue"] = "after_handle"
    """When the polling cursor advances: after the handler finished, or once the event is queued."""
    handler_timeout: PositiveFloat | None = 60.0

    @field_validator("types")
    @classmethod
    def _validate_types(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        if len(value) > 64:
            raise ValueError("at most 64 event types may be filtered")
        for item in value:
            if not _EVENT_TYPE_RE.match(item):
                raise ValueError("event types may only contain letters, digits, '.', '_' and '-'")
        if len(set(value)) != len(value):
            raise ValueError("event types must be unique")
        return value

    @model_validator(mode="after")
    def _check_ranges(self) -> Self:
        if self.idle_pause_max < self.idle_pause_min:
            raise ValueError("idle_pause_max must be >= idle_pause_min")
        if self.error_backoff_max < self.error_backoff_initial:
            raise ValueError("error_backoff_max must be >= error_backoff_initial")
        return self


class WebhookConfig(_ConfigModel):
    """Webhook receiving settings. ``secrets`` holds several values to support secret rotation."""

    tolerance_seconds: Annotated[int, Field(ge=1, le=Limits.SIGNATURE_TOLERANCE_S)] = (
        Limits.SIGNATURE_TOLERANCE_S
    )
    """Maximum age (and future skew) of ``X-Anarchy-Bot-Timestamp``; capped at the upstream 5
    minutes."""
    max_body_bytes: Annotated[int, Field(ge=1024, le=Limits.REQUEST_MAX_BYTES)] = 262_144
    secrets: tuple[SecretStr, ...] = ()
    require_https_proxy_header: bool = False
    """Receivers behind a TLS-terminating proxy: require ``X-Forwarded-Proto: https`` on every
    delivery."""

    @field_validator("secrets")
    @classmethod
    def _validate_secrets(cls, value: tuple[SecretStr, ...]) -> tuple[SecretStr, ...]:
        raws = [s.get_secret_value() for s in value]
        for raw in raws:
            if not raw or len(raw) > 512 or any(not 0x21 <= ord(c) < 0x7F for c in raw):
                raise ValueError(
                    "webhook secrets must be 1-512 printable ASCII characters without whitespace"
                )
        if len(set(raws)) != len(raws):
            raise ValueError("webhook secrets must be unique")
        return value


# ------------------------------------------------------------------------- logging / live / storage


class LoggingConfig(_ConfigModel):
    """Logging behaviour. The SDK never configures global logging; this only sets the level of its
    own logger."""

    level: Literal["DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"] = "WARNING"
    logger_name: str = "AnarchyBot"
    log_content: bool = False
    """Allow chat message content in log records (off by default: content is personal data)."""

    @field_validator("level", mode="before")
    @classmethod
    def _upper(cls, value: Any) -> Any:
        return value.strip().upper() if isinstance(value, str) else value

    @field_validator("logger_name")
    @classmethod
    def _validate_logger(cls, value: str) -> str:
        if len(value) > 128 or not _LOGGER_NAME_RE.match(value):
            raise ValueError("logger_name must be a dotted Python identifier")
        return value


class LiveConfig(_ConfigModel):
    """Community live-room settings (needs the ``live`` extra at runtime)."""

    max_rooms: Annotated[int, Field(ge=1, le=Limits.ROOMS_MAX)] = Limits.ROOMS_MAX
    grant_safety_margin: Annotated[
        float, Field(ge=0, lt=Limits.LIVE_GRANT_TTL_S, allow_inf_nan=False)
    ] = 10.0
    """Seconds before a grant's 60 s expiry after which it is considered unusable."""
    ready_timeout: PositiveFloat = 30.0
    ffmpeg_path: str | None = None
    sample_rate: Annotated[int, Field(ge=8000, le=192_000)] = 48_000
    channels: Literal[1, 2] = 1
    frame_ms: Literal[10, 20, 30, 40, 60] = 20

    @field_validator("ffmpeg_path")
    @classmethod
    def _validate_ffmpeg(cls, value: str | None) -> str | None:
        if value is None:
            return None
        if (
            not value.strip()
            or len(value) > 1024
            or any(ord(c) < 0x20 or ord(c) == 0x7F for c in value)
        ):
            raise ValueError("ffmpeg_path must be a non-empty path without control characters")
        return value


class StorageConfig(_ConfigModel):
    """Which storage backend holds cursors, de-duplication state and (optionally) rate-limit
    state."""

    backend: Literal["memory", "sqlite", "redis"] = "memory"
    namespace_prefix: str = "anarchy"
    """Prefix of every persisted key; keys are further namespaced by the *verified bot id*."""
    sqlite_path: str | None = None
    redis_url: SecretStr | None = None

    @field_validator("namespace_prefix")
    @classmethod
    def _validate_prefix(cls, value: str) -> str:
        if not _NAMESPACE_RE.match(value):
            raise ValueError(
                "namespace_prefix must be 1-64 characters of letters, digits, '.', '_' or '-'"
            )
        return value

    @field_validator("sqlite_path")
    @classmethod
    def _validate_sqlite(cls, value: str | None) -> str | None:
        if value is None:
            return None
        if not value.strip() or len(value) > 4096 or "\x00" in value:
            raise ValueError("sqlite_path must be a non-empty path")
        return value

    @field_validator("redis_url")
    @classmethod
    def _validate_redis(cls, value: SecretStr | None) -> SecretStr | None:
        return _check_secret_url(value, frozenset({"redis", "rediss", "unix"}), "redis_url")

    @model_validator(mode="after")
    def _check_backend(self) -> Self:
        if self.backend == "sqlite" and self.sqlite_path is None:
            raise ValueError("backend='sqlite' requires sqlite_path")
        if self.backend == "redis" and self.redis_url is None:
            raise ValueError("backend='redis' requires redis_url")
        if self.backend != "sqlite" and self.sqlite_path is not None:
            raise ValueError("sqlite_path is only valid with backend='sqlite'")
        if self.backend != "redis" and self.redis_url is not None:
            raise ValueError("redis_url is only valid with backend='redis'")
        return self


# --------------------------------------------------------------------------- aggregate

_SectionInput = _ConfigModel | Mapping[str, Any] | None

# Environment-variable layout: ``<prefix><SECTION>_<FIELD>``. Fields not listed here are *not*
# settable from the
# environment (complex values, or security-sensitive: base_url/proxy go through
# ``allow_network_from_env``).
_ENV_SECTIONS: dict[str, tuple[str, type[_ConfigModel], frozenset[str]]] = {
    "HTTP": ("http", HTTPConfig, frozenset({"base_url", "verify_tls", "extra_headers"})),
    "RETRY": ("retry", RetryConfig, frozenset({"circuit_breaker"})),
    "RATE_LIMIT": ("rate_limit", RateLimitConfig, frozenset({"rule_overrides"})),
    "EVENTS": ("events", EventConfig, frozenset()),
    "WEBHOOK": ("webhook", WebhookConfig, frozenset()),
    "LOGGING": ("logging", LoggingConfig, frozenset()),
    "LIVE": ("live", LiveConfig, frozenset()),
    "STORAGE": ("storage", StorageConfig, frozenset()),
}
_ENV_TUPLE_FIELDS = frozenset({("events", "types"), ("webhook", "secrets")})
_ENV_NULLABLE_NUMBERS = frozenset({("http", "total_timeout"), ("events", "handler_timeout")})


class ClientConfig(_ConfigModel):
    """Complete client configuration. Every section has safe defaults; ``ClientConfig()`` is
    valid."""

    http: HTTPConfig = Field(default_factory=HTTPConfig)
    network: NetworkConfig = Field(default_factory=NetworkConfig)
    retry: RetryConfig = Field(default_factory=RetryConfig)
    rate_limit: RateLimitConfig = Field(default_factory=RateLimitConfig)
    events: EventConfig = Field(default_factory=EventConfig)
    webhook: WebhookConfig = Field(default_factory=WebhookConfig)
    logging: LoggingConfig = Field(default_factory=LoggingConfig)
    live: LiveConfig = Field(default_factory=LiveConfig)
    storage: StorageConfig = Field(default_factory=StorageConfig)

    def _network_policy_violation(self) -> str | None:  # noqa: PLR0911 - a flat policy table
        """Why this configuration is not allowed to open real connections, or ``None``.

        Works on *unvalidated* instances too (``model_construct`` skips every validator), so it
        re-normalises ``base_url`` instead of trusting the stored text. Messages never contain secret
        values (the proxy URL in particular)."""
        net = self.network
        try:
            origin = _normalize_origin(self.http.base_url)
        except ValueError:
            return "http.base_url is not a valid origin"
        if origin != _OFFICIAL_ORIGIN and not (net.admin_approved and net.allow_custom_base_url):
            return (
                "http.base_url differs from the official API origin: this requires "
                "network.admin_approved=True and network.allow_custom_base_url=True"
            )
        if origin.startswith("http://") and not (net.admin_approved and net.allow_insecure_http):
            return (
                "plain http:// is only allowed with network.admin_approved=True "
                "and network.allow_insecure_http=True"
            )
        verify = self.http.verify_tls
        if verify is False and not (net.admin_approved and net.allow_insecure_tls):
            return (
                "http.verify_tls=False requires network.admin_approved=True "
                "and network.allow_insecure_tls=True"
            )
        if isinstance(verify, str) and not net.admin_approved:
            return (
                "a custom CA bundle (http.verify_tls=<path>) requires network.admin_approved=True"
            )
        if net.proxy_url is not None and not net.admin_approved:
            return "network.proxy_url requires network.admin_approved=True"
        return None

    @model_validator(mode="after")
    def _enforce_network_policy(self) -> Self:
        violation = self._network_policy_violation()
        if violation is not None:
            raise ValueError(violation)
        return self

    def check_network_policy(self) -> None:
        """Re-verify the administrator network policy; raise :class:`ConfigurationError` if violated.

        Construction already enforces it, but pydantic's ``model_construct`` bypasses validators. The
        transports call this before opening real sockets so a bot token can never be sent to an
        unapproved origin, over plain http, through an unapproved proxy or with TLS verification
        switched off, however the configuration object was assembled."""
        violation = self._network_policy_violation()
        if violation is not None:
            raise ConfigurationError(violation)

    # ------------------------------------------------------------------ presets

    @classmethod
    def development(cls, *, local_base_url: str | None = None) -> Self:
        """Local development bot: verbose logs, short retry budget, small queues, in-memory state.

        ``local_base_url`` (e.g. ``"http://127.0.0.1:8080"`` for a mock server) is an explicit,
        code-level
        administrator decision: it switches on the matching ``NetworkConfig`` flags.
        """
        http = HTTPConfig(total_timeout=60.0)
        network = NetworkConfig()
        if local_base_url is not None:
            http = http.model_copy(update={"base_url": local_base_url})
            network = NetworkConfig(
                admin_approved=True,
                allow_custom_base_url=True,
                allow_insecure_http=_normalize_origin(local_base_url).startswith("http://"),
            )
        return cls(
            http=http,
            network=network,
            retry=RetryConfig(max_attempts=2, max_elapsed=30.0),
            events=EventConfig(
                concurrency=2, queue_size=200, dedup_capacity=1000, handler_timeout=30.0
            ),
            logging=LoggingConfig(level="DEBUG"),
        )

    @classmethod
    def production_webhook(
        cls,
        *,
        secrets: Sequence[str | SecretStr] = (),
        redis_url: str | SecretStr | None = None,
    ) -> Self:
        """Production webhook bot: INFO logs, wider dispatch, strict 5-minute signature tolerance.

        Pass ``redis_url`` so de-duplication is durable and shared by all receiver replicas;
        without it the
        in-memory store only protects one process. ``secrets`` may hold several values for rotation.
        """
        return cls(
            logging=LoggingConfig(level="INFO"),
            retry=RetryConfig(max_elapsed=45.0),
            events=EventConfig(concurrency=16, queue_size=2000),
            webhook=WebhookConfig(secrets=tuple(_as_secret(s) for s in secrets)),
            storage=_redis_storage(redis_url),
        )

    @classmethod
    def docker_worker(cls, *, sqlite_path: str = "/data/anarchy-bot.sqlite3") -> Self:
        """Independent container running one bot: small pool, INFO logs, cursor/dedup persisted to
        SQLite.

        Mount a volume at the directory of ``sqlite_path`` or the cursor is lost with the container.
        """
        return cls(
            http=HTTPConfig(max_connections=20, max_keepalive_connections=10, max_concurrency=32),
            logging=LoggingConfig(level="INFO"),
            events=EventConfig(concurrency=8),
            storage=StorageConfig(backend="sqlite", sqlite_path=sqlite_path),
        )

    @classmethod
    def multi_bot(cls) -> Self:
        """Many bots in one process: each client gets a small pool and bounded queues.

        Share one ``IPCoordinator`` between the clients (``MultiBotManager`` does) so the
        per-address
        ``bot-api-ip`` quota is accounted once.
        """
        return cls(
            http=HTTPConfig(
                max_connections=20,
                max_keepalive_connections=5,
                keepalive_expiry=20.0,
                max_concurrency=16,
            ),
            rate_limit=RateLimitConfig(max_queue=200),
            events=EventConfig(concurrency=4, queue_size=500, dedup_capacity=5000),
        )

    @classmethod
    def distributed(cls, redis_url: str | SecretStr) -> Self:
        """Workers on several hosts: Redis for cursors, de-duplication and shared rate-limit
        state."""
        return cls(
            http=HTTPConfig(
                max_connections=20,
                max_keepalive_connections=5,
                keepalive_expiry=20.0,
                max_concurrency=16,
            ),
            rate_limit=RateLimitConfig(max_wait=60.0, max_queue=500),
            events=EventConfig(concurrency=8, queue_size=1000),
            logging=LoggingConfig(level="INFO"),
            storage=StorageConfig(backend="redis", redis_url=_as_secret(redis_url)),
        )

    # ---------------------------------------------------------------- environment (explicit opt-in)

    @classmethod
    def from_env(
        cls,
        prefix: str = "ANARCHY_",
        environ: Mapping[str, str] | None = None,
        *,
        allow_network_from_env: bool = False,
        strict: bool = False,
        http: _SectionInput = None,
        network: _SectionInput = None,
        retry: _SectionInput = None,
        rate_limit: _SectionInput = None,
        events: _SectionInput = None,
        webhook: _SectionInput = None,
        logging: _SectionInput = None,
        live: _SectionInput = None,
        storage: _SectionInput = None,
    ) -> Self:
        """Build a config from environment variables. **Nothing is read from the environment unless
        you call this.**

        Precedence: keyword section overrides > environment > defaults. A section passed as a model
        instance
        replaces that whole section (the environment is ignored for it); a section passed as a
        mapping is merged
        field-by-field on top of the environment values.

        Variable names are ``<prefix><SECTION>_<FIELD>`` (e.g. ``ANARCHY_HTTP_READ_TIMEOUT``,
        ``ANARCHY_EVENTS_TYPES=message,interaction``, ``ANARCHY_STORAGE_BACKEND=redis``).
        ``ANARCHY_WEBHOOK_SECRET``
        (single) and ``ANARCHY_WEBHOOK_SECRETS`` (comma separated) feed ``webhook.secrets``. The
        bot token is **not**
        read here (use ``EnvCredentialProvider``). ``ANARCHY_API`` (origin) and
        ``ANARCHY_PROXY_URL`` change where
        traffic goes, so they are refused (``ConfigurationError``) unless
        ``allow_network_from_env=True`` - a decision
        for the trusted administrator, never for end users. ``strict=True`` rejects unknown
        prefixed variables.
        """
        env = _environment(environ)
        data: dict[str, Any] = {}
        known: set[str] = {
            f"{prefix}API",
            f"{prefix}PROXY_URL",
            f"{prefix}BOT_TOKEN",
            f"{prefix}WEBHOOK_SECRET",
        }

        for section_env, (section, model, excluded) in _ENV_SECTIONS.items():
            values: dict[str, Any] = {}
            for field in model.model_fields:
                if field in excluded:
                    continue
                key = f"{prefix}{section_env}_{field.upper()}"
                known.add(key)
                parsed = _parse_env_value(section, field, env.get(key))
                if parsed is not _MISSING:
                    values[field] = parsed
            if section == "webhook":
                single = env.get(f"{prefix}WEBHOOK_SECRET", "")
                if single:
                    values["secrets"] = (single, *values.get("secrets", ()))
            if values:
                data[section] = values

        net_values = _network_from_env(prefix, env, allow_network_from_env)
        if net_values:
            data["network"] = net_values["network"]
            if "base_url" in net_values:
                data.setdefault("http", {})["base_url"] = net_values["base_url"]

        if strict:
            unknown = sorted(
                name
                for name in env
                if name.startswith(prefix)
                and name not in known
                and not name.startswith(f"{prefix}LIVE_TEST_")
            )
            if unknown:
                raise ConfigurationError(
                    f"unknown configuration environment variable(s): {', '.join(unknown)}"
                )

        overrides: dict[str, _SectionInput] = {
            "http": http,
            "network": network,
            "retry": retry,
            "rate_limit": rate_limit,
            "events": events,
            "webhook": webhook,
            "logging": logging,
            "live": live,
            "storage": storage,
        }
        for section, override in overrides.items():
            if override is None:
                continue
            if isinstance(override, _ConfigModel):
                data[section] = override
            else:
                data[section] = {**data.get(section, {}), **override}
        return cls(**data)


# --------------------------------------------------------------------------- env parsing internals

_MISSING: Any = object()


def _environment(environ: Mapping[str, str] | None) -> Mapping[str, str]:
    if environ is not None:
        return environ
    import os

    return os.environ


def _parse_env_value(section: str, field: str, raw: str | None) -> Any:
    if raw is None:
        return _MISSING
    text = raw.strip()
    if (section, field) in _ENV_TUPLE_FIELDS:
        return tuple(item.strip() for item in text.split(",") if item.strip())
    if not text:
        return _MISSING  # ``VAR=`` means "unset" (docker-compose / .env friendliness)
    if (section, field) in _ENV_NULLABLE_NUMBERS and text.lower() in {"none", "null"}:
        return None
    # pydantic lax mode converts numeric/bool strings ("25", "true", "0"); str/Literal stay as-is.
    return text


def _network_from_env(prefix: str, env: Mapping[str, str], allowed: bool) -> dict[str, Any]:
    api = env.get(f"{prefix}API", "").strip()
    proxy = env.get(f"{prefix}PROXY_URL", "").strip()
    origin = _normalize_origin(api) if api else None
    custom_base = origin is not None and origin != _OFFICIAL_ORIGIN
    if not custom_base and not proxy:
        return {}
    if not allowed:
        names = [
            n
            for n, on in ((f"{prefix}API", custom_base), (f"{prefix}PROXY_URL", bool(proxy)))
            if on
        ]
        raise ConfigurationError(
            f"{' and '.join(names)} change where traffic and credentials go and are only "
            "honoured with ClientConfig.from_env(..., allow_network_from_env=True) "
            "(trusted administrator decision)"
        )
    result: dict[str, Any] = {
        "network": {
            "admin_approved": True,
            "allow_custom_base_url": custom_base,
            "allow_insecure_http": bool(origin and origin.startswith("http://")),
            "proxy_url": SecretStr(proxy) if proxy else None,
        }
    }
    if origin is not None:
        result["base_url"] = origin
    return result


def _as_secret(value: str | SecretStr) -> SecretStr:
    return value if isinstance(value, SecretStr) else SecretStr(value)


def _redis_storage(redis_url: str | SecretStr | None) -> StorageConfig:
    if redis_url is None:
        return StorageConfig()
    return StorageConfig(backend="redis", redis_url=_as_secret(redis_url))
