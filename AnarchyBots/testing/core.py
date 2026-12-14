"""I/O-free HTTP semantics of the fake Anarchy Bot API v1.

:class:`FakeAnarchyCore` turns ``(method, path, headers, query, body)`` into a
:class:`FakeHttpResponse` exactly like the upstream server would, reading and mutating a
:class:`~AnarchyBots.testing.world.World`.  It has no sockets and no event loop; adapters
(``httpx.MockTransport``, ASGI) live in :mod:`AnarchyBots.testing.server` and
:mod:`AnarchyBots.testing.asgi`.

Both :meth:`FakeAnarchyCore.handle` (blocking) and :meth:`FakeAnarchyCore.handle_async` drive the
*same* generator (:meth:`FakeAnarchyCore._run`), which yields the number of seconds it wants to
sleep (long polling, injected delays), so behaviour cannot drift between the two flavours.
"""

from __future__ import annotations

import fnmatch
import inspect
import json
import re
import threading
import time
from collections import deque
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any
from urllib.parse import unquote

from AnarchyBots.testing import _spec as spec
from AnarchyBots.testing._events import EventPage, InvalidCursorError
from AnarchyBots.testing._images import sniff_image
from AnarchyBots.testing._ratelimit import RateEmulator
from AnarchyBots.testing._spec import ERROR_TABLE, RuleSpec
from AnarchyBots.testing._state import (
    FakeBot,
    FakeThread,
    GalleryImage,
    Membership,
    StoredMessage,
)
from AnarchyBots.testing._util import JsonDict, dumps_bytes, iso
from AnarchyBots.testing._validate import (
    ApiError,
    as_dict,
    as_list,
    embed_summary,
    parse_json_object,
    validate_buttons,
    validate_content,
    validate_embed,
    validate_numeric_id,
    validate_profile_patch,
)
from AnarchyBots.testing.world import World

if TYPE_CHECKING:
    from collections.abc import Callable, Generator, Mapping

__all__ = [
    "FakeAnarchyCore",
    "FakeHttpResponse",
    "FakeRequest",
    "Injection",
    "RecordedRequest",
]

_JSON = "application/json; charset=utf-8"
#: drop kinds in which the request never reached the server (nothing is processed)
UNPROCESSED_DROPS = frozenset({"connect", "connect_timeout", "pool", "tls", "dns"})
#: every supported ``drop`` kind (how the adapters translate them is documented in ``server.py``)
DROP_KINDS = UNPROCESSED_DROPS | {"reset", "timeout", "protocol"}
_DEFAULT_CAUSE_FOR_STATUS = {
    400: "invalid_request",
    401: "invalid_token",
    404: "not_found",
    413: "payload_too_large",
    429: "rate_limited",
    500: "internal",
    503: "unavailable",
}


@dataclass(slots=True)
class FakeHttpResponse:
    """What the server answers.  ``drop`` (a kind from :data:`DROP_KINDS`) means "no answer: the
    connection
    fails" and the adapter raises the matching transport error instead of returning a response."""

    status: int
    headers: dict[str, str]
    body: bytes
    drop: str | None = None

    def json(self) -> Any:
        return json.loads(self.body.decode("utf-8"))


@dataclass(slots=True)
class FakeRequest:
    method: str
    path: str  # raw request path, percent-encoded, including ``/bot-api/v1``
    query: dict[str, str]
    headers: dict[str, str]  # lower-cased names
    body: bytes
    client_address: str = "127.0.0.1"
    endpoint: str = ""
    bot_id: str | None = None
    replayed: bool = False

    @property
    def rel_path(self) -> str:
        """Path below ``/bot-api/v1`` (``""`` if the request is outside the API prefix)."""
        if self.path.startswith(spec.API_PREFIX + "/"):
            return self.path[len(spec.API_PREFIX) :]
        return ""


@dataclass(slots=True)
class RecordedRequest:
    """One request the server saw (kept in :attr:`FakeAnarchyCore.requests`).

    ``headers`` are the raw request headers (synthetic tokens only!); ``status`` is 0 when the
    connection was
    dropped; ``endpoint`` is the template (``"POST /threads/:threadId/messages"``) or the raw path
    if unrouted.
    """

    method: str
    path: str
    endpoint: str
    query: dict[str, str]
    headers: dict[str, str]
    body: bytes
    client_address: str
    time: float
    status: int
    bot_id: str | None
    replayed: bool
    response_body: bytes = b""

    def json(self) -> Any:
        """The parsed JSON request body."""
        return json.loads(self.body.decode("utf-8"))

    def __repr__(self) -> str:  # headers carry the bearer token: never print them
        return f"RecordedRequest({self.method} {self.path} -> {self.status})"


@dataclass(slots=True)
class Injection:
    """A queued failure created by :meth:`FakeAnarchyCore.fail_next`."""

    method: str
    pattern: str
    times: int
    status: int
    cause: str | None
    body: Any
    headers: dict[str, str]
    content_type: str | None
    process_first: bool
    drop: str | None
    delay: float
    hits: int = 0

    def matches(self, method: str, rel_path: str) -> bool:
        return self.method in ("*", method) and fnmatch.fnmatchcase(rel_path, self.pattern)


@dataclass(slots=True)
class _Reply:
    body: JsonDict
    headers: dict[str, str] = field(default_factory=dict[str, str])
    status: int = 200


@dataclass(slots=True)
class _LongPoll:
    deadline: float  # monotonic seconds
    check: Callable[[], _Reply | None]
    timeout: Callable[[], _Reply]


@dataclass(frozen=True, slots=True)
class _Route:
    methods: frozenset[str]
    pattern: re.Pattern[str]
    template: str  # e.g. "/threads/:threadId/messages"
    handler: str


def _route(methods: str, regex: str, template: str, handler: str) -> _Route:
    return _Route(frozenset(methods.split("|")), re.compile(regex), template, handler)


_TID = r"(?P<threadId>[^/]+)"
_MID = r"(?P<messageId>[^/]+)"
_ROUTES: tuple[_Route, ...] = (
    _route("GET", r"/me", "/me", "_get_me"),
    _route("PATCH", r"/me", "/me", "_patch_me"),
    _route("PUT", r"/me/icon", "/me/icon", "_put_icon"),
    _route("PUT", r"/me/cover", "/me/cover", "_put_cover"),
    _route("POST", r"/me/gallery", "/me/gallery", "_post_gallery"),
    _route("POST", r"/media", "/media", "_post_media"),
    _route("GET", rf"/threads/{_TID}", "/threads/:threadId", "_get_thread"),
    _route("POST", rf"/threads/{_TID}/messages", "/threads/:threadId/messages", "_post_message"),
    _route(
        "GET",
        rf"/threads/{_TID}/messages/{_MID}",
        "/threads/:threadId/messages/:messageId",
        "_get_message",
    ),
    _route(
        "PATCH",
        rf"/threads/{_TID}/messages/{_MID}",
        "/threads/:threadId/messages/:messageId",
        "_patch_message",
    ),
    _route(
        "DELETE",
        rf"/threads/{_TID}/messages/{_MID}",
        "/threads/:threadId/messages/:messageId",
        "_delete_message",
    ),
    _route("GET", r"/events", "/events", "_get_events"),
    _route("POST", r"/events/test", "/events/test", "_post_events_test"),
    _route("GET", r"/webhook/failures", "/webhook/failures", "_get_failures"),
    _route("GET", r"/live-rooms", "/live-rooms", "_get_live_rooms"),
    _route("POST", rf"/live-rooms/{_TID}/join", "/live-rooms/:threadId/join", "_post_join"),
    _route("POST", rf"/live-rooms/{_TID}/leave", "/live-rooms/:threadId/leave", "_post_leave"),
)


def _parse_int(raw: str, field_name: str, low: int, high: int) -> int:
    if not re.fullmatch(r"[0-9]{1,9}", raw):
        raise ApiError("invalid_request", field=field_name)
    value = int(raw)
    if not low <= value <= high:
        raise ApiError("invalid_request", field=field_name)
    return value


class FakeAnarchyCore:
    """The fake API as a pure function of a request and the world's state.

    Args:
        world: The world to serve (a fresh :class:`World` when omitted; extra keyword arguments
            configure it).
        long_poll_scale: Multiplier applied to ``wait`` (seconds) so tests can long-poll "25 s" in
            25 ms.
        poll_interval: Seconds between queue checks while long polling.
        max_recorded: How many requests to keep (``0`` disables recording, e.g. for benchmarks).
    """

    def __init__(
        self,
        world: World | None = None,
        *,
        long_poll_scale: float = 1.0,
        poll_interval: float = 0.01,
        max_recorded: int = 10_000,
        **world_kwargs: Any,
    ) -> None:
        if world is not None and world_kwargs:
            raise TypeError("pass either a world or world keyword arguments, not both")
        self.world = world if world is not None else World(**world_kwargs)
        self.long_poll_scale = long_poll_scale
        self.poll_interval = poll_interval
        self.waiters_full = False
        self.requests: deque[RecordedRequest] = deque(maxlen=max_recorded or None)
        self._record = max_recorded > 0
        self._rates: RateEmulator | None = None
        self._injections: list[Injection] = []
        self._inj_lock = threading.Lock()

    # ------------------------------------------------------------------ configuration helpers
    def enable_rate_limits(self, overrides: Mapping[str, RuleSpec] | None = None) -> RateEmulator:
        """Start enforcing the upstream rate rules (``bot-api-ip`` first, then the route's per-bot
        rules).

        ``overrides`` replaces rules by name (e.g. ``{"bot-send": RuleSpec("bot-send", 1, 60.0, 5,
        3600.0)}``)
        to hit a limit quickly.  Time comes from the world's clock, so a ``FakeClock`` makes it
        deterministic.
        """
        self._rates = RateEmulator(dict(overrides) if overrides else None)
        return self._rates

    def disable_rate_limits(self) -> None:
        self._rates = None

    def fail_next(
        self,
        method: str = "*",
        path: str = "*",
        *,
        status: int = 503,
        cause: str | None = None,
        body: Any = None,
        headers: Mapping[str, str] | None = None,
        content_type: str | None = None,
        times: int = 1,
        drop_response: bool = False,
        drop: str | None = None,
        process_first: bool | None = None,
        delay: float = 0.0,
    ) -> Injection:
        """Make the next ``times`` matching requests fail.

        Args:
            method: HTTP method or ``"*"``.
            path: ``fnmatch`` pattern over the path below ``/bot-api/v1`` (e.g.
                ``"/threads/*/messages"``).
            status: HTTP status of the injected answer (default 503 ``unavailable`` with
                ``Retry-After: 1``).
            cause: Use the documented error for this ``anarchy:error`` (status/code/message from
                the table).
            body: ``dict`` (sent as JSON) or ``bytes``/``str`` (sent raw, e.g. HTML or truncated
                JSON).
            headers: Extra response headers (``Retry-After`` …).
            content_type: Content type for raw ``body`` (default ``text/html``).
            times: How many matching requests to fail.
            drop_response: Process the request normally (state changes!) and then lose the answer —
                the
                classic "message stored but the response never arrived" (connection reset).
            drop: A specific connection failure instead of an HTTP answer: ``reset``, ``timeout``
                (read timeout), ``protocol`` (malformed response) after processing; ``connect``,
                ``connect_timeout``, ``pool``, ``tls``, ``dns`` before (nothing is processed).
            process_first: ``True`` = apply the request, then replace the answer; ``False`` = fail
                without
                processing.  Defaults to ``True`` when ``drop_response`` else ``False``.
            delay: Seconds to wait before answering (uses the world's clock).
        """
        if drop_response and drop is None:
            drop = "reset"
        if drop is not None and drop not in DROP_KINDS:
            raise ValueError(f"unknown drop kind {drop!r}; use one of {sorted(DROP_KINDS)}")
        if process_first is None:
            process_first = drop_response
        injection = Injection(
            method=method.upper() if method != "*" else "*",
            pattern=path,
            times=times,
            status=status,
            cause=cause,
            body=body,
            headers=dict(headers or {}),
            content_type=content_type,
            process_first=process_first,
            drop=drop,
            delay=delay,
        )
        with self._inj_lock:
            self._injections.append(injection)
        return injection

    def clear_failures(self) -> None:
        with self._inj_lock:
            self._injections.clear()

    # ------------------------------------------------------------------ recorded requests
    def requests_to(self, endpoint: str) -> list[RecordedRequest]:
        """Recorded requests for an endpoint template, e.g. ``"POST
        /threads/:threadId/messages"``."""
        return [r for r in self.requests if r.endpoint == endpoint]

    def clear_requests(self) -> None:
        self.requests.clear()

    # ------------------------------------------------------------------ entry points
    def _make_request(
        self,
        *,
        method: str,
        path: str,
        headers: Mapping[str, str] | None,
        query: Mapping[str, str] | None,
        body: bytes,
        client_address: str,
    ) -> FakeRequest:
        return FakeRequest(
            method=method.upper(),
            path=path.split("?", 1)[0],
            query=dict(query or {}),
            headers={k.lower(): v for k, v in (headers or {}).items()},
            body=bytes(body),
            client_address=client_address,
        )

    def handle(
        self,
        method: str,
        path: str,
        headers: Mapping[str, str] | None = None,
        query: Mapping[str, str] | None = None,
        body: bytes = b"",
        *,
        client_address: str = "127.0.0.1",
    ) -> FakeHttpResponse:
        """Serve one request, blocking (long polling sleeps with the world's clock).

        ``path`` is the raw request path *including* ``/bot-api/v1`` (anything else is
        ``not_found``).
        """
        gen = self._run(
            self._make_request(
                method=method,
                path=path,
                headers=headers,
                query=query,
                body=body,
                client_address=client_address,
            )
        )
        try:
            while True:
                self._sleep_sync(next(gen))
        except StopIteration as stop:
            result: FakeHttpResponse = stop.value
            return result

    async def handle_async(
        self,
        method: str,
        path: str,
        headers: Mapping[str, str] | None = None,
        query: Mapping[str, str] | None = None,
        body: bytes = b"",
        *,
        client_address: str = "127.0.0.1",
    ) -> FakeHttpResponse:
        """Serve one request without blocking the event loop (long polling awaits
        ``clock.sleep``)."""
        gen = self._run(
            self._make_request(
                method=method,
                path=path,
                headers=headers,
                query=query,
                body=body,
                client_address=client_address,
            )
        )
        try:
            while True:
                await self._sleep_async(next(gen))
        except StopIteration as stop:
            result: FakeHttpResponse = stop.value
            return result

    def _sleep_sync(self, delay: float) -> None:
        sleeper = getattr(self.world.clock, "sleep_sync", None)
        if sleeper is not None:
            sleeper(delay)
        else:
            time.sleep(delay)

    async def _sleep_async(self, delay: float) -> None:
        sleeper = getattr(self.world.clock, "sleep", None)
        if sleeper is not None:
            outcome = sleeper(delay)
            if inspect.isawaitable(outcome):
                await outcome
            return
        import asyncio

        await asyncio.sleep(delay)

    # ------------------------------------------------------------------ the shared generator
    def _take_injection(self, req: FakeRequest) -> Injection | None:
        if not self._injections:
            return None
        rel = req.rel_path or req.path
        with self._inj_lock:
            for injection in self._injections:
                if injection.times > 0 and injection.matches(req.method, rel):
                    injection.times -= 1
                    injection.hits += 1
                    if injection.times == 0:
                        self._injections.remove(injection)
                    return injection
        return None

    def _run(self, req: FakeRequest) -> Generator[float, None, FakeHttpResponse]:
        started = time.perf_counter()
        injection = self._take_injection(req)
        if injection is not None and injection.delay > 0:
            yield injection.delay
        response: FakeHttpResponse
        if injection is not None and (
            injection.drop in UNPROCESSED_DROPS or not injection.process_first
        ):
            response = self._injected_response(injection)
        else:
            response = yield from self._process(req, started)
            if injection is not None:
                response = self._injected_response(injection)
        if self._record:
            self._record_request(req, response)
        return response

    def _record_request(self, req: FakeRequest, response: FakeHttpResponse) -> None:
        self.requests.append(
            RecordedRequest(
                method=req.method,
                path=req.path,
                endpoint=req.endpoint or f"{req.method} {req.path}",
                query=dict(req.query),
                headers=dict(req.headers),
                body=req.body,
                client_address=req.client_address,
                time=self.world.now(),
                status=0 if response.drop else response.status,
                bot_id=req.bot_id,
                replayed=req.replayed,
                response_body=response.body,
            )
        )

    def _injected_response(self, injection: Injection) -> FakeHttpResponse:
        if injection.drop is not None:
            return FakeHttpResponse(0, {}, b"", drop=injection.drop)
        headers = dict(injection.headers)
        as_json = as_dict(injection.body)
        if as_json is not None:
            headers.setdefault("Content-Type", injection.content_type or _JSON)
            return FakeHttpResponse(injection.status, headers, dumps_bytes(as_json))
        if injection.body is not None:
            raw = (
                injection.body.encode()
                if isinstance(injection.body, str)
                else bytes(injection.body)
            )
            headers.setdefault("Content-Type", injection.content_type or "text/html")
            return FakeHttpResponse(injection.status, headers, raw)
        cause = injection.cause or _DEFAULT_CAUSE_FOR_STATUS.get(injection.status, "internal")
        status = ERROR_TABLE[cause].http_status if injection.cause else injection.status
        return self._error_response(ApiError(cause, headers=headers), time.perf_counter(), status)

    # ------------------------------------------------------------------ request processing
    def _process(
        self, req: FakeRequest, started: float
    ) -> Generator[float, None, FakeHttpResponse]:
        outcome = self._dispatch(req, started)
        if not isinstance(outcome, _LongPoll):
            return outcome
        world = self.world
        while True:
            with world.lock:
                reply = outcome.check()
                remaining = outcome.deadline - world.mono()
                if reply is None and remaining <= 0:
                    reply = outcome.timeout()
            if reply is not None:
                return self._ok_response(reply, started)
            yield min(self.poll_interval, max(remaining, 0.0005))

    def _match(self, req: FakeRequest) -> tuple[_Route | None, dict[str, str]]:
        rel = req.rel_path
        if not rel:
            return None, {}
        for route in _ROUTES:
            match = route.pattern.fullmatch(rel)
            if match is not None and req.method in route.methods:
                return route, {k: unquote(v) for k, v in match.groupdict().items()}
        return None, {}

    def _dispatch(self, req: FakeRequest, started: float) -> FakeHttpResponse | _LongPoll:
        world = self.world
        with world.lock:
            world.release_due()
            route, params = self._match(req)
            req.endpoint = f"{req.method} {route.template}" if route else f"{req.method} {req.path}"
            try:
                result = self._authorize_and_call(req, route, params)
            except ApiError as err:
                return self._error_response(err, started)
        if isinstance(result, _LongPoll):
            return result
        return self._ok_response(result, started)

    def _authorize_and_call(
        self, req: FakeRequest, route: _Route | None, params: dict[str, str]
    ) -> _Reply | _LongPoll:
        """IP quota, routing, authentication, per-bot quota, handler (raises :class:`ApiError`)."""
        world = self.world
        if self._rates is not None:
            rejection = self._rates.charge_ip(req.client_address, world.mono())
            if rejection:
                raise self._rate_error(rejection.rule, rejection.retry_after_header)
        if route is None:
            raise ApiError("not_found")
        bot = self._authenticate(req)
        req.bot_id = bot.bot_id
        if self._rates is not None:
            rejection = self._rates.charge_route(
                req.endpoint, bot.bot_id, params.get("threadId"), world.mono()
            )
            if rejection:
                raise self._rate_error(rejection.rule, rejection.retry_after_header)
        result: _Reply | _LongPoll = getattr(self, route.handler)(req, bot, params)
        return result

    @staticmethod
    def _rate_error(rule: str, retry_after: int) -> ApiError:
        return ApiError(
            "rate_limited", headers={"Retry-After": str(retry_after), "X-RateLimit-Rule": rule}
        )

    def _authenticate(self, req: FakeRequest) -> FakeBot:
        scheme, _, token = req.headers.get("authorization", "").partition(" ")
        if scheme.lower() != "bot" or not token.strip():
            raise ApiError("invalid_token")
        bot = self.world.bot_for_token(token.strip())
        if bot is None:
            raise ApiError("invalid_token")
        return bot

    # ------------------------------------------------------------------ response building
    def _envelope(self, started: float, code: int = 0) -> JsonDict:
        return {
            "anarchy:statuscode": code,
            "anarchy:timestamp": iso(self.world.now()),
            "anarchy:duration": str(max(0, int((time.perf_counter() - started) * 1000))),
        }

    def _ok_response(self, reply: _Reply, started: float) -> FakeHttpResponse:
        body = {**self._envelope(started), **reply.body}
        headers = {"Content-Type": _JSON, **reply.headers}
        return FakeHttpResponse(reply.status, headers, dumps_bytes(body))

    def _error_response(
        self, err: ApiError, started: float, status: int | None = None
    ) -> FakeHttpResponse:
        row = ERROR_TABLE.get(err.cause, spec.ErrorSpec(400, 400, "Error"))
        body = self._envelope(started, row.code)
        body["anarchy:message"] = err.message or row.message
        body["anarchy:error"] = err.cause
        if err.field is not None:
            body["anarchy:field"] = err.field
        headers = {"Content-Type": _JSON, **err.headers}
        if row.http_status == 503 and "Retry-After" not in headers:
            headers["Retry-After"] = "1"
        return FakeHttpResponse(status or row.http_status, headers, dumps_bytes(body))

    # ------------------------------------------------------------------ views
    def _bot_view(self, bot: FakeBot, *, full: bool) -> JsonDict:
        view: JsonDict = {
            "botId": bot.bot_id,
            "uid": bot.uid,
            "name": bot.name,
            "webhookUrl": bot.webhook_url,
            "status": bot.status,
            "ndcId": bot.ndc_id,
            "readAllMessages": bot.read_all_messages,
            "commandPrefix": bot.command_prefix,
            "statusText": bot.status_text,
            "createdTime": iso(bot.created_time),
            "icon": bot.icon,
        }
        if full:
            view["kind"] = bot.kind
            view["eventsMode"] = bot.events_mode
        return view

    @staticmethod
    def _gallery_view(item: GalleryImage) -> JsonDict:
        return {"url": item.url, "refId": item.ref_id, "caption": item.caption}

    def _profile_view(self, bot: FakeBot) -> JsonDict:
        return {
            "bio": bot.bio,
            "cover": bot.cover,
            "backgroundColor": bot.background_color,
            "accentColor": bot.accent_color,
            "coverAnimation": bot.cover_animation,
            "gallery": [self._gallery_view(g) for g in bot.gallery],
        }

    @staticmethod
    def _thread_view(thread: FakeThread, membership: Membership) -> JsonDict:
        return {
            "threadId": thread.thread_id,
            "ndcId": thread.ndc_id,
            "title": thread.title,
            "icon": thread.icon,
            "addedTime": iso(membership.added_time) if membership.added_time is not None else None,
        }

    def _webhook_health(self, bot: FakeBot) -> JsonDict | None:
        if not bot.webhook_url:
            return None
        st = bot.webhook_state
        now = self.world.now()

        def when(ts: float | None) -> str | None:
            return iso(ts) if ts is not None else None

        return {
            "lastSuccessTime": when(st.last_success_time),
            "lastFailureTime": when(st.last_failure_time),
            "lastFailureReason": st.last_failure_reason,
            "failureStreak": st.failure_streak,
            "paused": st.paused(now),
        }

    def _can_read(self, bot: FakeBot, thread: FakeThread, msg: StoredMessage) -> bool:
        """Upstream rule for ``GET …/messages/:messageId``: own messages always; others' only what
        the bot
        could have received as an event in the last 24 h."""
        if msg.deleted:
            return False
        if msg.bot_id == bot.bot_id:
            return True
        membership = bot.memberships.get(thread.thread_id)
        if msg.author_kind != "person" or membership is None or membership.added_time is None:
            return False  # present only through the room: only its own
        now = self.world.now()
        if msg.created_time < membership.added_time or now - msg.created_time > 86400:
            return False
        if bot.kind == "community" and not bot.read_all_messages:
            trigger, _ = self.world.classify(bot, thread, msg)
            return trigger in ("mention", "reply")  # a command does not count
        return True

    def _message_view(self, bot: FakeBot, thread: FakeThread, msg: StoredMessage) -> JsonDict:
        """A bot's own message as returned by send/edit."""
        bot_ext: JsonDict = {"id": bot.bot_id, "buttons": [dict(b) for b in msg.buttons]}
        if msg.embed is not None:
            bot_ext["embed"] = msg.embed
            if msg.text is not None:
                bot_ext["text"] = msg.text
        extensions: JsonDict = {"bot": bot_ext}
        if msg.edited_time is not None:
            extensions["editedTime"] = iso(msg.edited_time)
        view: JsonDict = {
            "messageId": msg.message_id,
            "threadId": msg.thread_id,
            "uid": bot.uid,
            "type": 0,
            "content": msg.content,
            "createdTime": iso(msg.created_time),
            "mediaValue": msg.media_value,
            "mediaType": msg.media_type,
            "extensions": extensions,
        }
        if msg.reply_message_id is not None:
            view["replyMessageId"] = msg.reply_message_id
            quoted = thread.messages.get(msg.reply_message_id)
            if quoted is not None and self._can_read(bot, thread, quoted):
                view["replyMessage"] = self.world.event_message(quoted)
        return view

    def _chat_message_view(self, bot: FakeBot, msg: StoredMessage) -> JsonDict:
        """``GET …/messages/:messageId``: the event shape plus ``own`` (and own extras)."""
        view = self.world.event_message(msg)
        own = msg.bot_id == bot.bot_id
        view["own"] = own
        if own:
            view.setdefault("editedTime", None)
            view["buttons"] = [dict(b) for b in msg.buttons]
            if msg.is_photo:
                view["image"] = msg.media_value
            if msg.embed is not None:
                view["embed"] = msg.embed
                view["text"] = msg.text
        return view

    # ------------------------------------------------------------------ lookups used by handlers
    def _thread_for(self, bot: FakeBot, raw_id: str) -> tuple[FakeThread, Membership]:
        thread_id = validate_numeric_id(raw_id, "path.threadId")
        thread = self.world.threads.get(thread_id)
        if thread is None:
            raise ApiError("chat_not_found")
        membership = bot.memberships.get(thread_id)
        if membership is None:
            raise ApiError("not_in_chat")
        return thread, membership

    def _own_message(self, bot: FakeBot, thread: FakeThread, raw_id: str) -> StoredMessage:
        message_id = validate_numeric_id(raw_id, "path.messageId")
        msg = thread.messages.get(message_id)
        if msg is None or msg.deleted or msg.bot_id != bot.bot_id:
            raise ApiError("message_not_found")
        return msg

    @staticmethod
    def _json_body(req: FakeRequest) -> JsonDict:
        return parse_json_object(req.body, req.headers.get("content-type"))

    # ------------------------------------------------------------------ handlers: identity /
    # profile
    def _get_me(self, req: FakeRequest, bot: FakeBot, params: dict[str, str]) -> _Reply:
        added = [(tid, m) for tid, m in bot.memberships.items() if m.added_time is not None]
        thread_list = [
            self._thread_view(self.world.threads[tid], m)
            for tid, m in added
            if self.world.threads[tid].allow_bots
        ][: spec.THREAD_LIST_MAX]
        return _Reply(
            {
                "bot": self._bot_view(bot, full=True),
                "threadIds": [tid for tid, _ in added],
                "threadList": thread_list,
                "webhook": self._webhook_health(bot),
            }
        )

    def _profile_reply(self, bot: FakeBot, **extra: Any) -> _Reply:
        return _Reply(
            {"bot": self._bot_view(bot, full=False), "profile": self._profile_view(bot), **extra}
        )

    def _patch_me(self, req: FakeRequest, bot: FakeBot, params: dict[str, str]) -> _Reply:
        body = self._json_body(req)
        changes = validate_profile_patch(body, bot.gallery)
        for key, value in changes.items():
            setattr(bot, key, value)
        return self._profile_reply(bot)

    @staticmethod
    def _read_image(req: FakeRequest, cause: str) -> tuple[bytes, str]:
        data = req.body
        if len(data) > spec.IMAGE_MAX_BYTES:
            raise ApiError("payload_too_large")
        kind = sniff_image(data) if data else None
        if kind is None:
            raise ApiError(cause)
        return data, kind

    def _put_icon(self, req: FakeRequest, bot: FakeBot, params: dict[str, str]) -> _Reply:
        data, kind = self._read_image(req, "invalid_icon")
        bot.icon = self.world.register_media(data, kind)
        return self._profile_reply(bot)

    def _put_cover(self, req: FakeRequest, bot: FakeBot, params: dict[str, str]) -> _Reply:
        data, kind = self._read_image(req, "invalid_image")
        bot.cover = self.world.register_media(data, kind)
        return self._profile_reply(bot)

    def _post_gallery(self, req: FakeRequest, bot: FakeBot, params: dict[str, str]) -> _Reply:
        data, kind = self._read_image(req, "invalid_image")
        if len(bot.gallery) >= spec.GALLERY_MAX:
            raise ApiError("invalid_gallery")
        url = self.world.register_media(data, kind)
        taken = {g.ref_id for g in bot.gallery}
        ref_id = self.world.short_id(6).lower()
        while ref_id in taken:  # pragma: no cover - 36**6 collisions
            ref_id = self.world.short_id(6).lower()
        bot.gallery.append(GalleryImage(url=url, ref_id=ref_id))
        return self._profile_reply(bot, added={"url": url, "refId": ref_id})

    def _post_media(self, req: FakeRequest, bot: FakeBot, params: dict[str, str]) -> _Reply:
        data, kind = self._read_image(req, "invalid_image")
        return _Reply({"media": {"url": self.world.register_media(data, kind)}})

    # ------------------------------------------------------------------ handlers: threads /
    # messages
    def _get_thread(self, req: FakeRequest, bot: FakeBot, params: dict[str, str]) -> _Reply:
        thread, membership = self._thread_for(bot, params["threadId"])
        return _Reply({"thread": self._thread_view(thread, membership)})

    def _post_message(self, req: FakeRequest, bot: FakeBot, params: dict[str, str]) -> _Reply:
        world = self.world
        key = req.headers.get("idempotency-key")
        if key is not None and not spec.IDEMPOTENCY_KEY_RE.match(key):
            raise ApiError("invalid_idempotency_key")
        thread, _ = self._thread_for(bot, params["threadId"])
        now = world.now()
        cache_key = (bot.bot_id, thread.thread_id, key or "")
        if key is not None:
            cached = world.idempotency.get(cache_key)
            if cached is not None and cached[0] > now:
                first = thread.messages.get(cached[1])
                if first is not None and not first.deleted:
                    req.replayed = True
                    return _Reply(
                        {"message": self._message_view(bot, thread, first)},
                        {"Idempotent-Replayed": "true"},
                    )

        body = self._json_body(req)
        content, buttons, reply = (
            body.get("content"),
            body.get("buttons"),
            body.get("replyMessageId"),
        )
        image, embed = body.get("image"), body.get("embed")
        if reply is not None and (
            not isinstance(reply, str) or not spec.NUMERIC_ID_RE.match(reply)
        ):
            raise ApiError("invalid_request", field="body.replyMessageId")

        stored_content: str | None
        msg_buttons: list[dict[str, str]] = []
        norm_embed: JsonDict | None = None
        media_value: str | None = None
        media_type = 0
        text: str | None = None
        if image is not None:
            if content is not None or buttons is not None or embed is not None:
                raise ApiError("invalid_request", field="body.image")
            if not isinstance(image, str):
                raise ApiError("invalid_request", field="body.image")
            if not world.is_media_url(image):
                raise ApiError("invalid_image")
            stored_content, media_value, media_type = None, image, 100
        else:
            if content is None and embed is None:
                raise ApiError("invalid_content")
            if content is not None:
                validate_content(content)
            if buttons is not None:
                msg_buttons = validate_buttons(buttons)
            if embed is not None:
                norm_embed = validate_embed(embed, world.is_media_url)
                stored_content = embed_summary(norm_embed, content)
                text = content
            else:
                stored_content = content

        msg = StoredMessage(
            message_id=world.next_message_id(),
            thread_id=thread.thread_id,
            author_kind="bot",
            author_uid=bot.uid,
            author_nickname=bot.name,
            author_role=None,
            author_level=0,
            created_time=now,
            content=stored_content,
            bot_id=bot.bot_id,
            media_type=media_type,
            media_value=media_value,
            buttons=msg_buttons,
            embed=norm_embed,
            text=text,
            reply_message_id=reply,
        )
        thread.messages[msg.message_id] = msg
        if key is not None:
            if len(world.idempotency) > 10_000:
                world.purge_idempotency(now)
            world.idempotency[cache_key] = (now + spec.IDEMPOTENCY_TTL_S, msg.message_id)
        return _Reply({"message": self._message_view(bot, thread, msg)})

    def _get_message(self, req: FakeRequest, bot: FakeBot, params: dict[str, str]) -> _Reply:
        thread, _ = self._thread_for(bot, params["threadId"])
        message_id = validate_numeric_id(params["messageId"], "path.messageId")
        msg = thread.messages.get(message_id)
        if msg is None or not self._can_read(bot, thread, msg):
            raise ApiError("message_not_found")
        return _Reply({"message": self._chat_message_view(bot, msg)})

    def _patch_message(self, req: FakeRequest, bot: FakeBot, params: dict[str, str]) -> _Reply:
        thread, _ = self._thread_for(bot, params["threadId"])
        msg = self._own_message(bot, thread, params["messageId"])
        body = self._json_body(req)
        content, remove = body.get("content"), body.get("removeButtons")
        if content is None and (remove is None or remove is False):
            raise ApiError("invalid_request", field="body")
        if content is not None:
            validate_content(content)
        new_buttons = msg.buttons
        if remove is not None and remove is not False:
            if remove is True:
                new_buttons = []
            else:
                listed = as_list(remove)
                if listed is None or not all(isinstance(i, str) for i in listed):
                    raise ApiError("invalid_buttons")
                ids = {str(i) for i in listed}
                new_buttons = [b for b in msg.buttons if b["id"] not in ids]
        now = self.world.now()
        if content is not None:
            if msg.is_photo or msg.embed is not None:
                raise ApiError("not_editable")
            if now - msg.created_time > spec.EDIT_WINDOW_S:
                raise ApiError("edit_window_closed")
            msg.content = content
            msg.edited_time = now
        msg.buttons = new_buttons
        return _Reply({"message": self._message_view(bot, thread, msg)})

    def _delete_message(self, req: FakeRequest, bot: FakeBot, params: dict[str, str]) -> _Reply:
        thread, _ = self._thread_for(bot, params["threadId"])
        msg = self._own_message(bot, thread, params["messageId"])
        msg.deleted = True
        del thread.messages[msg.message_id]
        return _Reply({})

    # ------------------------------------------------------------------ handlers: events / webhook
    def _get_events(
        self, req: FakeRequest, bot: FakeBot, params: dict[str, str]
    ) -> _Reply | _LongPoll:
        if bot.webhook_url:
            raise ApiError("webhook_mode")
        q = req.query
        after = _parse_int(q["after"], "query.after", 0, 10**15) if q.get("after") else None
        limit = (
            _parse_int(q["limit"], "query.limit", 1, spec.EVENTS_PAGE_MAX)
            if "limit" in q
            else spec.EVENTS_PAGE_DEFAULT
        )
        wait = _parse_int(q["wait"], "query.wait", 0, spec.LONG_POLL_MAX_S) if "wait" in q else 0
        types = frozenset(t.strip() for t in q.get("types", "").split(",") if t.strip()) or None

        world = self.world
        bot.queue.touch(world.now())
        try:
            page = bot.queue.read(after, limit, types, world.now())
        except InvalidCursorError:
            raise ApiError("invalid_cursor") from None
        if page.events or page.missed or wait == 0 or self.waiters_full:
            return self._page_reply(page)

        cursor = after if after is not None else page.cursor

        def check() -> _Reply | None:
            world.release_due()
            current = bot.queue.read(cursor, limit, types, world.now())
            return self._page_reply(current) if current.events or current.missed else None

        def timeout() -> _Reply:
            return self._page_reply(bot.queue.read(cursor, limit, types, world.now()))

        return _LongPoll(world.mono() + wait * self.long_poll_scale, check, timeout)

    @staticmethod
    def _page_reply(page: EventPage) -> _Reply:
        return _Reply({"eventList": page.events, "cursor": str(page.cursor), "missed": page.missed})

    def _post_events_test(self, req: FakeRequest, bot: FakeBot, params: dict[str, str]) -> _Reply:
        world = self.world
        event = world.build_event(bot, "ping")
        started = world.mono()
        if bot.webhook_url:
            outcome = world.deliver_test(bot, event)
            assert outcome is not None
            delivery = outcome.to_wire("webhook")
        else:
            bot.queue.push(event, world.now(), force=True)
            delivery = {
                "via": "queue",
                "ok": True,
                "attempts": 1,
                "durationMs": int(max(0.0, world.mono() - started) * 1000),
            }
        return _Reply({"event": event, "delivery": delivery})

    def _get_failures(self, req: FakeRequest, bot: FakeBot, params: dict[str, str]) -> _Reply:
        limit = (
            _parse_int(req.query["limit"], "query.limit", 1, spec.FAILURES_MAX)
            if "limit" in req.query
            else spec.FAILURES_DEFAULT
        )
        cutoff = self.world.now() - 86400
        recent = [f for f in reversed(bot.webhook_state.failures) if f["time"] >= cutoff][:limit]
        return _Reply(
            {
                "webhookUrl": bot.webhook_url,
                "failureList": [{**f, "time": iso(f["time"])} for f in recent],
            }
        )

    # ------------------------------------------------------------------ handlers: live rooms
    @staticmethod
    def _require_community(bot: FakeBot) -> None:
        if not bot.is_community:
            raise ApiError("not_community_bot")

    def _get_live_rooms(self, req: FakeRequest, bot: FakeBot, params: dict[str, str]) -> _Reply:
        self._require_community(bot)
        rooms = [
            {
                "threadId": r.thread_id,
                "title": r.title,
                "channelType": r.channel_type,
                "participantCount": len(r.participants),
                "joined": r.thread_id in bot.joined_rooms,
            }
            for r in self.world.rooms.values()
            if r.live and r.ndc_id == bot.ndc_id
        ]
        return _Reply({"roomList": rooms})

    def _post_join(self, req: FakeRequest, bot: FakeBot, params: dict[str, str]) -> _Reply:
        self._require_community(bot)
        thread_id = validate_numeric_id(params["threadId"], "path.threadId")
        return _Reply(self.world.bot_join_room(bot, thread_id))

    def _post_leave(self, req: FakeRequest, bot: FakeBot, params: dict[str, str]) -> _Reply:
        self._require_community(bot)
        thread_id = validate_numeric_id(params["threadId"], "path.threadId")
        self.world.bot_leave_room(bot, thread_id)
        return _Reply({})
