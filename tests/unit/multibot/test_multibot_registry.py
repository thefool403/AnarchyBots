"""BotRegistry, ManagerConfig, status snapshots and the error classification (no network)."""

# ruff: noqa: PT018
from __future__ import annotations

import pytest
from hypothesis import given
from hypothesis import strategies as st

from AnarchyBots import AsyncAnarchyClient
from AnarchyBots.exceptions import (
    BadRequestError,
    ConfigurationError,
    InvalidTokenError,
    NotInChatError,
    RateLimitedError,
    ServiceUnavailableError,
    WebhookModeError,
)
from AnarchyBots.models import BotIdentity
from AnarchyBots.multibot import (
    BotRegistry,
    DuplicateBotError,
    ManagerConfig,
    ManagerFullError,
    ManagerStats,
    UnknownBotError,
    WorkerState,
    WorkerStatus,
    is_terminal_error,
)
from AnarchyBots.multibot.worker import describe_error
from AnarchyBots.testing.factories import make_bot_identity


def _identity(bot_id: str) -> BotIdentity:
    return BotIdentity.model_validate(
        make_bot_identity(envelope=False, botId=bot_id, name=f"bot {bot_id[:4]}")
    )


@pytest.fixture
async def client() -> AsyncAnarchyClient:
    c = AsyncAnarchyClient(token="anb_test_00000000000000000000000000000000")
    yield c  # type: ignore[misc]
    await c.aclose()


async def test_register_and_look_up_by_name(client: AsyncAnarchyClient) -> None:
    registry = BotRegistry()
    entry = registry.add("alpha", client)
    assert registry.get("alpha") is client
    assert registry.entry("alpha") is entry
    assert "alpha" in registry and "beta" not in registry
    assert registry.names == ("alpha",) and len(registry) == 1
    assert [e.name for e in registry] == ["alpha"]
    assert registry.clients() == (client,)
    assert "anb_test" not in repr(entry) and "anb_test" not in repr(registry)
    with pytest.raises(UnknownBotError):
        registry.get("beta")
    with pytest.raises(LookupError):  # UnknownBotError is a LookupError
        registry.entry("beta")


async def test_names_are_unique_bounded_and_safe(client: AsyncAnarchyClient) -> None:
    registry = BotRegistry(max_bots=2)
    registry.add("a", client)
    with pytest.raises(DuplicateBotError):
        registry.add("a", client)
    registry.add("b", client)
    with pytest.raises(ManagerFullError):
        registry.add("c", client)
    for bad in ("", " lead", "x" * 129, "line\nbreak", "tab\t", "ünï"):
        with pytest.raises(ValueError, match="bot name"):
            BotRegistry().add(bad, client)
    with pytest.raises(ValueError, match="bot name"):
        BotRegistry().add(5, client)  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="max_bots"):
        BotRegistry(max_bots=0)


async def test_only_server_verified_ids_are_indexed(client: AsyncAnarchyClient) -> None:
    registry = BotRegistry()
    registry.add("alpha", client)
    assert (
        registry.get_by_bot_id("bot-1") is None
    )  # nothing verified yet: a claimed id finds nothing
    registry.bind_identity("alpha", _identity("bot-1"))
    assert registry.get_by_bot_id("bot-1") is client
    assert registry.entry("alpha").bot_id == "bot-1"
    assert registry.get_by_bot_id("someone-else") is None


async def test_two_names_cannot_verify_to_the_same_bot_unless_allowed(
    client: AsyncAnarchyClient,
) -> None:
    strict = BotRegistry()
    strict.add("one", client)
    strict.add("two", client)
    strict.bind_identity("one", _identity("same"))
    with pytest.raises(DuplicateBotError, match="same bot"):
        strict.bind_identity("two", _identity("same"))
    strict.bind_identity("one", _identity("same"))  # re-binding the same name is fine

    lax = BotRegistry(allow_duplicate_identities=True)
    lax.add("one", client)
    lax.add("two", client)
    lax.bind_identity("one", _identity("same"))
    lax.bind_identity("two", _identity("same"))
    assert [e.name for e in lax.entries_by_bot_id("same")] == ["one", "two"]


async def test_rebinding_to_another_identity_moves_the_index(client: AsyncAnarchyClient) -> None:
    registry = BotRegistry()
    registry.add("alpha", client)
    registry.bind_identity("alpha", _identity("old"))
    registry.bind_identity("alpha", _identity("new"))  # e.g. the token was replaced
    assert registry.get_by_bot_id("old") is None
    assert registry.get_by_bot_id("new") is client


async def test_unregister_forgets_the_name_and_the_identity(client: AsyncAnarchyClient) -> None:
    registry = BotRegistry()
    registry.add("alpha", client)
    registry.bind_identity("alpha", _identity("bot-1"))
    entry = registry.unregister("alpha")
    assert entry.name == "alpha"
    assert "alpha" not in registry and registry.get_by_bot_id("bot-1") is None
    registry.add("alpha", client)  # the name is free again
    with pytest.raises(UnknownBotError):
        registry.unregister("ghost")


_FIRST = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789"
_REST = _FIRST + " _.:@/+-"


def _expected_valid(name: str) -> bool:
    return 1 <= len(name) <= 128 and name[0] in _FIRST and all(ch in _REST for ch in name)


@given(st.text(min_size=0, max_size=140))
def test_name_validation_matches_an_exact_oracle(name: str) -> None:
    try:
        BotRegistry._check_name(name)
    except ValueError:
        assert not _expected_valid(name)
    else:
        assert _expected_valid(name)


_CONTROL = [chr(10), chr(13), chr(13) + chr(10), chr(9), chr(0), chr(0x2028), chr(0x85)]


@given(st.sampled_from(_CONTROL), st.text(alphabet=_FIRST, min_size=1, max_size=20))
def test_control_characters_never_slip_into_names_even_at_the_end(ctl: str, base: str) -> None:
    for candidate in (base + ctl, ctl + base, base + ctl + base):
        with pytest.raises(ValueError, match="bot name"):
            BotRegistry._check_name(candidate)


# ---------------------------------------------------------------------------- config / status
def test_manager_config_defaults_and_validation() -> None:
    cfg = ManagerConfig()
    assert (cfg.max_bots, cfg.startup_concurrency, cfg.max_restarts) == (1000, 16, 5)
    for bad in (
        {"max_bots": 0},
        {"startup_concurrency": 0},
        {"restart_initial_delay": 0},
        {"restart_initial_delay": 5.0, "restart_max_delay": 1.0},
        {"restart_multiplier": 0.5},
        {"restart_jitter": 1.5},
        {"max_restarts": -1},
        {"healthy_after": 0},
        {"standby_retry": float("nan")},
        {"shutdown_timeout": -1},
        {"lease_ttl": float("inf")},
    ):
        with pytest.raises(ConfigurationError, match="ManagerConfig"):
            ManagerConfig(**bad)  # type: ignore[arg-type]


def test_worker_status_and_stats_snapshots_carry_no_secrets() -> None:
    status = WorkerStatus(name="a", state=WorkerState.RUNNING, bot_id="b-1", mode="polling")
    assert status.state == "running"  # a str enum: easy to log / compare / serialise
    stats = ManagerStats(
        bots=2, max_bots=10, by_state={"running": 1, "failed": 1}, workers=(status,)
    )
    assert (stats.running, stats.failed) == (1, 1)
    assert "token" not in repr(stats).lower()


# ---------------------------------------------------------------------------- error classification
@pytest.mark.parametrize(
    ("exc", "terminal"),
    [
        (InvalidTokenError("bad token", http_status=401), True),
        (WebhookModeError("webhook", http_status=409), True),
        (ConfigurationError("bad config"), True),
        (DuplicateBotError("dup"), True),
        (NotInChatError("not in chat", http_status=403), True),  # any 4xx the server will repeat
        (BadRequestError("bad", http_status=400), True),
        (RateLimitedError("slow down", http_status=429), False),
        (ServiceUnavailableError("restarting", http_status=503), False),
        (RuntimeError("unexpected crash"), False),
        (OSError("connection reset"), False),
    ],
)
def test_terminal_versus_restartable_errors(exc: BaseException, terminal: bool) -> None:
    assert is_terminal_error(exc) is terminal


def test_error_descriptions_are_redacted_and_bounded() -> None:
    text = describe_error(
        RuntimeError("failed with Authorization: Bot anb_secret_abcdef0123456789")
    )
    assert "anb_secret_abcdef0123456789" not in text
    assert text.startswith("RuntimeError: ")
    assert len(describe_error(RuntimeError("x" * 5000))) <= 300
