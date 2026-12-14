# Middleware

A small composable **onion**: a middleware is `async def mw(subject, call_next)`. `subject` is whatever flows
through the stack and `await call_next(subject)` continues with the rest of the chain. The same machinery
serves four places:

| Stack | Subject | Where |
|---|---|---|
| request | `RequestSpec` → `ApiResponse` | around `transport.request()` (`AsyncMiddlewareTransport`) |
| event | `Event` | `EventDispatcher.add_middleware(mw)` (owned by `AnarchyBots.events`) |
| command | `CommandContext` | `CommandApp.use(mw)` |
| interaction | `InteractionContext` | `CommandApp.use_interaction(mw)` |

## Execution order

Middleware run in **registration order on the way in** and **reverse order on the way out**; the first one
added is the outermost layer.

```text
stack.add(A); stack.add(B)

A(before) ─▶ B(before) ─▶ terminal ─▶ B(after) ─▶ A(after)
```

* A layer may call `call_next` zero times (veto / short-circuit), once (normal) or several times (retry).
* Exceptions propagate outwards through every layer exactly like nested `try` blocks. To translate or swallow
  an error do it explicitly (`ErrorMiddleware`); `asyncio.CancelledError`, `KeyboardInterrupt` and `SystemExit`
  are never intercepted by anything in this package.
* The compiled chain is cached and rebuilt only when the stack changes, so the steady-state cost is one Python
  call per layer. Stacks are bounded (32 layers by default).
* Nothing is global: create a stack per client/app. Two bots never share middleware state unless you share the
  objects yourself.

Where the pieces sit in a full request, innermost last:

```text
your request middleware (this page)  ─▶  rate limiter (charged on EVERY attempt)  ─▶  transport hooks
   ─▶  Authorization header added by the transport  ─▶  HTTP  ─▶  retry/idempotency engine around the attempts
```

Rate limiting, authentication and retries are **engine components**, not middleware: the transport already
runs them for every attempt (`AnarchyBots.rate_limits`, `AnarchyBots.auth`, `AnarchyBots.retry`). Configure
them through `ClientConfig`; do not re-implement them as layers.

## Request middleware and its guard rails

```python
from dataclasses import replace
from AnarchyBots.middleware import AsyncMiddlewareTransport


async def tag_tenant(spec, call_next):
    return await call_next(replace(spec, headers={**spec.headers, "X-Tenant-Id": "acme"}))


transport = AsyncMiddlewareTransport(real_transport, [tag_tenant])
```

A request layer sits between your code and the network, so the SDK enforces what it may **not** do. Violations
raise `MiddlewareViolationError` and nothing is sent:

* **No credentials.** A `RequestSpec` has no `Authorization` header (the transport adds it after the chain) and
  refuses `Authorization`, `Cookie`, `Host`, `Content-Length` … at construction.
* **No retargeting.** `method`, `endpoint`, `path`, `query`, `thread_id`, `safety`, `idempotency_key`,
  `long_poll_wait`, `expect_envelope` and `allow_empty` must be identical in the spec handed to `call_next`.
  There is no way to change the origin at all: the transport owns the base URL.
* **Header allowlist.** Headers a layer *adds* must look like custom `X-*` headers, minus routing/forwarding
  ones (`X-Forwarded-*`, `X-HTTP-Method-Override`, `X-Original-URL`, `X-Api-Key`, `X-Anarchy-*`,
  `X-RateLimit-*` …). `extra_allowed_headers=[...]` widens it for harmless extras (never credential headers).
* **Body kind.** JSON stays JSON; raw bytes stay raw bytes with the same `content_type`.
* **Responses.** `response_middleware(fn)` post-processes the `ApiResponse` (it may replace `data`, never the
  HTTP status).

The synchronous client uses `MiddlewareTransport` with plain (non-async) functions and `SyncMiddlewareStack`.

To only *observe or veto* requests you do not need middleware: transport hooks (`on_request`, `on_response`,
`on_error`, `on_retry`) receive redacted frozen views and an exception from `on_request` aborts the call.

## Ready-made middleware

All of them work for any subject and only look at a safe description of it (`describe_subject`): kind, a
low-cardinality name (endpoint template / event type / command name / button route) and the event type. Chat
content, user ids, message ids, tokens and request bodies are never read, logged or used as metric labels.

| Class | What it does |
|---|---|
| `LoggingMiddleware` | start/end with duration and outcome; failures log the exception **type** only (opt in to messages) |
| `TimingMiddleware(callback)` | `callback(info, seconds, outcome)`; a failing callback is logged, never raised |
| `MetricsMiddleware(recorder)` | event/command latency + outcome through the bounded-cardinality recorders of `AnarchyBots.observability` (requests come from `ObservabilityHooks`) |
| `PolicyMiddleware(predicate)` | gate on your own sync/async predicate; **fails closed** |
| `ErrorMiddleware(handler)` | translate an error, or suppress it *explicitly* with a logged reason |

`PolicyMiddleware` allows only on a clear `True` / `PolicyDecision.allow()`. A falsy or non-boolean answer, or
an exception in the predicate, **denies** (the exception is logged by type). `deny="raise"` (default) raises
`PolicyDeniedError`; `deny="skip"` quietly drops an *event* (requests always raise: they must produce a
response).

## Example: a SaaS tenant policy without touching SDK internals

Your platform runs many customers' bots and needs to refuse work for suspended tenants, over-quota tenants and
blocked chats, and to stamp every API call with the tenant for your own audit log. None of it needs SDK
internals: a predicate and one header.

```python
import logging
from dataclasses import replace

from AnarchyBots.middleware import (
    AsyncMiddlewareTransport,
    LoggingMiddleware,
    PolicyDecision,
    PolicyMiddleware,
)
from AnarchyBots.commands import CommandApp

log = logging.getLogger("saas.policy")


def make_policy(tenant_id: str, plans: "PlanService"):
    async def allowed(subject) -> PolicyDecision:
        # `subject` is a RequestSpec, an Event or a command context. Use only what you need.
        if await plans.is_suspended(tenant_id):
            return PolicyDecision.deny("tenant suspended")
        endpoint = getattr(subject, "endpoint", None)  # present on RequestSpec only
        if (
            endpoint
            and endpoint.startswith("POST /threads")
            and await plans.over_message_quota(tenant_id)
        ):
            return PolicyDecision.deny("message quota exhausted")
        thread_id = getattr(subject, "thread_id", None)
        if thread_id and await plans.is_blocked_chat(tenant_id, thread_id):
            return PolicyDecision.deny("chat blocked")
        return PolicyDecision.allow()

    return allowed


def stamp_tenant(tenant_id: str):
    async def middleware(spec, call_next):
        return await call_next(replace(spec, headers={**spec.headers, "X-Tenant-Id": tenant_id}))

    return middleware


# outbound API calls: policy first (outermost), then audit stamp
transport = AsyncMiddlewareTransport(
    real_transport,
    [PolicyMiddleware(make_policy(tid, plans), name="tenant"), stamp_tenant(tid)],
)

# inbound commands: refuse quietly while suspended
app = CommandApp(bot)
app.use(PolicyMiddleware(make_policy(tid, plans), deny="skip", name="tenant"))
app.use(LoggingMiddleware(log))
```

If `plans` is unreachable the predicate raises, and `PolicyMiddleware` **denies** (and logs the exception type)
instead of letting traffic through. The audit header passes the allowlist because it is a plain custom `X-*`
header; a layer that tried `Authorization` or changed the path would be rejected with
`MiddlewareViolationError`, so a buggy or malicious layer cannot leak the bot token or redirect a call.

## Writing your own

```python
async def timing(subject, call_next):
    started = time.monotonic()
    try:
        return await call_next(subject)
    finally:
        record(describe_subject(subject).name, time.monotonic() - started)
```

Keep layers small and side-effect free where possible, never log `subject` itself (it may hold chat text),
let `CancelledError` propagate (do not catch bare `Exception`/`BaseException` and swallow it), and remember a
layer that calls `call_next` more than once repeats the work below it.
