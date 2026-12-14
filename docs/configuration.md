# Configuration reference

<!-- The field tables below were generated from the models; tests/unit/config/test_config_docs.py fails if a field or default drifts from the code. -->

All configuration is expressed with **frozen, validated pydantic models** (`extra="forbid"`). Every default below is the real default of the model. Invalid values raise `AnarchyBot.exceptions.ConfigurationError`; its message names the field but **never echoes the value** (it could be a secret).

```python
from AnarchyBot.config import ClientConfig, HTTPConfig, RetryConfig

config = ClientConfig(http=HTTPConfig(read_timeout=20.0), retry=RetryConfig(max_attempts=5))
tuned = config.model_copy(update={"retry": RetryConfig(max_attempts=2)})  # re-validated!
print(config.safe_dump())  # JSON-friendly, every secret shown as "***"
```

## How configuration is resolved (precedence)

1. **Constructor arguments always win.** `ClientConfig(...)` and `ClientConfig.from_env(..., http=...)` use exactly what you pass.
2. **The environment is opt-in.** Nothing reads environment variables unless you call `ClientConfig.from_env()` (or build an `EnvCredentialProvider` for the token). `ClientConfig()` is independent of the environment, always.
3. **Defaults** fill whatever remains.

`from_env()` combines sources per section: a section passed as a **model instance** replaces that whole section (the environment is ignored for it); a section passed as a **mapping** is merged field-by-field on top of the environment values (`{"read_timeout": 20}` beats `ANARCHY_HTTP_READ_TIMEOUT`, other env values still apply). `model_copy(update=...)` applies *after* construction and re-validates the result (including the network policy) — unlike stock pydantic.

The **bot token is not part of the configuration**. Pass it to the client (`token=`/`credentials=`); see the Authentication guide. `from_env()` never reads it.

## Networking policy (trusted administrators only)

Settings that change *where traffic and credentials go* are rejected unless trusted application code opted in with `NetworkConfig(admin_approved=True, ...)` **and** the specific flag:

| You want | Required |
|---|---|
| non-official `http.base_url` (mock server, staging) | `admin_approved` + `allow_custom_base_url` |
| `http://` base URL | the above + `allow_insecure_http` |
| custom CA bundle (`http.verify_tls="/path/ca.pem"`) | `admin_approved` |
| disable TLS verification (`http.verify_tls=False`) | `admin_approved` + `allow_insecure_tls` |
| outbound proxy | `admin_approved` + `proxy_url` |

`localhost` is not special-cased. The check lives in `ClientConfig`, so it also guards `model_copy`. Quotas are enforced regardless of any proxy, and the SDK never rotates proxies to dodge limits.

## `http` — `HTTPConfig`

HTTP transport (one persistent connection pool per client).

| Field | Type | Default | Environment variable | Notes |
|---|---|---|---|---|
| `base_url` | `str` | `'https://api.anarchyapps.org'` | — | API **origin** only (no path). The SDK appends `/bot-api/v1`. Anything other than the official origin needs `network.allow_custom_base_url` + admin approval. Normalized (lower-case host, default port dropped, trailing `/` removed). |
| `connect_timeout` | `float` | `5.0` | `ANARCHY_HTTP_CONNECT_TIMEOUT` | Seconds to establish the TCP/TLS connection (0 < x ≤ 3600). |
| `read_timeout` | `float` | `30.0` | `ANARCHY_HTTP_READ_TIMEOUT` | Seconds to wait for response bytes (0 < x ≤ 3600). |
| `write_timeout` | `float` | `30.0` | `ANARCHY_HTTP_WRITE_TIMEOUT` | Seconds to send the request (0 < x ≤ 3600). |
| `pool_timeout` | `float` | `5.0` | `ANARCHY_HTTP_POOL_TIMEOUT` | Seconds to wait for a free pooled connection; exceeding it is a `RequestTimeoutError(phase='pool')`. |
| `long_poll_margin` | `float` | `10.0` | `ANARCHY_HTTP_LONG_POLL_MARGIN` | `GET /events?wait=N` uses a read timeout of `N + long_poll_margin`. |
| `total_timeout` | `float or None` | `120.0` | `ANARCHY_HTTP_TOTAL_TIMEOUT` | Ceiling for one *logical* request including retries and rate-limit waits. `None` = unlimited. |
| `max_connections` | `int` | `100` | `ANARCHY_HTTP_MAX_CONNECTIONS` | Pool size per client (1–10 000). |
| `max_keepalive_connections` | `int` | `20` | `ANARCHY_HTTP_MAX_KEEPALIVE_CONNECTIONS` | Idle connections kept open; must be ≤ `max_connections`. |
| `keepalive_expiry` | `float` | `30.0` | `ANARCHY_HTTP_KEEPALIVE_EXPIRY` | Seconds an idle connection is kept (0 < x ≤ 3600). |
| `http2` | `bool` | `False` | `ANARCHY_HTTP_HTTP2` | Needs the optional `h2` package: `pip install "anarchy-bot-sdk[http2]"`. |
| `verify_tls` | `bool or str` | `True` | — | `True` verifies certificates. A `str` is a CA-bundle path (needs `network.admin_approved`). `False` needs `admin_approved` + `allow_insecure_tls`. |
| `max_response_bytes` | `int` | `4194304` | `ANARCHY_HTTP_MAX_RESPONSE_BYTES` | Responses larger than this are aborted with `ProtocolError` while streaming (1 KiB – 64 MiB). |
| `max_concurrency` | `int` | `64` | `ANARCHY_HTTP_MAX_CONCURRENCY` | Bounded number of in-flight requests per client. |
| `user_agent` | `str or None` | `None` | `ANARCHY_HTTP_USER_AGENT` | `None` → `anarchy-bot-sdk/<version> (unofficial)`. 1–256 printable ASCII characters. |
| `extra_headers` | `Mapping[str, str]` | `{}` | — | Added to every request. May **not** set `Authorization`, `Proxy-Authorization`, `Content-Type`, `Content-Length`, `Content-Encoding`, `Idempotency-Key`, `Host`, `Cookie`, or hop-by-hop headers (case-insensitive). Values: printable ASCII/tab only (no CR/LF). Stored read-only. |

### Sharing one TLS context between clients

`AsyncAnarchyClient(..., tls_context=ctx)`, `AnarchyClient(..., tls_context=ctx)` and
`MultiBotManager(tls_context=ctx)` accept one `ssl.SSLContext` that many clients can share instead of each
building its own (measured: 100 clients take 21.7 s and +69.5 MB with private contexts, 0.043 s and
+2.8 MB with one shared context).

- The context must have `verify_mode == ssl.CERT_REQUIRED`, `check_hostname is True` and a minimum version of
  TLS 1.2 (what `ssl.create_default_context()` gives you). Anything weaker is a `ConfigurationError` unless
  `network.admin_approved=True` **and** `network.allow_insecure_tls=True`, which only trusted code may set.
- It cannot be combined with `http.verify_tls=False` or a CA-bundle path: configure trust on the context.
- The SDK never closes, mutates, logs or `repr`s it, and it is an ordinary object you own (never module state).
- Share it only between clients with the same `http.http2` setting (httpcore sets the ALPN list when it
  connects). It is ignored when an `httpx_transport` is injected (tests).
- Without the option, `http.verify_tls=True` keeps meaning "httpx's default context built with
  `trust_env=False`": the bundled `certifi` roots, never `SSL_CERT_FILE` / `SSL_CERT_DIR` from the environment.

## `network` — `NetworkConfig`

Administrator-approved networking policy. Nothing here can be turned on without `admin_approved=True`; `from_env()` never sets it unless you pass `allow_network_from_env=True`.

| Field | Type | Default | Environment variable | Notes |
|---|---|---|---|---|
| `admin_approved` | `bool` | `False` | — | Set **by trusted application code**. Required for every other field in this section. |
| `proxy_url` | `SecretStr or None` | `None` | — | `http(s)://` or `socks5(h)://` proxy; credentials allowed and never shown in repr/logs/dumps. A `socks5://` or `socks5h://` URL needs the `[socks]` extra (`pip install "anarchy-bot-sdk[socks]"`); both schemes make the proxy resolve the API host name (the SDK never resolves it locally). It carries the REST/HTTP traffic of that client only (not LiveKit audio, FFmpeg, Redis or your own webhook server). Quotas are enforced regardless of the proxy and the SDK never rotates proxies. |
| `allow_custom_base_url` | `bool` | `False` | — | Permit a non-official `http.base_url`. |
| `allow_insecure_http` | `bool` | `False` | — | Permit `http://` (never for production traffic carrying a real token). |
| `allow_insecure_tls` | `bool` | `False` | — | Permit `http.verify_tls=False`. |

## `retry` — `RetryConfig`

Retry policy. What is retried depends on the request's safety class (see [architecture](architecture.md) §4.6.1).

| Field | Type | Default | Environment variable | Notes |
|---|---|---|---|---|
| `max_attempts` | `int` | `3` | `ANARCHY_RETRY_MAX_ATTEMPTS` | Total attempts including the first (1–100). `1` disables retries. |
| `base_delay` | `float` | `0.5` | `ANARCHY_RETRY_BASE_DELAY` | Seconds before the first retry (exponential backoff). |
| `max_delay` | `float` | `30.0` | `ANARCHY_RETRY_MAX_DELAY` | Backoff cap in seconds; must be ≥ `base_delay`. |
| `multiplier` | `float` | `2.0` | `ANARCHY_RETRY_MULTIPLIER` | Backoff growth factor (1–100). |
| `jitter` | `'none' or 'full' or 'equal'` | `'full'` | `ANARCHY_RETRY_JITTER` | `none`, `full` (uniform 0..delay) or `equal` (delay/2 + uniform 0..delay/2). |
| `max_elapsed` | `float` | `60.0` | `ANARCHY_RETRY_MAX_ELAPSED` | Maximum total time spent on one logical request. |
| `max_retry_after` | `float` | `60.0` | `ANARCHY_RETRY_MAX_RETRY_AFTER` | A `Retry-After` above this makes the call fail instead of sleeping. |
| `retry_reads` | `bool` | `True` | `ANARCHY_RETRY_RETRY_READS` | Retry safe read requests on network errors / 429 / 5xx. |
| `retry_unsafe_on_503` | `bool` | `False` | `ANARCHY_RETRY_RETRY_UNSAFE_ON_503` | Retry a bare 503 on requests with **no** idempotency guarantee (may duplicate the effect). |
| `allow_retry_beyond_dedup` | `bool` | `False` | `ANARCHY_RETRY_ALLOW_RETRY_BEYOND_DEDUP` | Allow retrying a keyed send after the 10-minute server de-duplication window (may duplicate). |
| `circuit_breaker` | `CircuitBreakerConfig or None` | `None` | — | Optional circuit breaker (see below). Not settable from the environment. |

### `RetryConfig.circuit_breaker` — `CircuitBreakerConfig`

| Field | Default | Notes |
|---|---|---|
| `failure_threshold` | `5` | Consecutive failures that open the circuit. |
| `recovery_timeout` | `30.0` | Seconds before a half-open probe. |
| `half_open_max_calls` | `1` | Concurrent probes while half-open. |

The breaker never hides persistent failures: `CircuitOpenError` chains the last real cause.

## `rate_limit` — `RateLimitConfig`

Client-side rate limiting. The server is authoritative; this only avoids needless 429s.

| Field | Type | Default | Environment variable | Notes |
|---|---|---|---|---|
| `enabled` | `bool` | `True` | `ANARCHY_RATE_LIMIT_ENABLED` | Master switch for the client-side limiter (the server's 429 still applies). |
| `max_wait` | `float` | `30.0` | `ANARCHY_RATE_LIMIT_MAX_WAIT` | Longest a call may wait for quota → `RateLimitWaitTimeoutError`. |
| `max_queue` | `int` | `1000` | `ANARCHY_RATE_LIMIT_MAX_QUEUE` | Longest waiter queue → `RateLimitQueueFullError`. |
| `include_ip_rule` | `bool` | `True` | `ANARCHY_RATE_LIMIT_INCLUDE_IP_RULE` | Also account the per-address `bot-api-ip` rule (share one `IPCoordinator` between clients on one address). |
| `rule_overrides` | `Mapping[str, RuleOverride]` | `{}` | — | `{rule_name: RuleOverride(burst, refill_interval, window_cap)}`. Names look like `bot-send`. The server stays authoritative. Not settable from the environment. |

### `RuleOverride`

`burst: int | None`, `refill_interval: float | None` (seconds per token; upstream `1 / 2 s` is `2.0`), `window_cap: int | None`. All default to `None` (= keep the upstream value). Raising a value does **not** raise the server's limit.

## `events` — `EventConfig`

Polling, dispatching and de-duplication of events.

| Field | Type | Default | Environment variable | Notes |
|---|---|---|---|---|
| `wait` | `int` | `25` | `ANARCHY_EVENTS_WAIT` | Long-poll seconds, 0–25 (upstream maximum). |
| `limit` | `int` | `50` | `ANARCHY_EVENTS_LIMIT` | Events per page, 1–100 (upstream default 50). |
| `types` | `tuple[str, ...]` | `()` | `ANARCHY_EVENTS_TYPES` | Server-side event-type filter (empty = all). Unknown/future types are allowed. Env: comma separated. |
| `idle_pause_min` | `float` | `1.0` | `ANARCHY_EVENTS_IDLE_PAUSE_MIN` | Pause after an empty page that returned in under 1 s. Must be ≥ 1.0 so the SDK can never poll in a tight loop. |
| `idle_pause_max` | `float` | `2.0` | `ANARCHY_EVENTS_IDLE_PAUSE_MAX` | Upper bound of the (jittered) idle pause; ≥ `idle_pause_min`. |
| `error_backoff_initial` | `float` | `1.0` | `ANARCHY_EVENTS_ERROR_BACKOFF_INITIAL` | First pause after a polling error. |
| `error_backoff_max` | `float` | `30.0` | `ANARCHY_EVENTS_ERROR_BACKOFF_MAX` | Backoff ceiling after repeated polling errors; ≥ `error_backoff_initial`. |
| `queue_size` | `int` | `1000` | `ANARCHY_EVENTS_QUEUE_SIZE` | Bounded internal event queue (backpressure instead of unbounded memory). |
| `concurrency` | `int` | `8` | `ANARCHY_EVENTS_CONCURRENCY` | Maximum handlers running at once. |
| `ordered_per_thread` | `bool` | `True` | `ANARCHY_EVENTS_ORDERED_PER_THREAD` | Handle events of one chat strictly in order. |
| `dedup_capacity` | `int` | `10000` | `ANARCHY_EVENTS_DEDUP_CAPACITY` | Entries kept by the in-memory `eventId` de-duplicator. |
| `dedup_ttl` | `float` | `86400.0` | `ANARCHY_EVENTS_DEDUP_TTL` | Seconds an `eventId` is remembered (upstream queue keeps events 24 h). |
| `ack` | `'after_handle' or 'on_enqueue'` | `'after_handle'` | `ANARCHY_EVENTS_ACK` | `after_handle`: the cursor advances only after the handler finished. `on_enqueue`: as soon as the event is queued (at-most-once if the process dies). |
| `handler_timeout` | `float or None` | `60.0` | `ANARCHY_EVENTS_HANDLER_TIMEOUT` | Seconds a single handler may run; `None` = unlimited. |

## `webhook` — `WebhookConfig`

Webhook verification limits.

| Field | Type | Default | Environment variable | Notes |
|---|---|---|---|---|
| `tolerance_seconds` | `int` | `300` | `ANARCHY_WEBHOOK_TOLERANCE_SECONDS` | Maximum age/future skew of `X-Anarchy-Bot-Timestamp`; capped at the upstream 300 s. |
| `max_body_bytes` | `int` | `262144` | `ANARCHY_WEBHOOK_MAX_BODY_BYTES` | Requests with a larger body are rejected before verification (1 KiB – 1 MiB). |
| `secrets` | `tuple[SecretStr, ...]` | `()` | `ANARCHY_WEBHOOK_SECRETS` | One or more webhook secrets (several = rotation: any may verify). 1–512 printable ASCII chars, no whitespace, unique. Env: `WEBHOOK_SECRETS` (comma separated) and/or single `WEBHOOK_SECRET`. |
| `require_https_proxy_header` | `bool` | `False` | `ANARCHY_WEBHOOK_REQUIRE_HTTPS_PROXY_HEADER` | Behind a TLS-terminating proxy: require `X-Forwarded-Proto: https` on each delivery. |

## `logging` — `LoggingConfig`

Logging behaviour.

| Field | Type | Default | Environment variable | Notes |
|---|---|---|---|---|
| `level` | `'DEBUG' or 'INFO' or 'WARNING' or 'ERROR' or 'CRITICAL'` | `'WARNING'` | `ANARCHY_LOGGING_LEVEL` | `DEBUG`/`INFO`/`WARNING`/`ERROR`/`CRITICAL` (case-insensitive). Applies only to the SDK's own logger; the SDK never configures global logging. |
| `logger_name` | `str` | `'AnarchyBot'` | `ANARCHY_LOGGING_LOGGER_NAME` | Dotted Python logger name. |
| `log_content` | `bool` | `False` | `ANARCHY_LOGGING_LOG_CONTENT` | Allow chat message content in log records (personal data — keep off). |

## `live` — `LiveConfig`

Community live-room (LiveKit) settings; needs the `live` extra at runtime.

| Field | Type | Default | Environment variable | Notes |
|---|---|---|---|---|
| `max_rooms` | `int` | `3` | `ANARCHY_LIVE_MAX_ROOMS` | Rooms at once, 1–3 (upstream limit 3). |
| `grant_safety_margin` | `float` | `10.0` | `ANARCHY_LIVE_GRANT_SAFETY_MARGIN` | A 60 s LiveKit grant is considered unusable this many seconds before it expires (0 ≤ x < 60). |
| `ready_timeout` | `float` | `30.0` | `ANARCHY_LIVE_READY_TIMEOUT` | Seconds to wait for `room.ready` before giving up. |
| `ffmpeg_path` | `str or None` | `None` | `ANARCHY_LIVE_FFMPEG_PATH` | Path of the `ffmpeg` binary (executed without a shell). `None` = look up `ffmpeg` on `PATH`. |
| `sample_rate` | `int` | `48000` | `ANARCHY_LIVE_SAMPLE_RATE` | Published PCM sample rate in Hz (8 000–192 000). |
| `channels` | `1 or 2` | `1` | `ANARCHY_LIVE_CHANNELS` | `1` or `2`. |
| `frame_ms` | `10 or 20 or 30 or 40 or 60` | `20` | `ANARCHY_LIVE_FRAME_MS` | Audio frame duration: 10, 20, 30, 40 or 60 ms. |

## `storage` — `StorageConfig`

Where cursors, de-duplication state and shared limiter state live.

| Field | Type | Default | Environment variable | Notes |
|---|---|---|---|---|
| `backend` | `'memory' or 'sqlite' or 'redis'` | `'memory'` | `ANARCHY_STORAGE_BACKEND` | `memory` (per process), `sqlite` (single host, durable) or `redis` (shared, durable). |
| `namespace_prefix` | `str` | `'anarchy'` | `ANARCHY_STORAGE_NAMESPACE_PREFIX` | Prefix of every persisted key (letters, digits, `.`, `_`, `-`; no `:`). Keys are further namespaced by the *verified bot id*. |
| `sqlite_path` | `str or None` | `None` | `ANARCHY_STORAGE_SQLITE_PATH` | Required when `backend='sqlite'`; rejected otherwise. |
| `redis_url` | `SecretStr or None` | `None` | `ANARCHY_STORAGE_REDIS_URL` | `redis://`, `rediss://` or `unix://`; required when `backend='redis'`, rejected otherwise. Masked everywhere. |

## `ClientConfig`

Aggregates all sections (`http`, `network`, `retry`, `rate_limit`, `events`, `webhook`, `logging`, `live`, `storage`); every section defaults to its own defaults, so `ClientConfig()` is valid. It also enforces the cross-section [networking policy](#networking-policy-trusted-administrators-only).

## Environment variables (`ClientConfig.from_env`)

Names are `<prefix><SECTION>_<FIELD>` with the default prefix `ANARCHY_` (see the tables above). Parsing: numbers and booleans use pydantic's lax rules (`25`, `true`, `0`, `yes`); an empty value means "unset"; `none`/`null` is accepted for `http.total_timeout` and `events.handler_timeout`; tuple fields are comma separated.

| Variable | Effect |
|---|---|
| `ANARCHY_API` | API origin (the official examples use the same name). Honoured **only** with `allow_network_from_env=True`. |
| `ANARCHY_PROXY_URL` | Outbound proxy. Honoured **only** with `allow_network_from_env=True`. |
| `ANARCHY_WEBHOOK_SECRET` | One webhook secret, placed first in `webhook.secrets`. |
| `ANARCHY_BOT_TOKEN` | **Ignored** by `from_env()`; read only by `EnvCredentialProvider`. |

Not settable from the environment (security-sensitive or structured): `http.base_url` (use `ANARCHY_API`), `http.verify_tls`, `http.extra_headers`, `retry.circuit_breaker`, `rate_limit.rule_overrides`, and the whole `network` section except via `allow_network_from_env`. `from_env(strict=True)` rejects unknown `ANARCHY_*` variables (typos) by name; `ANARCHY_LIVE_TEST_*` is always ignored.

```python
config = ClientConfig.from_env(  # explicit opt-in
    http={"read_timeout": 20.0},  # beats ANARCHY_HTTP_READ_TIMEOUT
    storage=StorageConfig(backend="memory"),  # whole section replaced; env ignored for it
    strict=True,
)
```

## Safe presets

Each preset is a classmethod returning a new, fully validated `ClientConfig`; adjust with `model_copy(update=...)`.

### 1. Local development bot

```python
config = ClientConfig.development()
```

Verbose logs, a short retry budget, small queues, in-memory state — fast feedback, nothing persisted.

Differences from the defaults:

- `http.total_timeout` = `60.0` (default `120.0`)
- `retry.max_attempts` = `2` (default `3`)
- `retry.max_elapsed` = `30.0` (default `60.0`)
- `events.queue_size` = `200` (default `1000`)
- `events.concurrency` = `2` (default `8`)
- `events.dedup_capacity` = `1000` (default `10000`)
- `events.handler_timeout` = `30.0` (default `60.0`)
- `logging.level` = `'DEBUG'` (default `'WARNING'`)

- `ClientConfig.development(local_base_url="http://127.0.0.1:8080")` points at a local mock server and switches on the matching `NetworkConfig` flags: an explicit, code-level administrator decision. Use `FakeAnarchyServer` from `AnarchyBot.testing` for such a server.

### 2. Production webhook bot

```python
config = ClientConfig.production_webhook(secrets=[...], redis_url=...)
```

INFO logs, wide dispatch, the strict 5-minute signature tolerance, and (with `redis_url`) durable de-duplication shared by every receiver replica.

Differences from the defaults:

- `retry.max_elapsed` = `45.0` (default `60.0`)
- `events.queue_size` = `2000` (default `1000`)
- `events.concurrency` = `16` (default `8`)
- `webhook.secrets` = `***` (default `()`)
- `logging.level` = `'INFO'` (default `'WARNING'`)
- `storage.backend` = `'redis'` (default `'memory'`)
- `storage.redis_url` = `***` (default `None`)

- Without `redis_url` de-duplication is per process only — fine for one replica, wrong for several.
- Pass several `secrets` during a rotation; remove the old one afterwards.
- Answer the delivery within 5 s: do slow work after durable enqueueing.

### 3. Independent Docker bot worker

```python
config = ClientConfig.docker_worker(sqlite_path="/data/anarchy-bot.sqlite3")
```

One bot per container: a small pool, INFO logs and the cursor/de-duplication state in SQLite.

Differences from the defaults:

- `http.max_connections` = `20` (default `100`)
- `http.max_keepalive_connections` = `10` (default `20`)
- `http.max_concurrency` = `32` (default `64`)
- `logging.level` = `'INFO'` (default `'WARNING'`)
- `storage.backend` = `'sqlite'` (default `'memory'`)
- `storage.sqlite_path` = `'/data/anarchy-bot.sqlite3'` (default `None`)

- Mount a volume at the directory of `sqlite_path`; without it the cursor is lost when the container is replaced.
- Give the container its own token/secret via your orchestrator's secret store (not the image).

### 4. Multiple concurrent bots in one process

```python
config = ClientConfig.multi_bot()
```

Each client gets a small pool and bounded queues so 100+ clients stay cheap.

Differences from the defaults:

- `http.max_connections` = `20` (default `100`)
- `http.max_keepalive_connections` = `5` (default `20`)
- `http.keepalive_expiry` = `20.0` (default `30.0`)
- `http.max_concurrency` = `16` (default `64`)
- `rate_limit.max_queue` = `200` (default `1000`)
- `events.queue_size` = `500` (default `1000`)
- `events.concurrency` = `4` (default `8`)
- `events.dedup_capacity` = `5000` (default `10000`)

- Share one `IPCoordinator` between the clients (`MultiBotManager` does) so the per-address `bot-api-ip` quota is accounted once.
- Share one verifying TLS context (`tls_context=`; `MultiBotManager` does) - see [Sharing one TLS context](#sharing-one-tls-context-between-clients).

### 5. Distributed infrastructure

```python
config = ClientConfig.distributed("redis://cache:6379/0")
```

Workers on several hosts: Redis holds the polling cursor, de-duplication and the shared rate-limit buckets, so concurrent workers share one bot's quota (the server stays authoritative).

Differences from the defaults:

- `http.max_connections` = `20` (default `100`)
- `http.max_keepalive_connections` = `5` (default `20`)
- `http.keepalive_expiry` = `20.0` (default `30.0`)
- `http.max_concurrency` = `16` (default `64`)
- `rate_limit.max_wait` = `60.0` (default `30.0`)
- `rate_limit.max_queue` = `500` (default `1000`)
- `logging.level` = `'INFO'` (default `'WARNING'`)
- `storage.backend` = `'redis'` (default `'memory'`)
- `storage.redis_url` = `***` (default `None`)

- Use `rediss://` (TLS) and an authenticated Redis in production.
- Run exactly one active poller per bot unless you provide a coordination mechanism.

## Secrets and redaction

- `SecretStr` fields (`network.proxy_url`, `webhook.secrets`, `storage.redis_url`) show as `SecretStr('**********')` in `repr`, `str`, `model_dump()` and `model_dump_json()`.
- `config.safe_dump()` returns plain JSON-friendly data with every secret replaced by `"***"` — use it for logs and diagnostics.
- Pickling a config *does* contain its secrets (needed for process pools); do not write pickles to disk or caches. `SecretToken` (the bot token) refuses pickling altogether.

