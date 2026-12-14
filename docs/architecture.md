# Architecture

> Status: living document. Sections 1–6 are the **frozen build contract** used to build the SDK in
> parallel; implementers may *add* to an interface but must not rename or remove anything listed here
> without updating this file and telling the lead. Section 7 onwards is filled in as work packages land.

The SDK is **unofficial**. Upstream source of truth: <https://api.anarchyapps.org/developers/bots>
(retrieved 2026-12-01; latest changelog entry 2026-11-29). Where this file and the upstream docs
disagree, the upstream docs win and this file is wrong.

## 1. Principles

1. **Async-first, sync-equivalent.** All REST behaviour is implemented once as *sans-IO* logic
   (request specs, validation, body building, retry decisions, error mapping, response parsing).
   `AsyncAnarchyClient` and `AnarchyClient` are thin drivers over that shared logic. The sync client
   uses `httpx.Client`; it never calls `asyncio.run` and never needs an event loop.
2. **No module-level mutable state.** Everything per-bot (credentials, pool, rate-limit state,
   cursor, dedup, callbacks, commands, middleware, live sessions, tasks, metrics) hangs off a client
   instance or an explicitly injected object. Module-level constants must be immutable.
3. **Fail closed, never swallow.** Errors are typed, carry safe context, and are never silently
   dropped. Anything ambiguous about a state-changing request surfaces as `DeliveryUncertainError`.
4. **Server is authoritative.** Local limiter/retry logic is a courtesy; a 429/503 always wins.
5. **Forward compatible.** Unknown fields, event types and error causes never crash the SDK.
6. **Secrets never leak.** Tokens, webhook secrets, signatures, LiveKit grants, `Authorization`
   headers and proxy credentials are redacted from repr/str/logs/exceptions/metrics.
7. **Optional dependencies stay optional.** `import AnarchyBot` must work with only `httpx` and
   `pydantic` installed. Optional features import lazily and raise `MissingDependencyError`
   (message contains the exact `pip install "anarchy-bot-sdk[extra]"` command).

## 2. Layering

```
L0 kernel     _version  constants  exceptions  utils/*  config  auth
L1 engines    models/*  rate_limits/*  retry/*  transport/*  storage/*  media/*  observability/*
L2 REST       resources/*  client.py  async_client.py  capabilities.py  testing/*
L3 runtime    events/*  webhook/*  commands/*  middleware/*  live/*  multibot/*  cli/*
```

A module may import only from its own layer-or-lower. L3 modules may import L2 (`AsyncAnarchyClient`)
only under `TYPE_CHECKING` or via an injected object, except `multibot/` and `cli/`.

## 3. File ownership (each file has exactly one owner)

| Owner | Files |
|---|---|
| K1 kernel-errors | `exceptions.py`, `constants.py`, `utils/*`, `testing/clock.py` |
| K2 kernel-config | `config.py`, `auth.py` |
| D contracts | `contracts/*.json`, `docs/upstream-contract.md`, `docs/api-coverage.md`, `docs/known-limitations.md`, `tests/fixtures/**`, `tests/contract/test_manifests.py` |
| M models | `models/*` (REST models, `Button`, `Embed` builders) |
| R ratelimit | `rate_limits/*` |
| T transport | `transport/*`, `retry/*` |
| ST storage | `storage/*` |
| ME media | `media/*` |
| C rest | `resources/*`, `client.py`, `async_client.py`, `capabilities.py` |
| TS testing | `testing/*` except `clock.py` (fake Anarchy server, factories, pytest plugin) |
| E events | `events/*` (typed events, `EventPage`, parser, filters, dedup, dispatcher, poller) |
| W webhook | `webhook/*` |
| CM commands | `commands/*`, `middleware/*` |
| L live | `live/*` |
| MB multibot | `multibot/*` |
| OB observability | `observability/*` |
| CL cli | `cli/*` |
| lead | `AnarchyBot/__init__.py`, `pyproject.toml`, CI, `README.md`, `CHANGELOG.md`, `docs/architecture.md` (shared), `mkdocs.yml` |

Tests live in `tests/<kind>/...` named after the module they test (`tests/unit/rate_limits/test_*.py`
etc.). **Every directory under `tests/` that contains tests must NOT have an `__init__.py`**
(pytest `rootdir/conftest` mode `importlib` is used; give test files unique basenames anyway:
prefix with the area, e.g. `test_ratelimit_bucket.py`).

## 4. Frozen interfaces

### 4.1 `AnarchyBot.exceptions` (K1)

```
AnarchyError(Exception)                      # .message ; str() is always secret-redacted
├─ ConfigurationError
│   └─ MissingDependencyError                # .extra, .package ; message has the pip command
├─ ValidationError(AnarchyError, ValueError) # local pre-flight validation; .field, .limit
├─ ClosedClientError                         # use after close
├─ TransportError
│   ├─ NetworkError                          # DNS/TLS/connect/reset/pool exhaustion ; .reason
│   ├─ RequestTimeoutError                   # .phase in {"connect","read","write","pool","total"}
│   ├─ ProtocolError                         # bad JSON/content-type/structure/size ; .http_status
│   ├─ DeliveryUncertainError                # outcome of a state-changing call unknown ;
│   │                                        #   .method .endpoint .idempotency_key .__cause__
│   └─ CircuitOpenError
├─ LocalRateLimitError                       # raised by the *client-side* limiter
│   ├─ RateLimitQueueFullError
│   └─ RateLimitWaitTimeoutError             # .waited, .needed
├─ APIError                                  # server said no; see attrs below
│   ├─ AuthenticationError                   #  invalid_token
│   ├─ PermissionDeniedError                 #  not_in_chat, edit_window_closed, not_editable,
│   │                                        #  not_community_bot, room_kicked, too_many_rooms
│   ├─ ResourceNotFoundError                 #  not_found, chat_not_found, message_not_found, room_not_found
│   ├─ BadRequestError                       #  invalid_request, invalid_name, invalid_status, invalid_prefix, invalid_bio,
│   │                                        #  invalid_style, invalid_gallery, invalid_buttons, invalid_content, message_too_long,
│   │                                        #  invalid_embed, invalid_idempotency_key, invalid_icon, invalid_image, invalid_cursor
│   ├─ PayloadTooLargeError                  #  payload_too_large (413)
│   ├─ ConflictError                         #  webhook_mode (409)
│   ├─ RateLimitError                        #  rate_limited (429) ; .retry_after .rule
│   ├─ ServerError                           #  internal (500)
│   │   └─ ServiceUnavailableError           #  unavailable, live_unavailable, image_busy (503)
│   └─ UnknownAPIError                       #  any cause the SDK does not know (fallback)
├─ CapabilityError                           # feature not available for this bot kind
├─ WebhookVerificationError                  # .reason (stable str)
├─ EventCursorError
├─ LiveRoomError
└─ MediaError
```

* Every documented cause has its **own subclass** named `<CamelCause>Error`, e.g. `InvalidTokenError`,
  `NotInChatError`, `WebhookModeError`, `InvalidEmbedError`, `RoomKickedError`, `EditWindowClosedError`.
  Multi-inheritance is used where a cause belongs to two families: `InvalidCursorError(BadRequestError,
  EventCursorError)`, `NotCommunityBotError(PermissionDeniedError, CapabilityError)`, `RoomNotFoundError`
  / `RoomKickedError` / `TooManyRoomsError` / `LiveUnavailableError` also derive `LiveRoomError`;
  `InvalidImageError` / `InvalidIconError` / `PayloadTooLargeError` / `ImageBusyError` also derive `MediaError`.
* `APIError` attributes: `http_status`, `anarchy_status`, `cause` (the stable `anarchy:error` string as received),
  `safe_message` (server `anarchy:message`, redacted), `field`, `retry_after` (float seconds|None), `rule`
  (`X-RateLimit-Rule`), `method`, `endpoint` (template, e.g. `"POST /threads/:threadId/messages"`),
  `bot_id`, `attempt`, `request_id`, `replayed` (bool), `body` (redacted parsed JSON|None).
* `ERROR_CLASSES: Mapping[str, type[APIError]]` (cause → class), `KNOWN_ERROR_CAUSES: frozenset[str]` and
  `error_from_response(*, http_status, body, headers, method, endpoint, bot_id=None, attempt=None, request_id=None) -> APIError`.
  Mapping is by `anarchy:error` first; unknown cause → `UnknownAPIError` (keeps `cause`); body missing/non-JSON is the
  caller's job (`ProtocolError`), but `error_from_response` tolerates `body=None`.
* Code branching on errors must use `cause` / class, never `anarchy_status` (it repeats across causes).

### 4.2 `AnarchyBot.constants` (K1)

`DEFAULT_BASE_URL = "https://api.anarchyapps.org"`, `API_PREFIX = "/bot-api/v1"`, `API_VERSION = "v1"`,
header-name constants (`HEADER_AUTHORIZATION`, `HEADER_IDEMPOTENCY_KEY`, `HEADER_IDEMPOTENT_REPLAYED`,
`HEADER_RETRY_AFTER`, `HEADER_RATE_LIMIT_RULE`, `HEADER_WEBHOOK_TIMESTAMP`, `HEADER_WEBHOOK_SIGNATURE`,
`HEADER_WEBHOOK_EVENT_ID`, `HEADER_WEBHOOK_ATTEMPT`), envelope key constants (`ENVELOPE_STATUSCODE =
"anarchy:statuscode"` …), event-type constants (`EVENT_TYPES` tuple of the 13 known types), error-cause
constants, role constants (`ROLE_AGENT=100`, `ROLE_LEADER=101`, `ROLE_CURATOR=102`, `STAFF_ROLES`),
`ALLOWED_PREFIX_SYMBOLS = "!$%&*+-=~>;"`, regexes (`BUTTON_ID_RE`, `IDEMPOTENCY_KEY_RE`, `COLOR_RRGGBB_RE`,
`COLOR_RRGGBBAA_RE`), and a frozen `Limits` namespace holding **every number** from the upstream "Limits" table
(`MESSAGE_MAX_CHARS=2000`, `BUTTONS_MAX=5`, `BUTTON_LABEL_MAX=40`, `BUTTON_ID_MAX=32`, `BOT_NAME_MAX=32`,
`PREFIX_MAX=3`, `STATUS_MAX=40`, `IMAGE_MAX_BYTES=512*1024`, `BIO_MAX=10000`, `GALLERY_MAX=50`, `CAPTION_MAX=200`,
`EMBED_TITLE_MAX=256`, `EMBED_DESCRIPTION_MAX=2000`, `EMBED_FIELDS_MAX=10`, `EMBED_FIELD_NAME_MAX=100`,
`EMBED_FIELD_VALUE_MAX=500`, `EMBED_AUTHOR_MAX=100`, `EMBED_FOOTER_MAX=200`, `EMBED_URL_MAX=512`,
`REQUEST_MAX_BYTES=1_048_576`, `WEBHOOK_TIMEOUT_S=5`, `WEBHOOK_MAX_ATTEMPTS=3`, `WEBHOOK_IN_FLIGHT=4`,
`SIGNATURE_TOLERANCE_S=300`, `WEBHOOK_PAUSE_AFTER_FAILURES=10`, `WEBHOOK_PAUSE_S=60`, `QUEUE_RETENTION_H=24`,
`QUEUE_MAX_EVENTS=1000`, `LONG_POLL_MAX_S=25`, `EVENTS_PAGE_MAX=100`, `EVENTS_PAGE_DEFAULT=50`,
`IDEMPOTENCY_KEY_TTL_S=600`, `IDEMPOTENCY_KEY_MAX=64`, `THREAD_LIST_MAX=200`, `EDIT_WINDOW_S=900`,
`FAILURES_PAGE_MAX=50`, `FAILURES_PAGE_DEFAULT=20`, `ROOMS_MAX=3`, `KICK_COOLDOWN_S=1800`, `LIVE_GRANT_TTL_S=60`,
`ROOM_EVENT_BURST=20`, `ROOM_EVENT_RATE_PER_S=1`, `BOTS_PER_ACCOUNT=3`, `BOTS_PER_CHAT=5`, `V1_SUNSET_DAYS=90`).

### 4.3 `AnarchyBot.utils` (K1)

* `utils.sentinel`: `UNSET` (singleton of class `_Unset`, falsy, `repr == "UNSET"`, survives copy/pickle),
  `Omittable = T | _Unset`, `is_set(x)`. **`UNSET` means "omit the key"; `None` means "send JSON null".**
* `utils.ids`: `normalize_numeric_id(value: str | int, *, name: str) -> str` (digits only, ≤ 32 chars,
  never converts to int, rejects bool/float/empty/whitespace/`..`/`/`), `normalize_uuid(value, *, name) -> str`,
  `new_idempotency_key() -> str` (URL/header-safe, 32 hex chars), `validate_idempotency_key(key) -> str`,
  `path_segment(value: str) -> str` (percent-encodes; used for *every* URL path component).
* `utils.redact`: `REDACTED = "***"`, `redact_headers(Mapping) -> dict`, `redact_text(text, secrets=())`,
  `redact_mapping(obj, keys=SENSITIVE_KEYS)` (deep, copy), `SENSITIVE_KEYS` (token, secret, signature, authorization,
  proxy, password, grant, jwt, apikey…), `preview(value, n=64)`.
* `utils.time`: `utcnow() -> datetime` (aware, UTC), `parse_utc(str) -> datetime` (accepts `…Z`), `to_wire(datetime) -> str`.
* `utils.clock`: `Clock` Protocol (`monotonic() -> float`, `time() -> float`, `async sleep(d)`, `sleep_sync(d)`),
  `SystemClock`. All timing code takes an optional `clock: Clock = SystemClock()` (monotonic for local timing, wall
  clock only for webhook timestamps). `testing/clock.py`: `FakeClock(start=0.0, auto_advance=True)` with `advance(dt)`,
  `sleeps: list[float]`; in auto-advance mode `sleep(d)` advances virtual time immediately.
* `utils.json`: `loads_limited(data: bytes | str, *, max_bytes: int, max_depth: int = 64) -> Any` raising `ProtocolError`
  on oversize / invalid / too deep; `dumps_compact(obj) -> bytes` (stdlib `json`, `ensure_ascii=False`, no NaN).
* `utils.optional`: `require(module: str, *, extra: str, package: str | None = None) -> ModuleType` raising
  `MissingDependencyError`.

### 4.4 `AnarchyBot.config` and `AnarchyBot.auth` (K2)

All config classes are **frozen pydantic v2 models** (`extra="forbid"`, `validate_assignment` irrelevant because frozen),
every field has a documented default; `model_copy(update=…)` is the way to derive variants.

```python
class HTTPConfig:      base_url="https://api.anarchyapps.org"  # origin only; SDK appends API_PREFIX
                       connect_timeout=5.0 read_timeout=30.0 write_timeout=30.0 pool_timeout=5.0
                       long_poll_margin=10.0          # read timeout for GET /events = wait + margin
                       total_timeout: float|None=120.0  # ceiling for one logical request incl. retries
                       max_connections=100 max_keepalive_connections=20 keepalive_expiry=30.0
                       http2=False verify_tls: bool|str=True   # str = CA bundle path
                       max_response_bytes=4*1024*1024 max_concurrency=64
                       user_agent: str|None=None  extra_headers: Mapping[str,str]={}   # may not set Authorization/Content-Type/Idempotency-Key
class NetworkConfig:   admin_approved=False proxy_url: SecretStr|None=None allow_custom_base_url=False allow_insecure_http=False
                       # proxy/base_url/http changes are rejected (ConfigurationError) unless admin_approved=True (set by code, never env by default)
class RetryConfig:     max_attempts=3 base_delay=0.5 max_delay=30.0 multiplier=2.0 jitter: "none"|"full"|"equal"="full"
                       max_elapsed=60.0 max_retry_after=60.0  retry_reads=True retry_unsafe_on_503=False allow_retry_beyond_dedup=False
                       circuit_breaker: CircuitBreakerConfig|None=None
class CircuitBreakerConfig: failure_threshold=5 recovery_timeout=30.0 half_open_max_calls=1
class RateLimitConfig: enabled=True max_wait=30.0 max_queue=1000 include_ip_rule=True
                       rule_overrides: Mapping[str, RuleOverride]={}   # RuleOverride(burst|None, refill_interval|None, window_cap|None)
class EventConfig:     wait=25 limit=50 types: tuple[str,...]=() idle_pause_min=1.0 idle_pause_max=2.0
                       error_backoff_initial=1.0 error_backoff_max=30.0 queue_size=1000 concurrency=8
                       ordered_per_thread=True dedup_capacity=10_000 dedup_ttl=86_400.0
                       ack: "after_handle"|"on_enqueue"="after_handle" handler_timeout: float|None=60.0
class WebhookConfig:   tolerance_seconds=300 max_body_bytes=262_144 secrets: tuple[SecretStr,...]=() require_https_proxy_header=False
class LoggingConfig:   level="WARNING" logger_name="AnarchyBot" log_content=False
class LiveConfig:      max_rooms=3 grant_safety_margin=10.0 ready_timeout=30.0 ffmpeg_path: str|None=None sample_rate=48000 channels=1 frame_ms=20
class StorageConfig:   backend: "memory"|"sqlite"|"redis"="memory" namespace_prefix="anarchy" sqlite_path: str|None=None redis_url: SecretStr|None=None
class ClientConfig:    http network retry rate_limit events webhook logging live storage   (all default-constructed)
                       @classmethod development() production_webhook() docker_worker() multi_bot() distributed(redis_url) from_env(prefix="ANARCHY_", environ=None)
```

`auth.py`: `SecretToken` (immutable; `repr/str` → `SecretToken('anb_…***')` never the value; `.reveal() -> str`; `__eq__`
constant-time; `__hash__` safe), `SecretStr` alias to `pydantic.SecretStr` is used for other secrets,
`validate_token(token: str|SecretToken) -> SecretToken` (non-empty, ≤ 512 chars, printable ASCII, **no whitespace or
control chars** → `ConfigurationError`; the `anb_` prefix is *not* enforced, `looks_like_bot_token()` is advisory),
`CredentialProvider` Protocol (`def get_token(self) -> SecretToken`), `StaticCredentialProvider`,
`EnvCredentialProvider(var="ANARCHY_BOT_TOKEN", environ=None)` (**opt-in only**), `CallableCredentialProvider(fn)`,
`authorization_header(token) -> str` (`"Bot <token>"`). Credentials are **never** read from env implicitly.

### 4.5 Rate limiting (R) — `AnarchyBot.rate_limits`

* `rules.py`: `RateLimitRule(name, burst, refill_interval, window_cap, window_seconds, routes)` (frozen);
  `DEFAULT_RULES: Mapping[str, RateLimitRule]` = the 11 upstream rules (`bot-api-ip`, `bot-read`, `bot-events`,
  `bot-send`, `bot-thread`, `bot-edit`, `bot-test`, `bot-profile`, `bot-icon`, `bot-media`, `bot-live`);
  `RuleRegistry` (defaults + `RateLimitConfig.rule_overrides`; `rules_for(endpoint: str) -> tuple[str, ...]`;
  `scope_of(rule) -> "ip"|"bot"|"bot_thread"`). Numbers must be copied from the upstream "Limits" table exactly.
* `RateLimitBackend` Protocol (`protocols.py`) – atomic reservation across several buckets:
  `async reserve(requests: Sequence[BucketRequest], *, now: float) -> Reservation` /
  `reserve_sync(...)`, `async penalize(key, until)`/`penalize_sync`, `async stats()`. `BucketRequest(key, rule, cost=1)`
  where `key` is namespaced `"<ns>:<bot_id|ip>:<rule>[:<thread_id>]"`. Backends: `MemoryBackend` (thread-safe via
  `threading.Lock`, monotonic clock, usable from sync and async), `RedisBackend` (Lua script, atomic, both
  `redis.asyncio` and sync clients; lazy import).
* `RateLimiter(config: RateLimitConfig, *, bot_key: str, backend: RateLimitBackend|None=None,
  ip_coordinator: IPCoordinator|None=None, clock: Clock|None=None, registry: RuleRegistry|None=None)`:
  * `async acquire(endpoint: str, *, thread_id: str|None=None, max_wait: float|None=None) -> Permit`
  * `acquire_sync(...) -> Permit` (blocking, uses `clock.sleep_sync`)
  * `note_response(endpoint, *, status: int, rule: str|None, retry_after: float|None, thread_id=None)` – applies server
    cooldown on 429 (only the named rule, falling back to all rules of the endpoint) and records usage
  * `stats() -> RateLimitStats` (per-rule: acquired, waited_total, waiting_now, rejected, server_429s)
  * Fair FIFO scheduling per bucket set, bounded waiters (`RateLimitQueueFullError`), `max_wait`
    (`RateLimitWaitTimeoutError`), cancellation-safe (a cancelled waiter returns its reservation and never starves others).
  * **Every outgoing attempt (including retries) is charged**, because upstream charges before any work, also on refused/replayed requests.
* `IPCoordinator`: explicit object holding the `bot-api-ip` bucket, shared by passing the same instance to several limiters
  (`MultiBotManager` does this). Default: each client gets a private one. Never a module-level singleton.

### 4.6 Transport and retry (T) — `AnarchyBot.transport`, `AnarchyBot.retry`

```python
@dataclass(frozen=True, slots=True)
class RequestSpec:
    method: str  # "GET"|"POST"|"PUT"|"PATCH"|"DELETE"
    endpoint: str  # TEMPLATE e.g. "POST /threads/:threadId/messages" (no values; used for rate rules/logs/errors)
    path: str  # rendered + percent-encoded, relative to API_PREFIX, e.g. "/threads/48213/messages"
    query: Mapping[str, str] = {}
    json: Any = UNSET  # JSON body (mutually exclusive with content)
    content: bytes | None = None  # raw bytes body (media upload)
    content_type: str | None = None
    headers: Mapping[str, str] = {}  # extra headers (e.g. Idempotency-Key) – never Authorization
    thread_id: str | None = None  # for the per-chat rate rule
    safety: Literal["read", "idempotent", "keyed", "unsafe"] = "unsafe"
    # read=GET (retry freely); idempotent=repeatable by nature (DELETE? PATCH remove-buttons, leave);
    # keyed=carries Idempotency-Key (message send); unsafe=state change without guarantee (uploads, join, profile PATCH)
    idempotency_key: str | None = None
    long_poll_wait: int | None = None  # sets read timeout = wait + margin
    expect_envelope: bool = True  # False for join/leave/rooms (documented without envelope)
    allow_empty: bool = False  # DELETE/leave return {}


@dataclass(frozen=True, slots=True)
class ApiResponse:
    http_status: int
    headers: Mapping[str, str]  # case-insensitive
    data: Mapping[str, Any]  # parsed JSON object, envelope keys REMOVED into the fields below
    statuscode: int | None
    timestamp: str | None
    duration: str | None
    replayed: bool  # Idempotent-Replayed: true
    request_id: str | None
    attempts: int
    raw: Mapping[str, Any]  # full original object (for `.raw` access)
```

* `AsyncTransport(config: ClientConfig, credentials: CredentialProvider, *, bot_id_getter=None, limiter=None, httpx_transport=None, hooks=(), clock=None)`
  with `async request(spec) -> ApiResponse`, `async aclose()`, `pool_stats()`, `replace_credentials(provider)`. `Transport` is the
  sync twin with `request`, `close`. Both drive the same sans-IO `RequestExecutor` (`transport/executor.py`) so retry,
  classification and error mapping exist exactly once.
* Behaviour: one persistent `httpx.AsyncClient`/`httpx.Client` per transport; `follow_redirects=False`; `trust_env=False`;
  `Authorization: Bot <token>` only to the configured origin (any redirect/3xx → `ProtocolError`); token never in URL;
  bounded concurrency semaphore; response size limit enforced while streaming; envelope parsing incl. HTTP-2xx-with-API-error;
  429/503 handling with `Retry-After`/`X-RateLimit-Rule` → `limiter.note_response`; retries via `RetryPolicy` (§4.6.1);
  hooks: `request_hooks`, `response_hooks`, `error_hooks` (sync or async callables receiving *redacted* views).
* 4.6.1 `retry`: `RetryPolicy.from_config(RetryConfig)`, sans-IO `decide(...) -> RetryDecision(retry: bool, delay: float, reason: str)`,
  `CircuitBreaker` (optional, never hides persistent failures: raises `CircuitOpenError` with the last cause chained),
  `IdempotencyTracker` (10-minute key lifetime: retries of a keyed request are refused with `DeliveryUncertainError` once the
  remaining server dedup window has elapsed unless `allow_retry_beyond_dedup=True`).
  Rules: invalid credentials (401) never retried; 400/403/404/409/413 never retried; `read` and `idempotent` retried on
  network/timeout/429/500/502/503/504; `keyed` retried on network/timeout/429/503 with the **same key and byte-identical body**
  (and refused after the 10-minute key lifetime); `unsafe` is retried **only on 429** (upstream charges limits before any work, so a
  429 is certain-not-processed) and on the documented "retry in a few seconds" cause `image_busy`; a bare 503 `unavailable` on an
  `unsafe` request is retried only if `RetryConfig.retry_unsafe_on_503=True`. For `unsafe`/`keyed` requests an *ambiguous* failure
  (timeout or connection reset after the request may have been sent, 5xx without a clear cause) that is not retried raises
  `DeliveryUncertainError` (chained to the original). Never retry beyond `max_attempts`/`max_elapsed`; `Retry-After` has precedence
  over computed backoff but is capped by `RetryConfig.max_retry_after` (above the cap → raise, do not sleep).

### 4.7 Models (M) — `AnarchyBot.models`

Pydantic v2, base `AnarchyModel` (`populate_by_name=True`, camelCase aliases via a generator, `extra="allow"`, unknown fields kept in
`model_extra`; `.extras` property; `.to_wire()` → camelCase dict with `exclude_unset=True`-semantics for request models). IDs stay `str`.
Required public names: `ApiEnvelope`, `BotKind`, `EventsMode`, `BotInfo`, `BotIdentity` (= `GET /me` result: `bot`, `thread_ids`,
`threads`(alias `threadList`), `webhook`), `WebhookHealth`, `Profile`, `GalleryItem`, `GalleryAdded`, `ProfileUpdate` (request model, UNSET-aware),
`GalleryEntry`, `Thread`, `User`, `MessageAuthor`, `EventMessage`, `Message` (sent/stored message: ids, `content`, `media_type`, `media_value`,
`extensions: MessageExtensions(bot: BotExtension(id, buttons, embed, text), edited_time)`), `ChatMessage` (GET message), `Button`, `Embed`,
`EmbedAuthor`, `EmbedFooter`, `EmbedField`, `MediaUpload`, `TestDelivery`/`DeliveryResult`, `WebhookFailure`, `WebhookFailures`, `LiveRoom`,
`LiveGrant` (secret-bearing: `token` hidden from repr, `expires_at` derived at parse time from `LIVE_GRANT_TTL_S`), `CommandInfo`.
`Button`/`Embed` are **both validated builders and wire models** (`Button(id="pause", label="Pause")`, `Embed(title=…).set_description(…).add_field(…).set_footer(…)`;
immutable-style: setters return a *new* validated object). Validation raises `AnarchyBot.exceptions.ValidationError` with `.field` like `embed.fields.2.value`.
Validate *every* upstream limit (see `constants.Limits`), `https`-only embed `url`, `#RRGGBB` colors, button-id charset, ≥1 of title/description/field/image.

### 4.8 Events (E) — `AnarchyBot.events`

`Event` base (fields `type`, `event_id`, `event_time`, `bot_id`, `thread_id: str|None`, `ndc_id: int|None`), one class per upstream type
(`MessageEvent`, `MessageEditedEvent`, `MessageDeletedEvent`, `InteractionEvent`, `RoomJoinEvent`, `RoomLeaveEvent`, `RoomSpeakerEvent`,
`RoomReadyEvent`, `RoomKickedEvent`, `RoomEndEvent`, `ThreadAddedEvent`, `ThreadRemovedEvent`, `PingEvent`) + `UnknownEvent` (keeps full payload).
`parse_event(obj: Mapping) -> Event` never raises for unknown types; raises `ProtocolError` only if the object is not a mapping / lacks `type`.
`EventPage(events, cursor: str, missed: bool)` (events keyed from `eventList`). Dispatcher, poller, filters, dedup, `@bot.on(...)`: see §7.

### 4.9 REST resources and clients (C)

Both clients expose identical namespaces and signatures (sync methods return values; async methods are coroutines):
`profile`, `messages`, `threads`, `media`, `events`, `webhooks`, `live`, plus client-level `me()`, `capabilities()`, `send_message(...)`,
`edit_message(...)`, `delete_message(...)`, `get_message(...)`, `upload_media(...)`, `replace_token(...)`, `close()/aclose()` and context managers.
Constructor: `AsyncAnarchyClient(token=None, *, credentials=None, config=None, httpx_transport=None, rate_limiter=None, rate_limit_backend=None,
ip_coordinator=None, storage=None, middleware=(), hooks=(), logger=None, clock=None)`; exactly one of `token`/`credentials` (or neither only if
`config` carries a provider); **no implicit env reading**.

Resource method names (frozen):
`profile.get()`, `profile.update(**ProfileUpdate fields)`, `profile.set_name/set_status/clear_status/set_command_prefix/set_bio/set_colors/set_cover_animation`,
`profile.set_icon(src)`, `profile.set_cover(src)`, `profile.remove_cover()`, `profile.add_gallery_image(src)`, `profile.reorder_gallery(ref_ids)`,
`profile.set_gallery_caption(ref_id, caption)`, `profile.remove_gallery_image(ref_id)`;
`messages.send(thread_id, content=None, *, buttons=None, embed=None, image=None, reply_to=None, idempotency_key=None)`, `messages.send_photo(thread_id, source, *, reply_to=None, idempotency_key=None)`,
`messages.send_embed(thread_id, embed, *, content=None, buttons=None, reply_to=None, idempotency_key=None)`, `messages.get(thread_id, message_id)`,
`messages.edit(thread_id, message_id, *, content=UNSET, remove_buttons=UNSET)`, `messages.remove_buttons(thread_id, message_id, ids=None)`,
`messages.delete(thread_id, message_id, *, missing_ok=False)`;
`threads.get(thread_id)`, `threads.list()`; `media.upload(source)`; `events.poll(*, after=UNSET, wait=0, limit=None, types=None)`, `events.stream(...)` (async iterator / sync iterator),
`events.test()`; `webhooks.failures(limit=None)`, `webhooks.test()`, `webhooks.health()`; `live.list_rooms()`, `live.join(thread_id)`, `live.leave(thread_id)`.
Media `source` = `bytes | bytearray | memoryview | os.PathLike | str (path) | BinaryIO`.

### 4.10 Storage protocols (ST) — `AnarchyBot.storage`

`CursorStore` (`get(bot_id) -> str|None`, `set(bot_id, cursor)`, `delete(bot_id)`), `DedupStore` (`seen(bot_id, event_id) -> bool` atomic
check-and-mark with TTL), `RuntimeStateStore` (small key/value per bot), `EventQueue` (durable queue adapter used by webhook receivers:
`put(bot_id, event_json) -> None` must raise on failure, `get/ack`), each with **async and sync** variants, keys always namespaced by *verified bot id*.
Implementations: `MemoryStorage`, `SqliteCursorStore` (+ dedup), `RedisStorage` (lazy import). Rate-limit backends are owned by R.

### 4.11 Testing helpers (TS) — `AnarchyBot.testing`

`FakeAnarchyServer` – an in-process fake of **every** documented endpoint (stateful: bots, threads, messages, queue/cursors, idempotency
cache with 10-minute TTL, rate-limit emulation optional, webhook delivery signer) exposed as an `httpx.MockTransport`/ASGI app so both clients can be
pointed at it with `httpx_transport=server.async_transport()` / `server.sync_transport()`; failure injection (`server.fail_next(...)`), recorded requests,
event injection (`server.push_event(...)`). `factories.py` builds valid identities/events/messages. `signing.py`: `sign_webhook(body, secret, timestamp=None)`.
Optional pytest plugin helpers. Used by the integration tests, multi-bot tests and benchmarks.

## 5. Sync/async strategy

Shared sans-IO core (`resources/_ops.py` builds `RequestSpec` + a parser callable; `transport/executor.py` plans attempts and maps responses).
Thin per-flavour drivers add only `await`/blocking calls. A parity test introspects both clients and asserts identical public names and signatures.
Framework features that are inherently event-loop based (dispatcher, command framework, live audio, multi-bot manager) are **async only**; the sync client
supports REST plus `events.poll()/stream()` iteration.

## 6. Quality rules for every contributor

* Python ≥ 3.11 syntax only (no 3.12+ only features like PEP 695 `type` statements, no `typing.override` without fallback).
* Fully typed, `mypy --strict` and `pyright` strict clean for your own files; docstrings on every public symbol (Google style, with upstream
  endpoint links where relevant); `__all__` in every package `__init__`.
* No `print` outside CLI/examples; use `logging.getLogger("AnarchyBot.<area>")`, never configure global logging.
* No `eval/exec/pickle/shell=True`; no network access in tests (use `httpx.MockTransport`/respx/`FakeAnarchyServer`).
* Tests: pytest + pytest-asyncio (auto mode), Hypothesis where the spec calls for it, deterministic (inject `FakeClock`), no sleeping > 50 ms in unit tests,
  every public function and error path covered; target ≥ 95 % line+branch coverage of your modules.
* Run only your own paths for lint/type/test (`uv run ruff check <paths>`, `uv run mypy <paths>`, `uv run pytest <paths>`) – other modules may be mid-edit.
* Do not `git commit`; the lead commits after each wave. Do not edit files you do not own; if you need a change elsewhere, message the lead in your final report
  (or, if trivial and additive, add it and report it).
* Never print/commit secrets; synthetic tokens look like `anb_test_<random>` and are generated, never real.
