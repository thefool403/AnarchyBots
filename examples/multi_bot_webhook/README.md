# Multi-bot webhook receiver

One ASGI app, many bots, **one unique URL per bot**. Files:

| File | What it is |
|---|---|
| `app.py` | the app + a `--demo` self-test (in-process fake server, nothing leaves your machine) |
| `secrets_resolver.py` | how to resolve per-bot secrets from *your* database/vault (SaaS style) |

```bash
python examples/multi_bot_webhook/app.py --demo     # zero setup
```

## How identity is decided (read this)

* The URL path (`/webhooks/<route>`) only **selects which secret(s) to try**. Make the route an unguessable
  random token (`secrets.token_urlsafe(24)`); it is *not* proof of anything.
* The HMAC-SHA256 signature over `<timestamp>.<raw body>` proves the delivery came from Anarchy for a bot
  that owns that secret. Then the router checks that the **verified body's `botId`** equals the bot id bound
  to the route. A delivery signed for bot A and POSTed to bot B's route is refused (`401`).
* `X-Anarchy-Bot-Event-Id` / `X-Anarchy-Bot-Attempt` are outside the signature: logs only, never decisions.
* Unknown routes answer exactly like a bad signature, so routes cannot be probed.

## Real deployment

1. Create each bot in *Settings > Developers*; store its **token** and **webhook secret** (shown once) in
   your secret manager. Never commit them.
2. Pick a random route for each bot and set the bot's webhook URL in the Anarchy app/portal to
   `https://<your-host>/webhooks/<route>`. There is **no API** to switch a bot between polling and webhook
   delivery; a bot with a webhook answers `409 webhook_mode` to polling.
3. `bots.json` (only the *names* of the environment variables, never the secrets):

   ```json
   [
     {"name": "alpha", "token_env": "ALPHA_TOKEN", "secret_env": "ALPHA_SECRET", "route": "<random-route-1>", "thread_id": "48213"},
     {"name": "beta",  "token_env": "BETA_TOKEN",  "secret_env": "BETA_SECRET",  "route": "<random-route-2>", "thread_id": "48214"}
   ]
   ```

4. `pip install "anarchy-bot-sdk[webhook]" uvicorn` then
   `python examples/multi_bot_webhook/app.py --bots bots.json --port 8080` behind a TLS-terminating reverse
   proxy.

## Operational notes

* Answer 2xx fast: the app only verifies, de-duplicates and **durably enqueues**; handlers run afterwards
  from the queue. If the enqueue fails the app answers `503` (never `2xx`), so Anarchy's retry can succeed.
* Anarchy retries failures up to 3 times and never retries a timeout, so delivery is **at-least-once**:
  de-duplication on the verified `eventId` is built in; keep your own side effects idempotent.
* The default storage is in memory. For a restart-safe queue use the SQLite or Redis storage backends
  (`StorageConfig`, see `docs/webhooks.md` and `docs/distributed-workers.md`).
* Rotate a secret by registering `[new, old]` (newest first), then drop `old` once Anarchy uses the new one.
* Independent containers per bot need no manager: run `examples/isolated_docker_worker/` once per bot.
