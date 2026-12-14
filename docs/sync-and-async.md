# Synchronous and asynchronous clients

Both clients have the same REST functionality and the same semantics.

```python
from AnarchyBots import AnarchyClient, AsyncAnarchyClient

with AnarchyClient(token=TOKEN) as bot:  # blocking, thread-safe, no event loop involved
    identity = bot.me()
    bot.send_message("48213", "Hello from Python!")

async with AsyncAnarchyClient(token=TOKEN) as bot:  # async-first
    identity = await bot.me()
    await bot.send_message("48213", "Hello from Python!")
```

## One implementation

All REST behaviour - request building, validation, idempotency keys, the media allow-list, response parsing, the
read-then-write gallery helpers, the edit-window fallback - exists **once**, as sans-IO code in
`AnarchyBots.resources._ops`. An operation is plain data (a `RequestSpec` plus a pure `parse` function); a multi-step
helper is a generator of steps. The two clients are thin drivers:

* `AnarchyClient` executes steps with `httpx.Client`; it **never** calls `asyncio.run` and never needs a loop, so it is
  safe inside code that already runs an event loop (use the async client there anyway, not `run_in_executor` tricks).
* `AsyncAnarchyClient` executes the same steps with `httpx.AsyncClient`; blocking file reads run in a worker thread.

Retry classification, rate limiting, error mapping and hooks live in the shared transport executor
(`AnarchyBots.transport`). A test (`test_both_clients_expose_the_same_public_surface`) asserts that both clients and all
resource namespaces expose identical public names and signatures; the only intentional difference is
`events.stream(should_stop=...)` for the blocking iterator.

## Lifecycle

* `async with` / `with`, or call `await bot.aclose()` / `bot.close()` yourself. Closing is idempotent and
  cancellation-safe; `aclose(grace=5.0)` waits up to 5 s for in-flight requests. Afterwards every call raises
  `ClosedClientError`.
* One client owns one connection pool; **never create a client per call**. Create it once per bot and share it between
  tasks (async) or threads (sync).
* Cancelling an awaiting task releases its rate-limit reservation and connection. The outcome of a state-changing request
  is then unknown - give sends an `idempotency_key` if you need to find out.

## Event handling

REST calls and `events.poll()` / `events.stream()` exist on both clients. The framework pieces that are inherently
event-loop based - the dispatcher (`@bot.on`), the command framework, live audio and the multi-bot manager - are
**async only**.

```python
async with contextlib.aclosing(bot.events.stream()) as events:
    async for event in events:
        ...

for event in bot.events.stream(should_stop=shutdown.is_set):  # sync: checked between polls
    ...
```
