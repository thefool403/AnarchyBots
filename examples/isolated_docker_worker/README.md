# Isolated Docker worker (one bot per container)

The simplest and strongest isolation: **one process, one bot, one container.** Credentials, HTTP pool,
rate-limit state, cursor and handlers cannot leak between bots because they never share a process.
No `MultiBotManager` is needed (that is for many bots inside *one* process).

| File | Purpose |
|---|---|
| `worker.py` | the worker (polling, graceful SIGTERM, file health signal, `--healthcheck`, `--demo`) |
| `Dockerfile` | slim image, non-root user, `HEALTHCHECK`, exec-form entrypoint |
| `compose.yaml` | two independent bots; Docker secrets; read-only rootfs; dropped capabilities; limits |
| `requirements.txt`, `.dockerignore` | build inputs (secrets and databases are excluded from the image) |

## Try it without Docker

```bash
python examples/isolated_docker_worker/worker.py --demo    # in-process fake server, exits 0
```

## Run it

```bash
cd examples/isolated_docker_worker
mkdir -p secrets                                  # never commit this directory
printf '%s' "$ALPHA_TOKEN" > secrets/alpha_token.txt
printf '%s' "$BETA_TOKEN"  > secrets/beta_token.txt
docker compose up --build
docker compose stop alpha                         # SIGTERM -> drains handlers, stores the cursor, exits 0
```

Use **test** bots and **test** chats. The worker only answers inside `ANARCHY_THREAD_ID` and posts nothing
on its own.

## Settings (environment)

| Variable | Default | Meaning |
|---|---|---|
| `ANARCHY_BOT_TOKEN_FILE` / `ANARCHY_BOT_TOKEN` | - | the token (prefer the Docker secret file) |
| `ANARCHY_THREAD_ID` | required | the only chat the worker answers in |
| `CURSOR_DB` | `/data/anarchy-bot.sqlite3` | SQLite file for the cursor and de-duplication (mount a volume) |
| `HEALTH_FILE` | `/tmp/worker.healthy` | refreshed every 10 s while polling is alive |
| `SHUTDOWN_TIMEOUT` | `25` | seconds to drain in-flight handlers; keep below `stop_grace_period` |
| `LOG_LEVEL` | `INFO` | application log level (the SDK never configures logging itself) |

Exit codes: `0` clean stop, `78` fatal configuration error (bad token, bot has a webhook, missing
settings) - retrying cannot fix those, so `restart: on-failure:5` gives up instead of hammering the API.

## Things to know before scaling out

* **Quota sharing.** Per-bot limits are per container, but the per-address rule (`bot-api-ip`) is shared by
  everything that leaves through the *same IP*. Many containers behind one NAT share that quota. Coordinate
  it with the Redis rate-limit backend (`ClientConfig.distributed(...)`, `docs/distributed-workers.md`).
  **Never** spread traffic over proxies to dodge a limit: the platform enforces its quotas regardless, and
  evasion is against the rules.
* **One poller per bot.** Do not run two containers with the same token against the same cursor: they would
  split the bot's events. Use the SQLite volume (single container) or a shared Redis storage with the lease.
* **Webhook bots** should use a receiver, not this polling worker (`examples/webhook_echo_bot.py`,
  `examples/multi_bot_webhook/`). A bot that has a webhook answers `409 webhook_mode` to polling.
* **The package name.** `requirements.txt` assumes `anarchy-bot-sdk` is installable from your index; until
  it is published (check the name first), build a wheel (`uv build`) and install that in the Dockerfile.
* **Logs** never contain the token; chat content is not logged unless you turn `log_content` on.
