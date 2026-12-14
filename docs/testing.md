# Testing your bot

The SDK ships `AnarchyBots.testing`, everything you need to test a bot **without the network, without real credentials
and without waiting**:

| Tool | What it is |
|---|---|
| `FakeAnarchyServer` | an in-process, stateful fake of **every** documented endpoint, with the upstream error causes, idempotency, cursors, rate-limit emulation, webhooks and live rooms |
| `FakeClock` | virtual time for retries, rate limits, polling pauses and cooldowns |
| `sign_webhook` / `reference_verify` | produce correctly signed webhook deliveries; an independent copy of the upstream reference verifier |
| `factories` | valid synthetic payloads: identities, events, messages, embeds, images |

None of it contacts the real Anarchy API, and none of it contains real credentials. (The SDK's own test-suite is built on the
same fake; the examples on this documentation site are executed against it.)

## Your bot against the fake

```python
# doctest: run
import asyncio

from AnarchyBots import AsyncAnarchyClient
from AnarchyBots.testing import FakeAnarchyServer

fake = FakeAnarchyServer()
account = fake.create_bot(kind="developer", name="Test bot")  # .token is a synthetic anb_... token
chat = fake.add_thread(title="General")
fake.add_bot_to_thread(account, chat)  # what a community leader does in the app
ana = fake.create_user("Ana", role=101)  # role 101 = leader


async def main() -> None:
    async with AsyncAnarchyClient(
        token=account.token, httpx_transport=fake.async_transport()
    ) as bot:
        await bot.send_message(chat.thread_id, "hello")
        sent_requests = fake.requests_to(
            "POST /threads/:threadId/messages"
        )  # everything is recorded
        assert len(sent_requests) == 1
        print(len(chat.messages), "message stored in the fake chat")


asyncio.run(main())
```

`httpx_transport=` takes an `httpx` transport, so **the SDK's own connection pool, retries, rate limiter and parsing run
exactly as in production**; only the socket is replaced. The synchronous client takes `fake.sync_transport()`.

## Simulating people

The fake lets people act, and the resulting events arrive the way upstream would deliver them (a message event with the
parsed `command`, an `interaction` when a button is pressed, `message.deleted`, `room.*`, `thread.added`...):

```python
# doctest: run
import asyncio

from AnarchyBots import AsyncAnarchyClient, Button
from AnarchyBots.testing import FakeAnarchyServer

fake = FakeAnarchyServer(
    queue_starts_active=True
)  # upstream only keeps events once you poll; this keeps them from the start
account = fake.create_bot(name="Test bot")
chat = fake.add_thread()
fake.add_bot_to_thread(account, chat)
ana = fake.create_user("Ana")


async def my_bot(bot: AsyncAnarchyClient) -> None:
    """The code under test: answer !ping with a button."""
    page = await bot.events.poll(after="0", wait=0)
    for event in page.events:
        if event.type == "message" and event.command and event.command.name == "ping":
            await bot.messages.send(
                event.thread_id, "pong", buttons=[Button(id="again", label="Again")]
            )


async def main() -> None:
    fake.say(chat, ana, "!ping")  # Ana writes in the chat
    async with AsyncAnarchyClient(
        token=account.token, httpx_transport=fake.async_transport()
    ) as bot:
        await my_bot(bot)
    reply = list(chat.messages.values())[-1]  # the fake keeps messages in a dict keyed by id
    print("bot answered:", reply.content)


asyncio.run(main())
```

Other helpers on the fake: `press_button`, `edit_user_message`, `delete_user_message`, `push_event(type, ...)`, `add_live_room`,
`user_join_room`, `kick_bot`, `end_room`, `set_webhook`, `rotate_token`, `revoke`, `create_bot(kind="community", ...)`.

## Failures, retries and time

`fake.fail_next(method, path_pattern, ...)` queues a failure; `FakeClock` makes the SDK's waiting instant:

```python
# doctest: run
import asyncio

from AnarchyBots import AsyncAnarchyClient
from AnarchyBots.testing import FakeAnarchyServer, FakeClock

fake = FakeAnarchyServer()
account = fake.create_bot()
chat = fake.add_thread()
fake.add_bot_to_thread(account, chat)
clock = FakeClock()

# The message is stored, then the answer is lost (a connection reset): the classic "did it post or not?"
fake.fail_next("POST", "/threads/*/messages", drop_response=True)
# Then the server asks us to wait 2 s once.
fake.fail_next("GET", "/me", cause="rate_limited", headers={"Retry-After": "2"})


async def main() -> None:
    async with AsyncAnarchyClient(
        token=account.token, httpx_transport=fake.async_transport(), clock=clock
    ) as bot:
        sent = await bot.send_message(chat.thread_id, "exactly once")
        assert sent.replayed and len(chat.messages) == 1  # retried with the same Idempotency-Key
        await bot.me()
        assert clock.total_slept >= 2.0  # it waited Retry-After... in virtual time, instantly


asyncio.run(main())
```

`fail_next` options: `status=`, `cause=` (any documented error), `body=` (even invalid JSON or HTML), `headers=`, `times=`, `delay=`,
`drop_response=True` (processed, answer lost), `drop="reset" | "timeout" | "protocol"` (after processing) or
`"connect" | "connect_timeout" | "pool" | "tls" | "dns"` (before processing). `fake.enable_rate_limits()` makes the fake enforce
the real upstream rules (`429` + `Retry-After` + `X-RateLimit-Rule`).

!!! tip "Use the same clock on both sides"
    `FakeClock` starts at a fixed virtual time. If you also verify webhook timestamps (which compare against wall-clock
    seconds), give the verifier the same `FakeClock` or keep the real clock on both sides.

## Webhooks

`sign_webhook` produces the headers a real delivery carries: `X-Anarchy-Bot-Timestamp`, `X-Anarchy-Bot-Signature: v1=<hex>`,
`X-Anarchy-Bot-Event-Id`, `X-Anarchy-Bot-Attempt` (HMAC-SHA256 over `<timestamp>.<raw body>`, exactly as upstream documents).

```python
# doctest: run
import json

from AnarchyBots.exceptions import WebhookVerificationError
from AnarchyBots.testing import factories, sign_webhook
from AnarchyBots.webhook import WebhookVerifier

SECRET = "whsec_test_0123456789abcdef"  # synthetic
BOT_ID = "6f1c2b9e-3d4a-4e5f-8a7b-1c2d3e4f5a6b"

event = factories.make_event("message", bot_id=BOT_ID)
body = json.dumps(event).encode()  # the RAW bytes are what is signed
headers = sign_webhook(body, SECRET)

verifier = WebhookVerifier([SECRET])
delivery = verifier.verify(body, headers, expected_bot_id=BOT_ID)
print(delivery.event.type, delivery.event_id)

try:
    verifier.verify(body + b" ", headers, expected_bot_id=BOT_ID)  # one byte changed
except WebhookVerificationError as exc:
    print("rejected:", exc.reason)
```

To test your whole receiver (HTTP layer, dedup, queue) see the *Testing* section of [Webhooks](webhooks.md).
`reference_verify` is a transcription of the upstream `verify` function, handy as an independent oracle in your own tests.

## pytest

The SDK's tests use `pytest` with `pytest-asyncio` in auto mode. A typical fixture:

```python
# doctest: skip
import pytest
import pytest_asyncio

from AnarchyBots import AsyncAnarchyClient
from AnarchyBots.testing import FakeAnarchyServer, FakeClock


@pytest.fixture
def fake() -> FakeAnarchyServer:
    server = FakeAnarchyServer(queue_starts_active=True)
    account = server.create_bot(name="Test bot")
    server.add_bot_to_thread(account, server.add_thread())
    server.account = account  # keep it simple: attach what the tests need
    return server


@pytest_asyncio.fixture
async def bot(fake: FakeAnarchyServer):
    async with AsyncAnarchyClient(
        token=fake.account.token, httpx_transport=fake.async_transport(), clock=FakeClock()
    ) as client:
        yield client


async def test_pong(bot, fake): ...
```

Keep each test's world private (a new `FakeAnarchyServer` per test): the fake holds all state in the instance, never in module
globals, so tests cannot leak into each other.

## A real local port (benchmarks, containers)

`fake.serve()` runs the same fake behind a real socket in a background thread (needs `uvicorn`). Because a plain-`http`
custom origin is a deliberate, administrator-only decision, say so explicitly:

```python
# doctest: run
from AnarchyBots import AnarchyClient, ClientConfig
from AnarchyBots.config import HTTPConfig, NetworkConfig
from AnarchyBots.testing import FakeAnarchyServer

fake = FakeAnarchyServer()
account = fake.create_bot()

with fake.serve() as running:  # http://127.0.0.1:<random port>
    config = ClientConfig(
        http=HTTPConfig(base_url=running.base_url),
        network=NetworkConfig(
            admin_approved=True, allow_custom_base_url=True, allow_insecure_http=True
        ),
    )
    with AnarchyClient(token=account.token, config=config) as bot:
        print(bot.me().bot.name)
```

## Opt-in tests against the real API

The repository has a `live_api` marker for tests that talk to the real service. They are **skipped unless you opt in** with a
dedicated test bot and test community that you are authorized to use (`ANARCHY_LIVE_TEST_TOKEN`,
`ANARCHY_LIVE_TEST_THREAD_ID`), and they must never generate load: no load testing, ever, against the production API.
