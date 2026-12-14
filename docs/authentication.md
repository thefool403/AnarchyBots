# Authentication

Every request carries one header, exactly as the [upstream reference](https://api.anarchyapps.org/developers/bots#auth)
specifies:

```text
Authorization: Bot anb_…
```

The token is shown **once** when the bot is created in **Settings › Developers** (community bots: the Agent creates
it in *ACM › Community bot*). Treat it like a password: for a bot without a webhook it can also read the bot's events.
If you lose it or suspect it leaked, generate a new one - the old one stops working at once. The SDK has no way to
create tokens and never tries: there is no undocumented token mechanism in it.

## Giving the client a token

```python
# doctest: run
import asyncio

from AnarchyBots import AsyncAnarchyClient


async def main() -> None:
    async with AsyncAnarchyClient(token=TOKEN) as bot:
        print((await bot.me()).bot.name)


asyncio.run(main())
```

Exactly one of `token=` or `credentials=` is required. **Nothing is read from the environment implicitly**: if you
want that, say so (`EnvCredentialProvider`, below).

## What the SDK guarantees

| Guarantee | How |
|---|---|
| The token is never printed | held in a [`SecretToken`][AnarchyBots.auth.SecretToken]: `repr`/`str`/`format` show `SecretToken('anb_…***')`; it refuses pickling; `copy` returns the same object; equality is constant-time |
| The token is never in a URL | only the `Authorization` header carries it, and only the transport adds it |
| The token never reaches another host | redirects are disabled (`follow_redirects=False`); any `3xx` is a `ProtocolError`; the header is only sent to the configured origin |
| The token is not in logs, metrics or exceptions | logging/metrics redact it; every exception `str()` is redacted, including the chained `__cause__` |
| Bad tokens are rejected locally | empty, longer than 512 characters, non-printable-ASCII, whitespace or control characters (this also closes header injection through `\r\n`) → `ConfigurationError` |
| Clients never share credentials | each client holds its own provider; there is no module-level credential state |
| A rejected token is not retried | `401 invalid_token` is never retried: a wrong or rotated token cannot start working by waiting |

The upstream docs do not promise a token format, so the `anb_` prefix is **not** enforced. `looks_like_bot_token()`
is an advisory check used by diagnostics only.

```python
# doctest: run
from AnarchyBots import SecretToken

secret = SecretToken(TOKEN)
print(secret)  # SecretToken('anb_…***') - safe to log by accident
assert TOKEN not in repr(secret) and TOKEN not in str(secret)
print(secret.fingerprint)  # short, non-reversible id that is safe to log or use as a metric label
```

`SecretToken.reveal()` returns the real value; the SDK calls it in exactly one place (building the header).

## Credential providers

A provider is asked for the token **before every attempt**, so a rotated token takes effect without restarting.

| Provider | Use it for |
|---|---|
| `StaticCredentialProvider(token)` | what `token=` creates for you |
| `EnvCredentialProvider("ANARCHY_BOT_TOKEN")` | opt-in: re-reads the variable on every call (external rotation) |
| `CallableCredentialProvider(fn)` | `fn()` returns the current token: a secret-manager cache, a file you refresh, a tenant table |

Providers must be cheap and non-blocking (no network or disk I/O inside `get_token`); refresh in a background task and
let the provider return the cached value. Implement the one-method `CredentialProvider` protocol for anything else.

```python
# doctest: run
import asyncio

from AnarchyBots import AsyncAnarchyClient, CallableCredentialProvider

vault = {"current": TOKEN}  # stand-in for a secret manager that a background task keeps fresh
provider = CallableCredentialProvider(lambda: vault["current"])


async def main() -> None:
    async with AsyncAnarchyClient(credentials=provider) as bot:
        await bot.me()
        vault["current"] = TOKEN  # you rotated the token: the next request uses the new value
        await bot.me()


asyncio.run(main())
```

## Replacing a token explicitly

```python
# doctest: run
from AnarchyBots import AnarchyClient

with AnarchyClient(token=TOKEN) as bot:
    bot.me()
    bot.replace_token(TOKEN)  # e.g. after rotating the token in Settings › Developers
    assert (
        bot.identity is None
    )  # the cached identity is dropped: the new token may belong to another bot
    bot.me()
```

`replace_token()` affects only that client. In-flight requests finish with the old token. It never touches other
clients.

## Webhook secrets are separate

The webhook secret (also shown once) signs deliveries to your server; it is **not** the API token and is never sent in
an API request. It is a `pydantic.SecretStr` in [`WebhookConfig.secrets`](configuration.md) and in the
[webhook verifier](webhooks.md), with the same redaction guarantees.

## Environment variables and configuration

`ClientConfig.from_env()` is opt-in and **ignores `ANARCHY_BOT_TOKEN` on purpose**: configuration and credentials are
separate decisions. See [Configuration](configuration.md#environment-variables-clientconfigfrom_env).

## Multiple bots

One client per bot, each with its own token, pool, rate-limit state and cursor. For many bots in one process use
a per-tenant `CallableCredentialProvider` that looks the token up by tenant, never a shared client. Details:
[Security](security.md).
