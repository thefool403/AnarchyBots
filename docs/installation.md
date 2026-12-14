# Installation

!!! warning "Unofficial"
    `anarchybots` is a community project, **not affiliated with or endorsed by Anarchy**.

## Requirements

* Python **3.11, 3.12, 3.13 or 3.14** (CPython) on Windows, Linux or macOS.
* The core needs only [`httpx`](https://www.python-httpx.org/) and [`pydantic`](https://docs.pydantic.dev/) v2; both are
  installed automatically.

## Install

```bash
pip install anarchybots
# or, with uv:
uv add anarchybots
```

Check it:

```bash
python -c "import AnarchyBot; print(AnarchyBot.__version__)"
```

!!! note "Two names: install `anarchybots`, import `AnarchyBot`"
    The package on PyPI (<https://pypi.org/project/anarchybots/>) is called **`anarchybots`**: that is what you give to
    `pip install` and in a `requirements.txt` (`anarchybots==<version>`). In Python you write `import AnarchyBot`.
    For the newest unreleased code install from GitHub: `pip install "git+https://github.com/thefool403/anarchybot.git"`,
    or from a source checkout: `pip install .` (editable: `pip install -e .`), or `uv build` and install `dist/*.whl`.

## Extras

Optional features are separate extras, so the core stays small. **A missing extra never breaks `import AnarchyBot`**: the
feature raises `MissingDependencyError` whose message contains the exact command to run.

| Extra | Install | Adds | Needed for |
|---|---|---|---|
| *(core)* | `pip install anarchybots` | `httpx`, `pydantic` | both clients, models, events, rate limiter, retry, polling, webhook **verification**, commands, SQLite/in-memory storage, testing helpers |
| `http2` | `pip install "anarchybots[http2]"` | `h2` | `HTTPConfig(http2=True)` |
| `socks` | `pip install "anarchybots[socks]"` | `httpx[socks]` (`socksio`) | an administrator-approved `socks5://` / `socks5h://` `NetworkConfig.proxy_url` |
| `webhook` | `pip install "anarchybots[webhook]"` | `starlette` | the ASGI webhook app (`create_webhook_app`) |
| `serve` | `pip install "anarchybots[serve]"` | `starlette`, `uvicorn` | `anarchy-bot serve` and `serve_webhook` (a local webhook server with a live console) |
| `ngrok` | `pip install "anarchybots[ngrok]"` | `pyngrok`, `starlette`, `uvicorn` | a public URL for a bot running on your own device, no VPS ([guide](ngrok.md)) |
| `fastapi` | `pip install "anarchybots[fastapi]"` | `fastapi` | the FastAPI router |
| `flask` | `pip install "anarchybots[flask]"` | `flask` | the Flask blueprint |
| `redis` | `pip install "anarchybots[redis]"` | `redis` | Redis storage and the distributed rate-limit backend |
| `media` | `pip install "anarchybots[media]"` | `Pillow` | resizing/converting images before upload |
| `live` | `pip install "anarchybots[live]"` | `livekit` | community live-room audio (and optionally FFmpeg, below) |
| `observability` | `pip install "anarchybots[observability]"` | `prometheus-client`, `opentelemetry-api` | Prometheus and OpenTelemetry adapters |
| `cli` | `pip install "anarchybots[cli]"` | `rich` | nicer terminal tables (the CLI itself works without it) |
| `all` | `pip install "anarchybots[all]"` | everything above | convenience |

## Platform notes

### Python 3.14 and native packages

`httpx` and `pydantic` are pure-Python/wheel-distributed for all supported versions. `Pillow` and especially **`livekit`** ship
**native** code: before relying on a brand-new Python version, check that wheels exist for your OS/CPU/Python combination (`pip
download livekit --no-deps --only-binary=:all:`). If a wheel is missing, `pip` will try to compile, which needs a toolchain
and is not supported by this project; use a Python version that has wheels.

### Live audio (`[live]`)

* The `livekit` package bundles the native LiveKit RTC library, so it is distributed as platform wheels. During development
  it resolved on Windows for Python 3.12 and 3.14; **check your own platform** (command above) before depending on it.
  musl-based images (Alpine) are the usual gap: prefer a Debian/Ubuntu-based image.
* **FFmpeg is optional**. Without it the SDK plays PCM and WAV files; with it, any format FFmpeg decodes from a **local file**
  (never a URL). Install it with your system package manager and make sure it is on `PATH` (or set `LiveConfig.ffmpeg_path`):

  | OS | Command |
  |---|---|
  | Windows | `winget install Gyan.FFmpeg` (or `choco install ffmpeg`) |
  | Debian/Ubuntu | `sudo apt install ffmpeg` |
  | macOS | `brew install ffmpeg` |

  FFmpeg is run as a subprocess with an argument list (never through a shell) and with network protocols disabled.
* The SDK includes **no music provider**. You are responsible for the rights and licences of whatever you play (the upstream
  terms say so explicitly).

### Windows

* Everything works on Windows; the synchronous client and the polling worker need no special setup.
* `loop.add_signal_handler` is unavailable on Windows' default event loop: catch `KeyboardInterrupt` or use `signal.signal`
  (see [Docker](docker.md) for a portable pattern).
* Paths for media uploads may be `pathlib.Path` or strings; reserved device names (`NUL`, `CON`, ...) and `\\.\` / `\\?\`
  device paths are refused.

### Linux containers

Use a slim Debian-based image, a non-root user and a writable volume only where you persist the cursor ([Docker](docker.md)).

### macOS

Apple Silicon and Intel are not special-cased by the SDK (it is pure Python); for `Pillow` and `livekit` check that wheels exist for your CPU and Python version, as above.

## Install for development

```bash
git clone <repository>
cd anarchybots
uv sync --group dev          # creates .venv with the dev tools (Python 3.12 by default)
uv run pytest
uv sync --group dev --group docs && uv run mkdocs serve
```

Run the tests on another interpreter with `uv run --python 3.11 pytest` (3.11 to 3.14).

## Verify the install

```bash
anarchy-bot --version       # the CLI entry point (see the CLI guide)
python -c "from AnarchyBot import AsyncAnarchyClient, AnarchyClient, Button, Embed; print('ok')"
```

Upgrade with `pip install -U anarchybots`; read the [changelog](versioning.md) first when moving between minor versions of a
`0.x` release.
