"""Regression guards for the two profile-driven optimizations.

1. **No pydantic private attributes on SDK models.** A ``PrivateAttr`` on the shared base class makes
   pydantic re-wrap ``model_post_init`` at every level of the class hierarchy: parsing one ``message``
   event initialised the instance 15 times and cost about a third of the parse. ``raw`` / ``keep_raw``
   must keep working without it.
2. **Header redaction is lazy.** Redacting the request and response headers eagerly cost about 70 us
   per request even when nobody had registered a hook. Hooks, ``repr`` and ``pickle`` must still only
   ever see the redacted values.
"""

from __future__ import annotations

import copy
import importlib
import inspect
import pickle
import pkgutil
from typing import Any

import httpx
import pytest
from pydantic import BaseModel

import AnarchyBots
from AnarchyBots import AnarchyClient, AsyncAnarchyClient
from AnarchyBots.config import ClientConfig, RateLimitConfig
from AnarchyBots.events.types import MessageEvent, parse_event
from AnarchyBots.models import Thread
from AnarchyBots.testing import FakeAnarchyServer, factories
from AnarchyBots.transport.hooks import LazyRedactedHeaders, RequestInfo, ResponseInfo
from AnarchyBots.utils.redact import redact_headers

pytestmark = pytest.mark.performance

TOKEN_LIKE = "anb_test_" + "a" * 40


# --------------------------------------------------------------------------- 1. models
def _sdk_models() -> list[type[BaseModel]]:
    found: list[type[BaseModel]] = []
    for info in pkgutil.walk_packages(AnarchyBots.__path__, prefix="AnarchyBots."):
        if info.name.endswith(("__main__", ".cli")) or ".cli." in info.name:
            continue
        try:
            module = importlib.import_module(info.name)
        except Exception:  # noqa: S112 - optional-dependency modules may refuse to import
            continue
        for _, cls in inspect.getmembers(module, inspect.isclass):
            if issubclass(cls, BaseModel) and cls.__module__ == info.name:
                found.append(cls)
    return found


def test_no_sdk_model_declares_private_attributes() -> None:
    offenders = [f"{c.__module__}.{c.__name__}" for c in _sdk_models() if c.__private_attributes__]
    assert not offenders, (
        "a private attribute makes pydantic wrap model_post_init once per inheritance level: "
        f"{offenders}"
    )


def test_parsing_an_event_runs_no_post_init_initialiser() -> None:
    event = parse_event(factories.make_event("message"))
    assert isinstance(event, MessageEvent)
    assert type(event).model_post_init is BaseModel.model_post_init
    assert type(event.message).model_post_init is BaseModel.model_post_init


def test_raw_without_keep_raw_is_rebuilt_from_the_model() -> None:
    wire = {"threadId": "1", "ndcId": 12, "title": "General", "icon": None, "addedTime": None}
    thread = Thread.from_wire(wire)
    assert thread.raw == thread.to_wire()
    assert thread.raw is not wire


def test_keep_raw_keeps_a_reference_that_survives_copy_and_pickle() -> None:
    wire = {"threadId": "1", "ndcId": 12, "title": "General", "icon": None, "addedTime": None}
    thread = Thread.from_wire(wire, keep_raw=True)
    assert thread.raw is wire
    assert thread.model_copy().raw is wire  # a shallow copy keeps the same reference
    assert copy.copy(thread).raw is wire
    assert copy.deepcopy(thread).raw == wire
    assert pickle.loads(pickle.dumps(thread)).raw == wire  # noqa: S301 - our own object
    # private state takes part in equality exactly as the old PrivateAttr did
    assert thread != Thread.from_wire(wire)


def test_models_stay_immutable() -> None:
    thread = Thread.from_wire({"threadId": "1", "ndcId": 12, "title": "x"}, keep_raw=True)
    with pytest.raises(Exception, match="frozen"):
        thread.title = "other"  # type: ignore[misc]


# --------------------------------------------------------------------------- 2. lazy headers
def test_lazy_headers_redact_only_when_read_and_only_once() -> None:
    calls: list[int] = []

    def redact(headers: Any) -> dict[str, str]:
        calls.append(1)
        return redact_headers(headers)

    view = LazyRedactedHeaders(
        {"X-Debug": f"token={TOKEN_LIKE}", "Accept": "application/json"}, redact
    )
    assert calls == []  # nothing happens until somebody looks
    assert view["X-Debug"] == "token=***" or TOKEN_LIKE not in view["X-Debug"]
    assert view["Accept"] == "application/json"
    assert len(view) == 2
    assert set(view) == {"X-Debug", "Accept"}
    assert calls == [1]  # computed once, then cached


@pytest.mark.parametrize(
    "render", [repr, str, lambda v: repr(dict(v)), lambda v: repr(pickle.dumps(v))]
)
def test_lazy_headers_never_render_a_secret(render: Any) -> None:
    view = LazyRedactedHeaders({"X-Debug": f"token={TOKEN_LIKE}"}, redact_headers)
    assert TOKEN_LIKE not in render(view)


def test_lazy_headers_copy_and_pickle_yield_the_redacted_plain_dict() -> None:
    view = LazyRedactedHeaders({"X-Debug": f"secret={TOKEN_LIKE}", "Accept": "x"}, redact_headers)
    for clone in (copy.copy(view), copy.deepcopy(view), pickle.loads(pickle.dumps(view))):  # noqa: S301
        assert isinstance(clone, dict)
        assert TOKEN_LIKE not in repr(clone)
        assert clone["Accept"] == "x"


def test_lazy_headers_are_read_only_and_compare_like_a_dict() -> None:
    view = LazyRedactedHeaders({"Accept": "x"}, redact_headers)
    with pytest.raises(TypeError):
        view["Accept"] = "y"  # type: ignore[index]
    with pytest.raises(TypeError):
        del view["Accept"]  # type: ignore[attr-defined]
    assert view == {"Accept": "x"}
    assert dict(view) == {"Accept": "x"}


def test_lazy_headers_drop_the_unredacted_values_after_first_read() -> None:
    view = LazyRedactedHeaders({"X-Debug": f"token={TOKEN_LIKE}"}, redact_headers)
    _ = view["X-Debug"]
    assert view._pending is None


async def test_hooks_still_get_redacted_request_and_response_headers() -> None:
    server = FakeAnarchyServer(max_recorded=0)
    bot = server.create_bot()
    seen_request: list[RequestInfo] = []
    seen_response: list[ResponseInfo] = []

    inner = server.async_transport()

    async def handler(request: httpx.Request) -> httpx.Response:
        response = await inner.handle_async_request(request)
        assert isinstance(response, httpx.Response)
        response.headers["X-Debug"] = f"token={TOKEN_LIKE}"
        return response

    config = ClientConfig().model_copy(update={"rate_limit": RateLimitConfig(enabled=False)})
    async with AsyncAnarchyClient(
        bot.token,
        config=config,
        httpx_transport=httpx.MockTransport(handler),
        hooks=[
            type(
                "Hooks",
                (),
                {
                    "on_request": staticmethod(seen_request.append),
                    "on_response": staticmethod(seen_response.append),
                },
            )()
        ],
    ) as client:
        await client.me()

    assert len(seen_request) == len(seen_response) == 1
    assert seen_request[0].headers["Authorization"] == "***"
    assert bot.token not in repr(seen_request[0])
    assert TOKEN_LIKE not in repr(seen_response[0])
    assert TOKEN_LIKE not in str(dict(seen_response[0].headers))
    assert "X-Debug" in seen_response[0].headers or "x-debug" in seen_response[0].headers


def test_sync_client_hooks_get_redacted_headers_too() -> None:
    server = FakeAnarchyServer(max_recorded=0)
    bot = server.create_bot()
    seen: list[RequestInfo] = []
    hooks = type("Hooks", (), {"on_request": staticmethod(seen.append)})()
    config = ClientConfig().model_copy(update={"rate_limit": RateLimitConfig(enabled=False)})
    with AnarchyClient(
        bot.token, config=config, httpx_transport=server.sync_transport(), hooks=[hooks]
    ) as client:
        client.me()
    assert seen[0].headers["Authorization"] == "***"
    assert bot.token not in repr(seen[0])
