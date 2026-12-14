# Logging, metrics and tracing

Everything here is **opt-in and local**: telemetry is off by default, nothing is sent anywhere, the SDK never configures
global logging, and every signal is redacted.

## Logging

The SDK logs through the standard `logging` module under the `AnarchyBots` logger (and children such as
`AnarchyBots.transport`). A `NullHandler` is installed, so an application that does not configure logging sees nothing
(the usual library behaviour). **You** decide where the records go:

```python
# doctest: run
import asyncio
import io
import logging

from AnarchyBots import AsyncAnarchyClient
from AnarchyBots.observability import InstanceLogger, ObservabilityHooks, configure_library_logging

stream = io.StringIO()  # in your app: stderr, a file, a JSON log shipper...
handler = configure_library_logging(
    level="DEBUG", stream=stream, secrets=[TOKEN]
)  # opt-in helper; json_format=True also exists


async def main() -> None:
    # Per-request records come from ObservabilityHooks (metrics=/tracer= attach it for you too). The
    # InstanceLogger is this bot's own logging facade: a level floor plus the secrets to scrub.
    request_logs = ObservabilityHooks(logger=InstanceLogger(level="DEBUG", secrets=[TOKEN]))
    async with AsyncAnarchyClient(token=TOKEN, hooks=[request_logs]) as bot:
        await bot.me()
        await bot.send_message(THREAD_ID, "private chat text")


try:
    asyncio.run(main())
finally:
    logging.getLogger("AnarchyBots").removeHandler(handler)  # a script's own cleanup

print(
    stream.getvalue().splitlines()[0]
)  # http.request endpoint='GET /me' attempt=1 ... safety=read
assert TOKEN not in stream.getvalue()  # tokens are redacted...
assert "private chat text" not in stream.getvalue()  # ...and so is chat content
```

* `LoggingConfig(level=..., logger_name="AnarchyBots", log_content=False)` ([Configuration](configuration.md)). With a
  custom `logger_name`, or `logger=` on the client (a stdlib `Logger` or an `InstanceLogger`), several bots in one process
  can log to separate places.
* **Per-request records are produced by `ObservabilityHooks`, and the client attaches it for you** when you ask for logs or
  telemetry: pass `logger=`, pass `metrics=` / `tracer=`, or set `LoggingConfig(level="INFO")` / `"DEBUG"`. (A hooks object you
  pass yourself in `hooks=[...]` is respected as is, never doubled.) At the **default** `WARNING` level with none of those, nothing is
  attached and the request path pays no observability cost (measured about 0.5 microseconds per attempt), so the SDK stays silent
  about individual requests. What each level shows: `DEBUG` one `http.request` and one `http.response` record per attempt and
  rate-limit waits; `INFO` retries and failed attempts that will be retried; `WARNING` (also what a `logger=` at the default level
  gives you) 429s, slow requests, failed requests and rejected rate-limit waits. Two levels must allow a record: the stdlib logger
  (`configure_library_logging(level="DEBUG")` or your own handler setup) **and** the per-client floor
  (`LoggingConfig.level`, default `WARNING`; `logger_from_config(config.logging)` builds the facade).
  ```python
  from AnarchyBots import AsyncAnarchyClient
  from AnarchyBots.config import ClientConfig, LoggingConfig

  bot = AsyncAnarchyClient(
      token=TOKEN, config=ClientConfig(logging=LoggingConfig(level="DEBUG"))
  )  # request logs on
  ```
* `configure_library_logging(...)` is a convenience for scripts and quick debugging: it attaches **one** redacting handler
  to the `AnarchyBots` logger only (the root logger and your own loggers are never modified). Applications should
  configure handlers themselves; the SDK never calls it.
* **What is logged** (at `DEBUG`/`INFO`): request and response per attempt with the endpoint *template*, status, API error
  cause, latency, attempt number, retry reasons and delays, rate-limit waits, slow requests (warning), event processing
  latency and failures, queue depth, live-room state changes, connection-pool statistics.
* **What is never logged**: bot tokens, webhook secrets, webhook signatures, LiveKit grants, `Authorization` headers, proxy
  credentials, and **message content** (unless you set `log_content=True`, which you should only do while debugging).
  Redaction also covers `%`-style arguments, exception text and chained causes. Tests assert it with Hypothesis.
* User ids and message ids are not part of the default log fields either, and never part of metric labels.

## Metrics

A metrics recorder is any object implementing the small `MetricsRecorder` protocol. Pass one to the client with
`metrics=`; the default is `NullMetrics` (off, near-zero overhead: about half a microsecond per request attempt in the
SDK's own measurements).

```python
# doctest: run
import asyncio

from AnarchyBots import AsyncAnarchyClient
from AnarchyBots.observability import METRICS_BY_NAME, InMemoryMetrics

metrics = (
    InMemoryMetrics()
)  # for tests and benchmarks; PrometheusMetrics / OpenTelemetryMetrics for production


async def main() -> None:
    async with AsyncAnarchyClient(token=TOKEN, metrics=metrics) as bot:
        await bot.me()
        await bot.send_message(THREAD_ID, "hello")


asyncio.run(main())
requests = METRICS_BY_NAME["anarchy_http_requests_total"]
print(
    metrics.counter(requests, ("GET /me", "GET", "2xx"))
)  # labels in the documented order: endpoint, method, status_class
```

### Prometheus

```bash
pip install "AnarchyBots[observability]"
```

```python
# doctest: run
import asyncio

from AnarchyBots import AsyncAnarchyClient
from AnarchyBots.observability import PrometheusMetrics

metrics = PrometheusMetrics()  # a private CollectorRegistry: the global registry is never touched


async def main() -> None:
    async with AsyncAnarchyClient(token=TOKEN, metrics=metrics) as bot:
        await bot.me()


asyncio.run(main())
print(metrics.generate_latest().decode().splitlines()[2])
# serve metrics.registry with prometheus_client.start_http_server(9100, registry=metrics.registry),
# or return metrics.generate_latest() from your own /metrics route.
```

### OpenTelemetry

`OpenTelemetryMetrics` and `OpenTelemetryTracer` use only `opentelemetry-api`; you bring the SDK/exporter and the
providers. Spans are created per request (`endpoint`, `method`, status, attempt) and never carry tokens or bodies.

### The metrics

| Metric | Type | Labels |
|---|---|---|
| `anarchy_http_requests_total` | counter | `endpoint`, `method`, `status_class` |
| `anarchy_http_request_duration_seconds` | histogram | `endpoint`, `method` |
| `anarchy_http_requests_in_flight` | gauge | - |
| `anarchy_api_errors_total` | counter | `endpoint`, `cause` |
| `anarchy_http_retries_total` | counter | `endpoint`, `reason` |
| `anarchy_http_failures_total` | counter | `endpoint`, `error_type` |
| `anarchy_http_pool_connections` | gauge | `state` |
| `anarchy_rate_limit_wait_seconds` | histogram | `rule` |
| `anarchy_rate_limit_rejections_total` | counter | `rule`, `reason` |
| `anarchy_rate_limit_server_429_total` | counter | `rule` |
| `anarchy_rate_limit_acquired_total` | counter | `rule` |
| `anarchy_rate_limit_waited_seconds_total` | counter | `rule` |
| `anarchy_rate_limit_waiting` | gauge | - |
| `anarchy_events_processed_total` | counter | `event_type`, `outcome` |
| `anarchy_event_processing_duration_seconds` | histogram | `event_type` |
| `anarchy_event_queue_depth` | gauge | - |
| `anarchy_event_handler_failures_total` | counter | `event_type` |
| `anarchy_events_missed_total` | counter | - |
| `anarchy_live_state_transitions_total` | counter | `from_state`, `to_state` |
| `anarchy_live_rooms_active` | gauge | - |

### Cardinality is bounded by design

Label values come from small fixed vocabularies: the route *template* (`POST /threads/:threadId/messages`, never a real
id), the HTTP status class, the **known** error causes (anything else becomes `other`), rule names, event types (unknown
types become `other`). **User ids, message ids and thread ids are never labels.** Two opt-in extras exist for
multi-bot deployments: a `bot_kind` label and a hashed, capped `bot` label (`PrometheusMetrics(bot_kind_label=True,
bot_label=True)`). As a last line of defence every recorder caps its number of series (`max_series`) and counts what it
had to drop.

## Hooks: your own telemetry

`hooks=[obj]` accepts any object with `on_request`, `on_response`, `on_error` and `on_retry` methods. They receive
frozen, redacted views (`RequestInfo`, `ResponseInfo`, `ErrorInfo`, `RetryInfo`) - never the token, never the body. See
[Retry and idempotency](retry-and-idempotency.md) for an example and [Middleware](middleware.md) for request-level policy.
`ObservabilityHooks(metrics=..., tracer=..., logger=...)` is the ready-made adapter that `metrics=`/`tracer=` build for you.

## Rate-limit and pool numbers on demand

```python
# doctest: run
from AnarchyBots import AnarchyClient

with AnarchyClient(token=TOKEN) as bot:
    bot.me()
    print(bot.pool_stats().requests_total, "requests so far")
    print(sorted(bot.rate_limit_stats().rules))  # per-rule usage, see "Rate limiting"
```
