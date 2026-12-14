# Security assessment

> Scope of **part 1** (WP-019): the Wave-1 modules (`exceptions`, `constants`, `config`, `auth`, `utils`,
> `transport`, `retry`, `rate_limits`, `storage`, `media`, `events`, `observability`, `testing`, `models`),
> plus a read-only review of `async_client.py`, `client.py`, `resources/`, `capabilities.py`, `__init__.py`
> and `webhook/`. Part 2 covers `commands/`, `middleware/`, `live/`, `multibot/`, `cli/`, the examples and the
> end-to-end deployment story (see [Part 2 findings](#6-part-2-findings)).
>
> Method: manual review against the master-prompt §28 list, adversarial probes (scripts, not production
> traffic), `bandit`, `pip-audit`, and a failing regression test **before** every fix. Nothing here was run
> against the real Anarchy API. This is an engineering review, not an independent penetration test.

## 1. Threat model

| Asset | Why it matters |
|---|---|
| Bot token (`anb_…`) | Sends messages **and** reads the event queue of a polling bot: a password. |
| Webhook secret | Forges events if leaked; used for HMAC verification. |
| LiveKit grant | 60-second credential to publish audio in a community room. |
| Redis / SQLite state | Cursors, de-dup ids, rate-limit buckets, and (opt-in) queued webhook events that contain chat text. |
| Availability of the bot process | One event loop serves many chats; a CPU stall is a denial of service. |
| Chat participants' data | Chat text is untrusted input and personal data. |

| Adversary | Capabilities assumed |
|---|---|
| Chat participant | Controls message text, nicknames, button presses, URLs typed in chat. Cannot forge signed events. |
| Network attacker | Can see/modify traffic only if TLS verification is disabled or a proxy is misconfigured. |
| Hostile or buggy server / intermediary | Sends oversized, malformed, deeply nested, slow or echoing responses; hostile `Retry-After`; redirects. (TLS makes this a compromised-endpoint scenario, but the SDK must still not fall over.) |
| Webhook sender | Anyone who can reach the receiver URL: replays, tampering, floods, wrong-bot deliveries. |
| Local user on the same host | Can read files created with permissive modes (SQLite), observe processes. |
| Malicious tenant (SaaS) | Supplies thread ids, file paths, image sources, networking options to the host application. |
| Developer mistake | Logging tokens, sharing a client between bots, trusting chat text for authorization. |

Out of scope: vulnerabilities in the Anarchy service, in Python/httpx/pydantic themselves, host compromise,
and the application's own business logic.

## 2. Controls inventory

| Area | Control | Where |
|---|---|---|
| Credentials | `SecretToken`: masked `repr`/`str`/`format`, immutable, constant-time `==` (`hmac.compare_digest`), keyed `hash`, **pickling refused**, `copy` returns the same object | `auth.py:SecretToken` |
| | Token validation rejects empty / >512 / whitespace / control characters (header-injection) and never echoes the value | `auth.py:_check_token_text`, `validate_token` |
| | `reveal()` and `authorization_header()` return a `str` whose **`repr` is `'***'`** (locals-capturing tracebacks, debuggers, `pprint`) | `auth.py:_MaskedStr` |
| | Environment is **never** read implicitly; `EnvCredentialProvider` / `ClientConfig.from_env` are opt-in; network-affecting env vars need `allow_network_from_env=True` | `auth.py`, `config.py:from_env` |
| | Other secrets (`proxy_url`, `redis_url`, webhook secrets) are `pydantic.SecretStr`; `safe_dump()` masks every section | `config.py` |
| Redaction | Shape-based redaction: `anb_…`, `Authorization`/`Bot`/`Bearer`, JWT (LiveKit grants), `v1=<hex>` signatures, URL userinfo (proxy passwords), `key=value`/`"key":"…"` secrets — **linear time** | `utils/redact.py:redact_text` |
| | Exact-secret redaction on top: the executor removes the literal token / proxy URL from transport errors **and from API errors built from server text** | `transport/executor.py:_scrub_exception_chain`, `_scrub_api_error` |
| | Every exception message, `repr`, `safe_message`, `field`, `rule`, `body` is redacted and bounded at construction | `exceptions.py`, `utils/redact.py:clip_redacted` |
| | Log records (msg, args, `exc_info`, `stack_info`, `extra`) redacted; chat content masked unless `log_content=True` | `observability/redaction.py:redact_log_record`, `observability/logging.py:InstanceLogger` |
| | Hooks receive **redacted frozen views** (`Authorization` → `***`) | `transport/hooks.py`, `executor.py:begin_attempt` |
| | Metric labels are bounded (endpoint template, method, status class, bucketed cause, rule, kind); no user / message / thread ids | `observability/labels.py` |
| Transport | One origin: `http.api_base_url` + validated path; `follow_redirects=False`, `max_redirects=0`, **3xx → `ProtocolError`**, so the token never leaves the configured origin | `transport/_httpx.py`, `executor.py:on_response` |
| | `trust_env=False` (no proxy/CA/netrc inheritance), cookies disabled, `Accept-Encoding: identity` (no decompression bombs) | `transport/_httpx.py`, `executor.py` |
| | Authorization header is added **last** by the driver; specs cannot carry `Authorization`/`Host`/`Cookie`/framing headers | `transport/async_.py:_attempt`, `spec.py:_FORBIDDEN_HEADERS` |
| | Path validation: dot-segments, encoded separators, `?`/`#`/`\\`/control characters rejected; ids via `normalize_numeric_id` (ASCII digits only) and `path_segment` | `transport/spec.py:_check_path`, `utils/ids.py` |
| | Response limits enforced **while streaming** (`max_response_bytes`), JSON depth/size limits, `NaN`/`Infinity` rejected, strict envelope checks | `transport/async_.py:_exchange`, `utils/json.py:loads_limited` |
| | Administrator network policy: custom base URL, proxy, plain http, custom CA, disabled TLS verification each need `admin_approved=True` **plus** their own flag; **re-checked before real sockets are opened** | `config.py:ClientConfig.check_network_policy`, `transport/_httpx.py` |
| Retry / idempotency | Safety classes (`read`/`idempotent`/`keyed`/`unsafe`); unsafe + ambiguous failure → `DeliveryUncertainError`, never a blind retry | `retry/policy.py`, `executor.py` |
| | One key per logical send, byte-identical body per attempt, **same key + different body refused before sending**, no retry beyond the 10-minute dedup window | `retry/idempotency.py:IdempotencyTracker`, `executor.py:start` |
| | `Retry-After`: parsed to finite non-negative seconds, capped by `max_retry_after`; invalid/NaN/inf → ignored | `transport/parsing.py`, `retry/policy.py` |
| Rate limiting | Atomic multi-bucket reservation, FIFO bounded waiters (`max_queue`), `max_wait`, cancellation returns the reservation (shielded), bucket keys percent-encoded, namespaced by bot, server cooldown applied to the named rule (async-only backends included) | `rate_limits/limiter.py`, `memory.py`, `redis_backend.py` |
| Events | Hostile mappings never crash the parser (`UnknownEvent`, non-string keys coerced); `is_staff` **fails closed** (`role is None` ⇒ not staff; interactions carry no role ⇒ never staff) | `events/types.py` |
| | Bounded dispatcher queue, per-thread lanes cleaned up, per-handler timeouts, failures isolated; `AckTracker` advances the cursor only over fully resolved prefixes; poller refuses to guess a start cursor | `events/dispatcher.py`, `ack.py`, `poller.py` |
| Storage | Strict validators (bot id charset, no separators), **parameterised SQL**, Lua only via `KEYS`/`ARGV`, namespaced per verified bot id, bounded queues/payloads, errors reduced to the exception type | `storage/_validate.py`, `sqlite.py`, `redis.py` |
| | SQLite database created **0600 in a 0700 directory** (POSIX) | `storage/sqlite.py:_prepare_private_file` |
| Media | Magic-byte sniffing (PNG/JPEG/WebP/GIF only), bounded reads (`max+1`), URLs/UNC/device names/ADS refused, regular files only, inode re-check, optional `base_dir` confinement, **`O_NOFOLLOW`** | `media/source.py`, `sniff.py` |
| | Pillow only after a header probe; pixel/frame budgets before decode; `Image.MAX_IMAGE_PIXELS` not mutated | `media/process.py` |
| | `MediaUrlGuard`: only URLs returned by `POST /media` (or explicitly trusted) may be sent as `image`; https, no credentials/backslashes/fragments; the SDK never fetches a URL | `media/urls.py`; `resources/_ops.py:_guard_images` |
| Webhook *(read-only review)* | HMAC-SHA256 over `<ts>.<raw body>`; length/format checked first (`v1=` + 64 lowercase hex), **every secret evaluated, no early exit**, `compare_digest`, ASCII-digit timestamp, stale **and** future rejected, duplicated security headers rejected, body parsed only after verification, verified `botId` must match | `webhook/verify.py` |
| | Streaming body guard; dedup on the **verified** `eventId`; failed enqueue un-marks (retryable); commit shielded from client disconnects; unknown routes pay the same HMAC work (no oracle) and resolver misses are negatively cached | `webhook/_body.py`, `receiver.py`, `router.py` |
| Supply chain | `pip-audit` clean; two runtime dependencies (`httpx`, `pydantic`); no `eval`/`exec`/`pickle`/`yaml`/`shell=True` in `src` (grep-verified) | CI `security` job |

## 3. Findings

Severity is the author's estimate of impact × likelihood for a typical bot deployment.

| ID | Sev | Finding | Status | Evidence |
|---|---|---|---|---|
| SA-01 | **Medium** | **Quadratic-time ReDoS in `redact_text`.** The two URL-userinfo patterns used an unbounded scheme (`[a-z][a-z0-9+.\-]*://`), so every word boundary inside a long `a.a.a.` run restarted a full scan. `redact_text` runs on exception messages, **server-supplied `anarchy:message`/`anarchy:error`**, log records and previews: 16 k characters cost 1.5 s, 40 k ≈ 9 s, and the 1 M-character cap would take over an hour. A hostile response (or any attacker-controlled text that reaches an exception/log) could freeze the event loop. `preview()` also redacted the whole value before truncating it. | **Fixed** | Scheme length bounded (`{0,31}`) ⇒ linear; `clip_redacted()` truncates *before* redacting (margin so a straddling secret is still seen); `preview()` inspects only a bounded head; `APIError.body` strings capped at 2 KiB. Tests: `test_sec_audit_redaction_redos.py` (40 k-char hostile input ≪ 1 s; secrets still removed). |
| SA-02 | Low | **Trailing-newline acceptance** (`$` matches before `\n`) in validators for header names (`HTTPConfig.extra_headers`, `RequestSpec.headers`), endpoint templates, `LoggingConfig.logger_name`, `StorageConfig.namespace_prefix`, event types and rule names; also in the fake server's id/colour/key regexes. A real HTTP stack rejects such header names late, but local validation must not depend on it (response splitting / log injection / key confusion with custom transports). | **Fixed** in `config.py`, `transport/spec.py`, `media/cache.py`, `testing/_spec.py` (`\Z`). **Open for owners:** `resources/_ops.py` `_CURSOR_RE` / `_EVENT_TYPE_RE` (`.match` with `$`, lines ~608/620) and `middleware/request.py` `_CUSTOM_HEADER_RE` (line ~132) | `test_sec_audit_validators.py` |
| SA-03 | Low | **Network policy bypass via `model_construct`.** The admin policy is enforced by validators; pydantic's `model_construct` skips them, so a config built that way could send the token to an unapproved origin / plain http / without TLS verification. (`ClientConfig(...)` and `ClientConfig.model_copy(update=…)` already re-validate; section-level copies cannot enter a `ClientConfig` without validation.) | **Fixed** | `ClientConfig.check_network_policy()` re-runs the policy; both transports call it before opening real sockets (injected test transports skip it). `test_sec_audit_network_policy.py` |
| SA-04 | Low | **SQLite file created with the default umask** (typically 0644). The queue can hold verified webhook events (chat text), cursors and de-dup ids: readable by other local users. | **Fixed** (POSIX) | File pre-created `0600`, new directory `0700`; existing files untouched; Windows relies on parent-directory ACLs (documented). `test_sec_audit_files_and_secrets.py` |
| SA-05 | Low | **Live `Authorization` value visible in locals-capturing tooling.** The header string sits in frame locals of the transport; `rich`/`capture_locals`/debuggers print `repr`. | **Fixed** (hardening) | `reveal()` and `authorization_header()` return a `str` subclass whose `repr` is `'***'`; equality/hash/encoding unchanged so httpx sends the exact bytes. Residual: slices/concatenations are plain `str`. Same test file. |
| SA-06 | Info | `parse_event` raised a pydantic `ValidationError` (not an SDK error) when the mapping had non-string keys — the *fallback itself* could raise. JSON can't produce such keys; programmatic callers can. | **Fixed** | Keys coerced to `str` in the fallback. Same test file. |
| SA-07 | Low | **Symlink swap between path resolution and open** (local attacker with write access to the directory) could defeat `base_dir` confinement for the final component. | **Fixed** (POSIX) / accepted (Windows) | `O_NOFOLLOW` added to the open flags; the existing `fstat` inode re-check remains. Test skipped on Windows (flag does not exist). |
| SA-08 | Low | **Token echoed by a server/intermediary in a non-`anb_` shape** (e.g. inside `anarchy:field`) survived shape-based redaction in `APIError`. | **Fixed** | Executor scrubs the *exact* token/proxy URL from `message`, `safe_message`, `field`, `rule`, `body`. `test_sec_audit_transport_e2e.py` |
| SA-09 | Medium | **429 cooldown never reached async-only backends.** `AsyncTransport` called only the synchronous `note_response`; with a Redis-backed limiter the cooldown stayed in one process, so other workers kept hammering a frozen rule (found by agent C). | **Fixed** | `AsyncTransport` awaits `anote_response` when the limiter provides it (new `AsyncRateLimitGate` protocol), falls back to `note_response`; the sync `Transport` is unchanged. `test_transport_async_limiter_note.py` (includes a real `RedisBackend` end-to-end). |
| SA-10 | Info | `LoggerLike.log(**kwargs: Any)` rejected stdlib loggers under `mypy --strict`, pushing callers to `cast(Any, …)`. | **Fixed** | Protocol narrowed to what `log_kv` passes. `test_obs_stdlib_logger_typing.py` (runs mypy on a snippet; negative control verified). |
| SA-11 | Info | `EventPage.from_wire` does not cap the number of events; bounded only by `max_response_bytes` (4 MiB ≈ 200 k tiny events ≈ 3 s CPU). Upstream documents ≤ 100 per page. | Accepted | Lower `HTTPConfig.max_response_bytes` for polling-only clients if the endpoint is not trusted. |
| SA-12 | Info | `SecretToken.fingerprint` is 32 bits; `build_wiring` uses `token-<fingerprint>` as the limiter bucket key until the bot id is known. Across ~10⁴ tokens sharing one Redis, a collision (≈1 %) would merge two bots' buckets (throttling only; no data exposure). | **Fixed** | The pre-identity limiter key now uses `SecretToken.stable_key` (64-bit digest) instead of the 32-bit log fingerprint (`resources/_wiring.py`); the verified bot id is used once known. |
| SA-13 | Info | With the non-default `hold` failure policy a held event pins the safe cursor; `AckTracker` keeps one small batch object per later page (≈100 B/page) until it resolves. | Accepted | Documented at-least-once behaviour; dedup absorbs the replay. |
| SA-14 | Info | `ClientConfig` pickles its `SecretStr` fields in clear (needed to hand configs to worker processes). `SecretToken` itself refuses pickling. | Accepted | Do not persist pickled configs; pass secrets to workers via the environment/secret manager. |
| SA-15 | Info | Redis Lua scripts (rate limits, storage) were only exercised against `fakeredis`; symlink/FIFO/device tests and 0600/`O_NOFOLLOW` assertions are skipped on Windows. | Accepted | Run the suite on Linux CI and against a real Redis before a production roll-out. |
| SA-16 | Info | `tests/unit/events/test_events_poller_extra.py::test_acknowledgements_from_other_threads_wake_the_committer` is timing-sensitive: it failed once in a full-tree run under heavy CPU contention and passed 5/5 alone and under load. Not a product defect. | **Fixed** | Root cause was a race inside the test (a worker thread set its flag after `ack.done()` returned); the test now waits for the flag. Stress-proven: 32 consecutive passes under 8 parallel processes + 16 CPU burners on 3.11-3.14. |

### Issues found outside the audited scope (for the lead / owners)

| ID | Sev | Where | Finding | Suggested fix |
|---|---|---|---|---|
| OA-01 | **High (bandit B613)** | `cli/_output.py:41` | The output sanitiser's regex contains **literal bidirectional-control characters** (`U+202A`…, `U+2066`…). This is the "Trojan Source" pattern: editors/reviewers can render the source misleadingly, and bandit rates it HIGH (CI `bandit` job fails). The *behaviour* (stripping those characters from terminal output) is right. | Write them as escapes in a raw string (`r"[\x00-\x1f\x7f-\x9f‎‏؜‪-‮⁦-⁩  ]"`); `re` understands `\uXXXX`. |
| OA-02 | Low (B105) | `cli/_parser.py:131` | False positive: the dict key `"prompt_token": False` looks like a hard-coded password. | `# nosec B105 - option flag, not a credential` |
| OA-03 | Low (B106) | `live/mock_adapter.py:183` | Mock grant token literal. | `# nosec B106 - synthetic mock grant` |
| OA-04 | Low (B101 × 13) | `async_client.py:710`, `client.py:413`, `storage/_validate.py:147`, `testing/clock.py:85,112`, `testing/core.py:1037`, `transport/{async_,sync}.py` (×2 each), `executor.py:837`, `webhook/receiver.py:428`, `router.py:244` | `assert` used purely for type narrowing/invariants (each already carries `# noqa: S101 - reason`). | Add `[tool.bandit] skips = ["B101"]` to `pyproject.toml` (ruff's `S101` remains the per-site gate), or `# nosec B101` per line. |

## 4. Residual risks

* **Secrets in process memory.** A Python `str` cannot be wiped; the token lives in `SecretToken` for the process lifetime and briefly as a header string. Core dumps / memory scrapers can read it. Rotate on suspicion.
* **Locals-capturing tools** still see slices and concatenations of a revealed secret (they are plain `str`), and any variable the *application* creates from `reveal()`.
* **`model_construct` / `object.__setattr__`** are trusted-code escape hatches; the transport re-check covers the network policy only.
* **Local TOCTOU on Windows** (no `O_NOFOLLOW`): confine untrusted path sources with `base_dir` *and* run under an account that cannot write there.
* **Webhook availability**: the verifier hashes every candidate secret for each delivery (≤ 16 secrets, ≤ 256 KiB): put a reverse proxy / WAF rate limit in front of public receivers.
* **At-least-once delivery** is inherent (upstream retries, restarts): handlers must be idempotent; de-duplication is best-effort (memory = per process; SQLite/Redis = durable).
* **Prefix-shape redaction** is heuristic for secrets the SDK does not know. Provide exact secrets to `InstanceLogger(secrets=…)` for application tokens.
* **Chat content in the optional queue** (`EventQueue`, SQLite/Redis) is retained until ack/retention (24 h default); apply `MessageContentPurger` on `message.deleted`.
* **One event loop, many bots** (`MultiBotManager`): a *synchronous* blocking call inside one bot's handler stalls every bot in that process. The SDK isolates state, failures and quotas per bot, not CPU or the loop; run heavy or untrusted handlers in separate processes/containers (see SB-10).
* **Webhook "mark, then enqueue"**: a process killed between marking an `eventId` as seen and the durable enqueue can lose that one event when the sender retries (SB-06). Narrow window, documented trade-off.
* **Automatic-notice and cooldown tables are bounded** (LRU): an attacker controlling ≥ `cooldown_max_keys` distinct *signed* account ids inside one window could age out a victim's entry (SB-09). The platform's own limits still apply.
* **Route tokens are bearer-ish**: unknown webhook routes answer `404` (timing equalised) but known routes with bad signatures answer `401`, so the status code reveals which routes exist (SB-07). Use ≥ 128-bit random route tokens.
* **FFmpeg is third-party code** decoding files you choose. The SDK blocks manifests, URLs, devices and path escapes and strips secrets from the child environment, but decoder bugs are FFmpeg's; keep it updated and only play files you are authorised to play.

## 5. Regression tests added (all offline)

| File | Covers |
|---|---|
| `tests/security/audit/test_sec_audit_redaction_redos.py` | SA-01 (timing budget on 7 hostile shapes, `preview`, `error_from_response`, nested bodies) + secrets still redacted |
| `tests/security/audit/test_sec_audit_validators.py` | SA-02 (LF/CRLF/CR/NUL/space suffixes) + valid values still accepted |
| `tests/security/audit/test_sec_audit_network_policy.py` | SA-03 (unvalidated configs rejected by real transports, injected transports unaffected) |
| `tests/security/audit/test_sec_audit_files_and_secrets.py` | SA-04, SA-05, SA-06, SA-07 |
| `tests/security/audit/test_sec_audit_transport_e2e.py` | SA-08 + end-to-end invariants: token never in exceptions/tracebacks/SDK-frame locals/hooks/logs, redirects never followed, hostile `Retry-After` (14 values + Hypothesis), oversize/malformed bodies, multi-MB hostile error, idempotency-key misuse |
| `tests/unit/transport/test_transport_async_limiter_note.py` | SA-09 |
| `tests/unit/observability/test_obs_stdlib_logger_typing.py` | SA-10 |

## What part 2 had to audit (completed: see [section 6](#6-part-2-findings))

1. **`commands/`** — argument parser and converters (bounded, never `eval`); permission policies **fail closed** (role `None`, interactions without role, `InteractionAuthorizer`); cooldown tables bounded per user/chat/bot; `run_on_edit` double-execution; `/` and `\` parsing is opt-in; nothing derives a role from text or button ids.
2. **`middleware/`** — request middleware cannot read or replace `Authorization`, change origin/host, or add reserved headers (the `RequestSpec` re-validation plus `_CUSTOM_HEADER_RE`, see SA-02); exception middleware cannot swallow `CancelledError`; execution-order claims in `docs/middleware.md` match the code.
3. **`live/`** — FFmpeg invocation (argument lists, `-protocol_whitelist file,pipe`, no network inputs, paths starting with `-`), local-file source confinement, grants never logged/reused/persisted, kick cool-down honoured, no remote-track subscription/recording, tasks and subprocesses cleaned up on cancel.
4. **`multibot/`** — per-bot isolation (credentials, cursors, dedup, limiter keys — see SA-12), failure containment, bounded workers, shutdown.
5. **`cli/`** — token only via env/prompt (never argv), no secrets in output, **OA-01 (HIGH, bandit B613)**, explicit mutation commands, `--version` leaks nothing.
6. **`examples/`, `docs/`** — no real credentials, safe defaults (`log_content=False`, HTTPS, signature verification shown), no insecure copy-paste patterns (e.g. fetching URLs from chat, trusting `author.role` from buttons).
7. **Packaging** — wheel contents (no tests/fixtures/secrets), `pip-audit --strict` on the *built* wheel's resolved set across Python 3.11–3.14, SBOM, licence check.
8. **Real-world verification** (needs authorised test credentials, never production load): raw-upload `Content-Type` behaviour, envelope presence on live-room routes, real Redis Lua behaviour, Linux/macOS permission and `O_NOFOLLOW` assertions.

## 6. Part 2 findings

> Scope: `runtime.py`, `multibot/`, `cli/`, `__main__.py`, `live/`, `commands/`, `middleware/`, `webhook/`, `resources/`,
> `async_client.py`, `client.py`, `capabilities.py`, `__init__.py`, plus supply-chain checks across `src/`.
> Method as in part 1: manual review against master-prompt §28, adversarial probes, a **failing test before each
> fix**, `bandit`, `pip-audit`, grep proofs. A real FFmpeg 9.0.2 was used to reproduce the FFmpeg-related
> suspicion. Nothing was run against the real Anarchy API.

### 6.1 Findings

| ID | Sev | Finding | Status | Evidence |
|---|---|---|---|---|
| SB-01 | **Medium** | **Reply amplification through automatic failure notices.** `CommandApp` answered every denied command, usage error and cooldown violation (`reply_on_denied` / `reply_on_usage_error` / `reply_on_cooldown` default **on**), and those paths run *before* cooldown accounting. One chat member (no privileges) could make the bot post a reply per message: it burns the bot's `bot-send` (300 / h) and `bot-thread` (60 / 10 min) quota, spams the chat (communities may remove a noisy bot) and pins dispatcher slots while replies queue in the rate limiter (up to `max_wait`, 30 s). | **Fixed** | New `notice_cooldowns` (default `DEFAULT_NOTICE_COOLDOWNS`: 1 notice / user / 10 s and 10 / chat / minute) enforced in `CommandApp._safe_reply`, tracked in its **own** bounded table (a flood of notices can never evict real cooldowns). The command itself is still refused every time; only the reply is dropped. `notice_cooldowns=None` restores the old behaviour. `test_sec_audit2_command_notice_flood.py` (9 tests: 200× denied / usage / cooldown spam answered ≤ 2×, 500 accounts into one chat ≤ 12 notices, resumes after the interval, legitimate staff replies unaffected, memory bound). |
| SB-02 | Low | **`copy.copy(client)` silently produced a second "instance" sharing the original's connection pool, credentials, rate-limit state and `closed` flag** (pickling already failed, by accident, because `SecretToken` refuses it). This breaks the "never silently share state between instances" rule for any framework or DI container that shallow-copies objects. | **Fixed** | `AsyncAnarchyClient` and `AnarchyClient` now raise `TypeError` from `__copy__`, `__deepcopy__` and `__reduce__` (message never contains the token). `test_sec_audit2_clients.py::test_clients_refuse_copy_deepcopy_and_pickle[async\|sync]`. |
| SB-03 | Low | **FFmpeg input confinement relied on the file *extension*.** FFmpeg selects a demuxer by probing *content*, so an HLS / `ffconcat` / SDP manifest renamed `track.mp3` passed `validate_local_audio_path`. In a multi-tenant host this is the classic route to make a decoder open *other* local files (escaping `base_dir`) or URLs. **Reproduced against FFmpeg 9.0.2: it refuses all four variants itself** ("Not detecting m3u8/hls with non standard extension", "Unsafe file name"), so no exploit exists with a current build; the SDK does not pin an FFmpeg version. | **Fixed** (defence in depth) | `FFmpegSource` calls `reject_text_manifest()` before FFmpeg is ever started: known manifest signatures (`#EXTM3U`, `ffconcat`, `[playlist]`, `v=0`, `<?xml`, `<mpd`, `<asx`, `<!doctype`, `<html`, after BOM/whitespace, case-insensitive) and any first block that is plain printable *multi-line* text are refused with `AudioSourceError`. Real containers (WAV/MP3-ID3/MP3-sync/Ogg/FLAC/M4A headers) are not affected. `test_sec_audit2_live_manifest_sniff.py` (11 tests incl. a real-FFmpeg case). |
| SB-04 | Low | **The LiveKit URL from the join answer was dialled without validation.** A hostile or buggy answer could make the bot's host open a plaintext `ws://`, `http(s)`, `file:` or credentialed URL through the LiveKit client (SSRF-style egress; trust is only as good as the TLS-protected API origin). | **Fixed** | `LiveKitAdapter.connect` calls `check_grant_url()`: scheme must be `wss` (`ws` only with `allow_insecure_ws=True`), a host is required, no embedded credentials, no whitespace/control characters, ≤ 2048 chars; the error never echoes the URL or token. `test_sec_audit2_live_grant_url.py` (20 tests). |
| SB-05 | Info | `bandit -r src -c pyproject.toml` exited 1 on one Low finding (B311: `random.Random()` for restart-delay jitter in `multibot/manager.py`), and 13 `assert` narrowing sites (B101). | **Fixed** | Scoped `# nosec B311` with the reason; `[tool.bandit] skips = ["B101"]` (ruff's `S101` stays the per-site gate). `bandit` now exits **0** with no findings. |
| SB-06 | Info | **Webhook "mark, then enqueue" crash window.** `WebhookReceiver` marks the verified `eventId` as seen *before* the durable enqueue (this is what guarantees exactly one enqueue for concurrent duplicates, also across processes sharing a store). A process killed (OOM / `kill -9`) between the two steps loses that event when the sender retries: the retry is answered `200 duplicate`. A *failed* enqueue (exception) is un-marked and answered `503`, so the sender retries — only a hard crash in a window of microseconds is affected. | Accepted | Already documented in `docs/webhooks.md` (delivery guarantees: the crash window can lose that single event; use a local, fast `EventQueue` to keep it tiny). The default stores mark and enqueue in two steps; an adapter that makes both one transaction would close it. |
| SB-07 | Info | **Route existence is visible by status code** (`404` unknown route vs `401` known route, bad signature). Timing is equalised with a decoy verifier, but a status differs by design. A short guessable route token lets an attacker enumerate routes; knowing a route grants nothing without the secret. | Accepted | `docs/webhooks.md` (*Route tokens*) already recommends 32+ random characters; part 2 added the note that the status code differs by design and that a rate-limiting proxy belongs in front of public receivers. |
| SB-08 | Info | `WebhookConfig.require_https_proxy_header` checks `X-Forwarded-Proto: https`, which any *direct* client can forge; it is a misconfiguration guard, not authentication. | Docs fixed | `docs/webhooks.md` states it is only meaningful behind a proxy that overwrites the header. |
| SB-09 | Info | **LRU eviction of cooldown / owner / notice tables.** Bounded memory was chosen over unbounded: ≥ `cooldown_max_keys` (default 10 000) distinct signed account ids inside one cooldown window can age out a victim's cooldown entry. Requires that many accounts; the platform's own limits still apply. | Accepted | Tested bounded (`test_notice_state_is_bounded_under_an_identity_flood`, part-1 `test_cooldown_memory_is_bounded_under_an_identity_flood`). |
| SB-10 | Info | **One event loop per process**: a *synchronous* blocking call in one bot's handler delays every bot served by that `MultiBotManager`. State, failures, quotas and shutdown are isolated per bot; CPU and the loop are not. | Accepted | `docs/multi-bot.md` now states the boundary: run heavy or untrusted handlers in separate processes or containers (one process per bot is fully supported). |
| SB-11 | Info | `replace_token()` keeps the limiter bucket key derived from the *old* token fingerprint until a new `GET /me` identifies the bot (throttle-only effect). If the new token belongs to a *different* bot, `BotRuntime.prepare()` refuses (`ConfigurationError`: create a new client). | Accepted | The `replace_token` docstring says the cached identity is dropped because the new token may belong to another bot; use it to rotate the *same* bot's token and create a new client for a different bot. |
| SB-12 | Info | **Intermittent failure of the "no secrets in telemetry" regression test under full-suite load** (about 1 run in 4-6 with `pytest -n 8`). Root cause is **test pollution, not a leak**: `examples/isolated_docker_worker/worker.py` calls `logging.basicConfig(...)`; when an example test runs it in-process, that xdist worker's root logger stays at INFO, so httpx's *own* `HTTP Request: GET https://api.anarchyapps.org/... "HTTP/1.1 200 OK"` record (third-party, no secret: the token travels in a header only) landed in the capture of `test_secrets_urls_and_ids_never_appear_in_telemetry`, whose `"https://" not in blob` assertion looked at records from *every* logger. | **Fixed** (test) / open for the examples owner | Reproduced deterministically with `-o log_level=INFO`. The test now keeps the secret checks (`TOKEN`, `anb_`, `Authorization`) **global** over every captured record, series and span, and applies the "no URL" check to the SDK's own `AnarchyBot.*` records, plus a guard that the SDK logged something (no vacuous pass). **Open:** the examples test should snapshot/restore the root logger level and handlers (a `caplog`-style fixture) so one example cannot change logging for later tests. |
| SB-13 | Info | **`client.feed_webhook` footguns** (the router-less way to receive webhooks). It fails closed without a secret (`ConfigurationError`) and takes the bot identity from the verified body, but: (1) `secrets=` is honoured only on the *first* call, so a rotated secret passed later is silently ignored (deliveries are then rejected: an availability problem, never a bypass); (2) the first call runs `GET /me` inside the request path, which on a slow API can exceed Anarchy's 5 s window, and Anarchy never retries a timeout; (3) the receiver can only reject an oversized body after it is in memory, so an application that reads the body unbounded has no size limit. | **Docs fixed** | `BotRuntime.feed_webhook` docstring now states all three (rotate via `verifier.replace_secrets`, call `await bot.runtime.prepare()` at start-up, read the body with a size limit or use the `AnarchyBot.webhook` integrations, which do). |

### 6.2 Part-1 open items, now closed

| Part-1 ID | Status now | How |
|---|---|---|
| SA-02 (open for owners: `_ops.py` `_CURSOR_RE` / `_EVENT_TYPE_RE`, `middleware/request.py` `_CUSTOM_HEADER_RE`) | **Closed** | `.match` → `.fullmatch` (a trailing `\n` is now rejected). |
| SA-12 (32-bit token fingerprint as limiter key) | **Closed** | New `SecretToken.stable_key` (64 bits) used by `build_wiring`; the 32-bit `fingerprint` stays for log correlation only. |
| OA-01 (cli bidi characters, bandit B613 HIGH) | **Closed** | Sanitiser built from code points (`chr()`), no literal bidi character in any file (`grep -P` over `src docs tests` is empty); `bandit` clean. |
| OA-02, OA-03 (B105 / B106 false positives) | **Closed** | CLI/live code restructured, no `nosec` needed; `bandit` exits 0. |
| OA-04 (B101 × 13) | **Closed** | `skips = ["B101"]` in `[tool.bandit]`. |
| SA-16 (timing-sensitive events test) | **Closed** (test race fixed) | Final runs: 7 050 passed on Python 3.11, 3.12, 3.13 and 3.14. |

### 6.3 Controls verified with **no finding** (kept true by tests)

| Area | What was attacked | Result |
|---|---|---|
| Webhook verifier / receiver / router | Header smuggling (duplicate / obs-fold / padded names / non-text), signature length and format, replay and stale/future timestamps, chunked and lying `Content-Length` bodies, concurrent duplicates, failed enqueue, route-vs-identity confusion, secret rotation timing, unknown-route timing, resolver floods | All rejected or contained: strict single-valued headers, `v1=` + 64 lower-case hex, every secret evaluated without early exit, length check before `compare_digest`, size enforced while streaming, dedup on the **verified** `eventId`, un-mark on enqueue failure, `bot_mismatch`, decoy verifier, bounded negative cache. W's 42 attack tests plus mutation checks (14 protections removed one by one, all caught) were re-read; no gap found. |
| Framework integrations | Raw-body handling in Starlette / FastAPI / Flask, max body, headers as `(name, value)` pairs so duplicates stay visible | Raw bytes only (never a parsed model), bounded reads, `request.headers.items()` / `list(request.headers.items())`. |
| Commands / interactions | Roles from text, args, mentions or button ids; privileged button without authorizer; tokenizer length/token bombs and ReDoS; `run_on_edit` double execution; alias/`help` shadowing; echo of user text in replies | Role only from the signed `author.role`; `role is None` ⇒ denied; privileged routes fail closed without an `InteractionAuthorizer`; tokenizer linear and bounded (2000 chars, 64 tokens); converters echo parameter names, never values; built-in help does not echo the requested name; unknown commands are silent. |
| Idempotency of `ctx.reply` | Key derivation collisions | `r<n>-<eventId>`, ≤ 64 chars of `[A-Za-z0-9_-]`, unique per event and reply, redelivery cannot double-post. |
| Middleware | Reading/replacing `Authorization`, adding `Host`/`Cookie`/`X-Forwarded-*`, retargeting method/path/query/thread/idempotency key, switching body kind, mutating headers in place, swallowing `CancelledError` | `RequestSpec` freezes `headers`/`query` (`MappingProxyType`), every layer's derived spec is validated, never-allowed header list + `x-*` allow-list, no `Authorization` ever visible; every `except BaseException` in `src/` re-raises. |
| Multi-bot / runtime | Registry identity spoofing, duplicate verified identities, restart storms, startup stampede, cross-bot state, lease takeover, identity change after handlers are bound | Lookup only by the id from `GET /me`; duplicates refused; bounded restarts with jitter, terminal errors stop only that worker; startup gate; `BotRuntime.prepare()` refuses a changed identity; names validated with `fullmatch`; 100-bot isolation tests (G) fail when a token is swapped. |
| CLI | argv/env secret handling, terminal-escape and bidi injection, rich-markup injection, config-file trust, `--base-url` | No `--token`/`--secret` option exists (refused before parsing, value never echoed); output sanitised (C0/C1/DEL/bidi/line separators escaped); rich tables use `Text` cells with `markup=False`; a config file cannot approve its own network policy. |
| Live audio | Remote-track subscription / recording, grant handling, FFmpeg argv, kick cooldown, room-count races | `auto_subscribe=False`, **no** `AudioStream`/`set_subscribed`/`track_subscribed`/data-channel API anywhere in `live/` (grep proof); one microphone track; grants hidden from repr/log/exception and `reveal_token()` called at one site; FFmpeg run with an argument list, `-nostdin`, `-protocol_whitelist file,pipe`, absolute path after `-i`, secrets stripped from the child env, terminate→kill on cancel; a duplicated/spoofed `room.kicked` can only extend the cooldown (L's fix). |
| REST resources / clients | Path building with `..`, `%2e`, CRLF, Unicode digits, NUL, bool/float/None/bytes; media URL guard on every image path; use after close; repr | 23 hostile ids × 9 operations × both clients send **zero** requests; ids are ASCII-digit strings percent-encoded as one segment; `image=`, `Embed.image`, `send_embed`, `send_photo` (str and `MediaUpload`) all refused for untrusted URLs and accepted after `media.upload` or an explicit `media.trust_url`; 16 operations raise `ClosedClientError`; repr/str contain neither token nor `anb_`. |
| Supply chain | `pip-audit`, bandit, optional-extras hygiene, dangerous primitives | `pip-audit`: **no known vulnerabilities** (the project itself is skipped: not on PyPI). `bandit`: exit 0. `scripts/check_missing_extras.py`: every `AnarchyBot.*` module imports. Grep over `src/`: no `eval`/`exec`/`pickle`/`marshal`/`yaml.load`/`shell=True`/`os.system`/`os.popen`/`input()`; the only `importlib.import_module` uses resolve names from fixed internal tables (lazy exports, optional extras); no network I/O at import time (clients are constructed, never at import). |

### 6.4 Regression tests added in part 2 (all offline; 98 tests)

| File | Covers |
|---|---|
| `tests/security/audit2/test_sec_audit2_command_notice_flood.py` (9) | SB-01 |
| `tests/security/audit2/test_sec_audit2_clients.py` (58) | SB-02, hostile ids, media guard on every path, closed client, repr |
| `tests/security/audit2/test_sec_audit2_live_manifest_sniff.py` (11) | SB-03 |
| `tests/security/audit2/test_sec_audit2_live_grant_url.py` (20) | SB-04 |

Existing suites adapted (not weakened): `tests/unit/observability/test_obs_e2e_transport.py` (SB-12: secrets still asserted over *all* records; the URL assertion is scoped to `AnarchyBot.*`), `tests/unit/commands/conftest.py` and one test in `test_commands_app.py` construct their `CommandApp` with `notice_cooldowns=None`, because they assert the *content* of several notices from one user at one instant; the throttle itself is covered by the new tests.

## 7. Release security verdict

* **Critical / High findings open: none.** Part 1 found nothing above Medium; part 2 found one Medium (SB-01, fixed) and three Low (SB-02, SB-03, SB-04, all fixed) plus Info items that are accepted and documented.
* `bandit` exits 0, `pip-audit` reports no known vulnerabilities, the full suite passes (**7 050 passed, 9 platform skips, 0 failed** on each of Python 3.11, 3.12, 3.13 and 3.14 in the final run; the earlier intermittent failures were the test-isolation issue SB-12, now fixed, and the timing-sensitive events test SA-16) and every touched file is clean under `ruff`, `mypy --strict` and `pyright` strict.
* **Not verified, and therefore not claimed:** behaviour against the real Anarchy service (raw-upload `Content-Type`, envelope presence on live-room routes, real LiveKit negotiation), Redis Lua scripts against a real server (fakeredis only), POSIX-only controls on this Windows host (`0600` SQLite, `O_NOFOLLOW`, FIFO/symlink/device tests are skipped here and run on Linux CI), and third-party code (FFmpeg, LiveKit, httpx, pydantic) beyond `pip-audit`. This is an engineering review, not an independent penetration test.
* Recommended before a production roll-out: run the suite on Linux and macOS CI, run the opt-in live tests with a dedicated test bot, front public webhook receivers with a rate-limiting proxy, and re-run `pip-audit` against the built wheel's resolved set.
