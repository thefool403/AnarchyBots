# Contributing

Thanks for helping improve `anarchy-bot-sdk` (unofficial SDK for the Anarchy Bot API v1).
Questions and ideas are welcome on [Discord](https://discord.gg/MMsv3MesK); bugs and pull requests go to
[GitHub](https://github.com/thefool403/anarchybot/issues).

## Ground rules

* The **official documentation is the source of truth**: <https://api.anarchyapps.org/developers/bots>.
  Never add an endpoint, field or behaviour that is not documented there; record uncertainty in
  `docs/known-limitations.md` instead. Do not use private or undocumented endpoints.
* No real credentials anywhere (code, tests, fixtures, issues). Test tokens look like `anb_test_...`.
* Tests never touch the real API. Opt-in live tests (`-m live_api`) need an explicitly authorised test bot
  and test community and must never generate load.

## Setup

```bash
uv sync --group dev           # Python 3.12 by default (.python-version)
uv run pytest                 # unit + contract + integration + security
uv run ruff check . && uv run ruff format --check .
uv run mypy && uv run pyright
uv sync --group docs && uv run mkdocs build --strict
```

Run against other interpreters with `uv run --python 3.11 pytest` (3.11 to 3.14 are supported).

## Architecture rules

* `docs/architecture.md` is the module map. Layers only import downwards.
* No module-level mutable state; per-bot state lives on instances.
* Business logic exists once (sans-IO) and is driven by the async and sync clients.
* Public symbols need type hints, docstrings (with an upstream link where relevant) and tests.
  Coverage of the core SDK must stay at or above 95 %.

## Pull requests

* One logical change per PR; update `CHANGELOG.md` and the relevant docs.
* Do not lower thresholds or exclude failing tests to make CI green.
* Security-sensitive changes (auth, webhook verification, transport, media) need a second review.
