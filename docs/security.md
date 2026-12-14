# Security guide

`AnarchyBots` is an **unofficial** SDK. It defends the things it can control (credential handling,
transport, parsing, local files, webhook verification) and gives you the building blocks for the things only
your application can decide (who may command the bot, what you store). This page is the short version;
the audit trail is in [`security-assessment.md`](security-assessment.md) and the policy for reporting issues is
in `SECURITY.md` in the repository root.

## 1. The bot token is a password

The token sends messages **and**, for a bot without a webhook, reads every event. Treat it like a database
password.

```python
from AnarchyBots import AsyncAnarchyClient
from AnarchyBots.auth import EnvCredentialProvider

# Opt in to the environment explicitly; the SDK never reads it behind your back.
async with AsyncAnarchyClient(credentials=EnvCredentialProvider("ANARCHY_BOT_TOKEN")) as bot:
    ...
```

* Keep it in an environment variable or a secrets manager, **never** in a repository, an image layer, a
  command-line argument (visible in `ps`) or a log. `.env` files are git-ignored; `.env.example` holds only
  placeholders.
* `SecretToken` prints as `SecretToken('anb_…***')` in `repr`, `str` and f-strings, cannot be pickled, and
  compares in constant time. `token.reveal()` and the `Authorization` header value print as `'***'` in any
  `repr` (so a locals-capturing traceback or debugger does not show them) while behaving as a normal string.
* Each client owns its own credentials, connection pool, rate-limit state and cursor. Two bots never share
  state implicitly; give every bot its own client.
* **Rotation.** If a token leaks or you are unsure, generate a new one in *Settings › Developers* (the old one
  stops working immediately) and call `bot.replace_token(new_token)`. A rotated/deleted/banned bot's `401
  invalid_token` is **never retried**.
* A token that does not look like `anb_…` is still accepted (the format is advisory); whitespace, control
  characters and anything beyond printable ASCII are rejected (header-injection defence).

## 2. Network and TLS: where the token may go

Out of the box the client talks only to `https://api.anarchyapps.org`, verifies certificates, ignores
`HTTP_PROXY`/`SSL_CERT_FILE`/`.netrc` (`trust_env=False`), ignores cookies, asks for uncompressed answers and
**never follows a redirect** (a 3xx is a `ProtocolError`), so the `Authorization` header cannot leave the
configured origin.

Anything that changes *where credentials or traffic go* is an **administrator decision** that must be made in
code, not by an end user or by environment variables:

| You want | You must set |
|---|---|
| A different API origin (a staging/mock server) | `NetworkConfig(admin_approved=True, allow_custom_base_url=True)` |
| Plain `http://` (local mock servers only) | + `allow_insecure_http=True` |
| An outbound proxy | `NetworkConfig(admin_approved=True, proxy_url=…)` (the URL, which may contain credentials, is a `SecretStr`) |
| A private CA bundle | `admin_approved=True` and `HTTPConfig(verify_tls="/path/ca.pem")` |
| Turn TLS verification off | `admin_approved=True, allow_insecure_tls=True` — **do not do this outside a throw-away test** |

```python
from AnarchyBots.config import ClientConfig

config = ClientConfig.development(
    local_base_url="http://127.0.0.1:8080"
)  # explicit, code-level decision
```

* `ClientConfig.from_env()` ignores `ANARCHY_API` / `ANARCHY_PROXY_URL` unless you pass
  `allow_network_from_env=True`. In a multi-tenant service never feed tenant-supplied values to these options.
* The policy is **re-checked when a real transport is created**, so even a config assembled with
  `model_construct` cannot send the token to an unapproved origin.
* A proxy never changes the platform's quotas, and the SDK never rotates proxies: do not use proxies to get
  around rate limits (it would also break the shared per-address limit).
* **SOCKS5** (`socks5://` / `socks5h://`, extra `[socks]`): the request really goes through the proxy and the proxy resolves
  the API host name (no local DNS lookup); a failing proxy (wrong password, refused CONNECT, not listening) is a
  `NetworkError` and the SDK never falls back to a direct connection. The proxy URL (user name and password) is a
  `SecretStr` and is absent from every repr, dump, log record and exception message. `httpcore` itself prints the SOCKS
  credentials when its `httpcore.socks` logger is at DEBUG: the SDK attaches a scrubbing filter to that logger the first time a
  client with a SOCKS5 proxy is built. All of this is tested end to end against a local SOCKS5 server
  (`tests/integration/rest/test_rest_socks5_proxy.py`).
* The proxy applies to the SDK's HTTP transport **only**. LiveKit audio (`[live]`), FFmpeg, Redis and your own webhook endpoint
  do not use it: route those at the network level (container egress rules) if they must be restricted.

## 3. Logging and diagnostics

* The SDK never configures global logging. It writes to the `AnarchyBots.*` loggers.
* Exceptions, `repr`s, hook views and log records are redacted: `anb_…` tokens, `Authorization`/`Bot`/`Bearer`
  values, LiveKit JWT grants, webhook signatures (`v1=…`), URL passwords (proxy URLs) and `token=`/`secret=`
  style fields. Server text echoed into an error is bounded and redacted, and the *exact* token is also
  removed from it.
* Chat **content is not logged** by default (`LoggingConfig.log_content=False`); content-like fields become
  `<content redacted len=N>`.
* Redaction is shape-based for secrets the SDK does not know. Add your own:

```python
import logging
from AnarchyBots.observability import InstanceLogger

log = InstanceLogger(logging.getLogger("myapp.bot"), secrets=[my_database_password])
```

* If you attach your own handler to `AnarchyBots.*`, add `AnarchyBots.observability.RedactingFilter` to it.
* Metrics use a fixed, low-cardinality label set (endpoint template, method, status class, error cause,
  rule). Never add user, message or thread identifiers as labels.
* Error reporters that capture local variables (Sentry with `include_local_variables`, `rich` tracebacks with
  `show_locals`) are covered for the token (masked `repr`), but may still show **your** variables: scrub them.

## 4. Webhooks: verify everything, trust the body

Use the framework-independent core (or the Starlette / FastAPI / Flask adapters; see
[`webhooks.md`](webhooks.md)):

```python
from AnarchyBots.webhook import WebhookVerifier

verifier = WebhookVerifier([current_secret, previous_secret])  # both accepted during a rotation
delivery = verifier.verify(
    raw_body, request_headers, expected_bot_id=BOT_ID
)  # raises WebhookVerificationError
```

What the verifier enforces: HMAC-SHA256 over `<timestamp>.<raw body>`; the signature is exactly `v1=` + 64
lowercase hex characters (the length is checked **before** the constant-time compare); the timestamp is ASCII
digits, **no older than 5 minutes and not in the future**; duplicated security headers are rejected; every
configured secret is checked with no early exit; the body is parsed **only after** the signature is valid, with
size and depth limits; the verified body's `botId` must be the bot this endpoint serves.

Rules for your handler:

1. Pass the **raw bytes** (before any JSON parsing or re-serialisation).
2. Identity comes from the **verified body**, never from the route, a header or `X-Anarchy-Bot-Event-Id`
   (those are unsigned and meant for logs).
3. De-duplicate on the verified `eventId` (the receiver does this atomically, also for concurrent deliveries).
4. Answer 2xx only after durable acceptance; do slow work **after** responding (Anarchy waits 5 s and does not
   read the answer). A failed enqueue must not be acknowledged; the receiver un-marks the id so the retry works.
5. Give each bot its own route and secret; unknown routes are rejected with the same work as a bad signature.
6. Put a reverse proxy/rate limit in front of a public receiver: verification costs CPU.
7. Changing a bot between polling and webhook delivery is done in the app/portal, not through the SDK.

## 5. Chat text is untrusted input

A chat member chooses every character of a message, a nickname and a command argument.

* **Never fetch a URL a person typed.** The SDK never does, and `media.upload()` accepts bytes or local
  paths, not URLs. For images use only the URL returned by `POST /media`: the client **refuses to send any
  other URL** as `image`/`embed.image` (`UntrustedMediaUrlError`). If you stored a URL from an earlier upload,
  re-allow it explicitly with `bot.media.trust_url(url)`.
* Do not build shell commands, SQL, HTML or prompts by concatenating chat text. If you use FFmpeg, pass only
  files from **your own** list (never chat-supplied paths or URLs).
* Local files: pass `base_dir=` when a path comes from anyone but you; the reader refuses URLs, UNC paths,
  devices and non-regular files and bounds the read to the upload limit.
* Images are identified by their bytes (magic numbers), not by extension or declared type. If you enable the
  optional Pillow processing, input is checked against pixel and frame budgets **before** decoding.

## 6. Who may command the bot

* Decide by `message.author.role` (`100` Agent, `101` leader, `102` curator; `None` for non-members). The SDK
  helper `event.is_staff` is **fail-closed**: a missing role is *not* staff.
* **A button press carries no role.** `interaction` events identify the user, never their rank, so
  `InteractionEvent.is_staff` is always `False`. For privileged buttons, record out-of-band who may press
  what (for example `message_id → owner uid` stored by *your* code when you sent the message) and check it;
  if you cannot establish authorization, refuse. Never encode a role or permission in a button `id`.
* Never read a role, an id or a permission out of the message text.
* `message.edited` has the same shape as `message`; do not run an edited command twice.
* **A refused command must not become a spam machine.** Any chat member can send a denied, malformed or
  rate-limited command as fast as the chat allows. `CommandApp` throttles its automatic failure notices
  (one per user per 10 s, ten per chat per minute; see [`commands.md`](commands.md)) so the refusal is
  silent after the first answer and the bot's own send quota is not spent on an attacker. If you write your
  own error handlers, apply the same discipline: answer once, then stay quiet.

## 7. Store as little as possible

* The SDK stores no chat content by default. Cursors and de-dup ids are ids only; they are namespaced by the
  **verified bot id**, so one database can serve many bots without crossing data.
* The optional webhook queue and any of your own caches may hold chat text. Register a purger so deletions
  propagate:

```python
class MyPurger:  # implements AnarchyBots.storage.MessageContentPurger
    async def purge(self, bot_id: str, thread_id: str, message_id: str) -> None: ...


dispatcher.add_purger(MyPurger())  # called on every `message.deleted` event
```

* Do not build profiles of people. Do not log nicknames or message text unless you have a reason and a
  retention policy.
* SQLite state files are created owner-only (`0600`, directory `0700`) on POSIX; on Windows rely on the
  directory ACL. Protect Redis with authentication and TLS (`rediss://`) — the Redis URL is held as a secret.

## 8. Retries, duplicates and rate limits are safety features

* A message send carries **one** `Idempotency-Key` for all of its retries (same key, byte-identical body). The
  client refuses to reuse a key with a different body, and will not retry beyond the 10-minute window.
* If the outcome of a state-changing request is unknown (timeout after the request left, connection reset), you
  get `DeliveryUncertainError`: check the chat before sending again.
* Limits are charged on every attempt, including retries, exactly like upstream; `Retry-After` is honoured
  and capped; there is a bounded wait queue. Share one `IPCoordinator` between bots on the same address.
  In a distributed deployment point every worker at the same Redis limiter backend.

## 9. Docker, CI and secrets

* Pass the token as an environment variable or a mounted secret (`docker run -e`, Compose `secrets:`, Kubernetes
  `Secret`), not a build argument or a baked-in file. Run as a non-root user with a read-only root filesystem
  and a writable volume for the SQLite state.
* Never print `docker inspect`/`env` output in CI logs; mask `ANARCHY_BOT_TOKEN` and the webhook secret.
* Pin and audit dependencies: `pip-audit` and `bandit` run in CI; the core depends only on `httpx` and
  `pydantic`. Optional extras (`redis`, `media`, `live`, `webhook`, …) add their own risk surface only when
  installed.
* Tests use `AnarchyBots.testing.FakeAnarchyServer`; real-API tests are opt-in (`-m live_api`) and must use a
  dedicated test bot and community — never load-test the production API.

## 10. Checklist before going live

- [ ] Token and webhook secret come from a secret store; neither is in git, an image or argv.
- [ ] `ClientConfig` uses the default origin and TLS verification; any network override is deliberate and in code.
- [ ] Webhook handler verifies the raw body, checks `expected_bot_id`, de-duplicates on the verified `eventId`
      and acknowledges only after durable enqueue.
- [ ] Privileged commands check `author.role` (fail-closed); privileged buttons have an out-of-band authorizer.
- [ ] No code path fetches URLs, runs shell commands or builds queries from chat text.
- [ ] A purger deletes stored copies on `message.deleted`; retention for queued events is set.
- [ ] Logs are free of tokens/secrets (grep a staging log for `anb_`, `v1=`, `eyJ`), content logging is off.
- [ ] Handlers are idempotent (delivery is at-least-once) and shutdown is graceful.
- [ ] `pip-audit`, the test-suite and a real-Redis/Linux run are green for the versions you deploy.
