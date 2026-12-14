"""Every REST operation as pure, sans-IO builders (the single home of the SDK's REST logic).

Each public function returns either an :class:`~AnarchyBots.resources._flow.Operation` (one HTTP call) or a
*flow* (a generator of steps, for multi-step helpers). Nothing in this module performs I/O or sleeps, and
nothing is specific to the sync or async client: the thin resource classes simply execute what is built here.

Upstream reference for every route: https://api.anarchyapps.org/developers/bots#referencia-api
(``docs/api-coverage.md`` lists the SDK method behind each endpoint).
"""

from __future__ import annotations

import re
from typing import TYPE_CHECKING, Any, Final, TypeVar, cast

import pydantic

from AnarchyBots.constants import Limits
from AnarchyBots.events.types import EventPage
from AnarchyBots.exceptions import (
    EditWindowClosedError,
    MessageNotFoundError,
    ProtocolError,
    ValidationError,
)
from AnarchyBots.models import (
    BotIdentity,
    ChatMessage,
    EditMessageRequest,
    GalleryEntry,
    LiveGrant,
    LiveRoom,
    MediaUpload,
    Message,
    Profile,
    ProfileResult,
    ProfileUpdate,
    SendMessageRequest,
    TestDelivery,
    Thread,
    WebhookFailures,
    WebhookHealth,
)
from AnarchyBots.models._base import AnarchyModel
from AnarchyBots.resources._flow import Flow, Operation, ReadMedia
from AnarchyBots.resources.results import EditResult, SentMessage
from AnarchyBots.transport import ApiResponse, RequestSpec
from AnarchyBots.utils.ids import (
    new_idempotency_key,
    normalize_numeric_id,
    path_segment,
    validate_idempotency_key,
)
from AnarchyBots.utils.sentinel import UNSET, _Unset  # pyright: ignore[reportPrivateUsage]

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping, Sequence

    from AnarchyBots.media import MediaPayload, MediaSource
    from AnarchyBots.models import GalleryItem
    from AnarchyBots.resources._context import ClientContext

__all__ = [
    "delete_message_flow",
    "edit_message_flow",
    "edit_text_or_remove_buttons_flow",
    "events_poll_op",
    "events_test_op",
    "get_message_op",
    "get_thread_op",
    "list_threads_flow",
    "live_join_flow",
    "live_leave_flow",
    "live_rooms_op",
    "me_op",
    "one",
    "profile_get_flow",
    "profile_update_flow",
    "profile_upload_flow",
    "profile_with_gallery_flow",
    "remove_gallery_image_flow",
    "reorder_gallery_flow",
    "send_message_flow",
    "send_photo_flow",
    "set_gallery_caption_flow",
    "upload_media_flow",
    "webhook_failures_op",
    "webhook_health_flow",
]

T = TypeVar("T")
M = TypeVar("M", bound=AnarchyModel)

_CURSOR_RE: Final = re.compile(r"^[\x21-\x7e]{1,64}$")
_EVENT_TYPE_RE: Final = re.compile(r"^[A-Za-z0-9_.\-]{1,64}$")
_HTTP_URL_RE: Final = re.compile(r"^https?://", re.IGNORECASE)
_OCTET_STREAM: Final = "application/octet-stream"


# =========================================================================== helpers
def one(op: Operation[T]) -> Flow[T]:
    """Wrap a single operation as a flow (so every resource method can be driven the same way)."""
    result = yield op
    return result  # type: ignore[no-any-return]


def _thread_id(value: str | int) -> str:
    return normalize_numeric_id(value, name="thread_id")


def _message_id(value: str | int) -> str:
    return normalize_numeric_id(value, name="message_id")


def _loc_summary(exc: pydantic.ValidationError) -> str:
    locs = [
        ".".join(str(p) for p in err["loc"]) or "<root>" for err in exc.errors(include_url=False)
    ]
    shown = ", ".join(dict.fromkeys(locs[:5]))
    return shown + (" ..." if len(locs) > 5 else "")


def parse_model(model: type[M], obj: object, what: str, resp: ApiResponse) -> M:
    """Validate ``obj`` as ``model``; a malformed answer becomes a redacted :class:`ProtocolError`.

    Only field *locations* are reported, never values (an answer may carry chat text).
    """
    try:
        return model.model_validate(obj)
    except pydantic.ValidationError as exc:
        raise ProtocolError(
            f"The server's {what} does not have the documented shape (problem at: {_loc_summary(exc)})",
            http_status=resp.http_status,
        ) from None
    except ValidationError as exc:
        raise ProtocolError(
            f"The server's {what} does not have the documented shape ({exc.field or 'unknown field'})",
            http_status=resp.http_status,
        ) from None


def _member(resp: ApiResponse, key: str, what: str) -> Mapping[str, Any]:
    value = resp.data.get(key)
    if not isinstance(value, dict):
        raise ProtocolError(
            f"The server's answer for {what} has no {key!r} object", http_status=resp.http_status
        )
    return cast("Mapping[str, Any]", value)


def _content_type(ctx: ClientContext, payload: MediaPayload) -> str:
    return payload.mime if ctx.upload_content_type == "sniffed" else _OCTET_STREAM


def _int_in_range(value: object, low: int, high: int) -> bool:
    """A real ``int`` (not ``bool``) within ``low..high`` - callers may pass anything at runtime."""
    return isinstance(value, int) and not isinstance(value, bool) and low <= value <= high


def _remove_arg(
    value: bool | Sequence[str] | _Unset,
) -> bool | tuple[str, ...] | _Unset:
    """``remove_buttons`` for :class:`EditMessageRequest`: ``True``, a tuple of ids, or ``UNSET``."""
    if isinstance(value, (bool, _Unset)):
        return value
    if isinstance(value, str):
        raise ValidationError(
            "remove_buttons must be True or a list of button ids", field="remove_buttons"
        )
    return tuple(value)


def _is_http_url(value: object) -> bool:
    return isinstance(value, str) and _HTTP_URL_RE.match(value) is not None


# =========================================================================== identity
def me_op(ctx: ClientContext) -> Operation[BotIdentity]:
    """``GET /me``: the bot, its chats and its webhook health (per-bot limit ``bot-read``)."""
    spec = RequestSpec("GET", "GET /me", "/me", safety="read")

    def parse(resp: ApiResponse) -> BotIdentity:
        identity = parse_model(BotIdentity, resp.data, "bot identity", resp)
        ctx.set_identity(identity)
        return identity

    return Operation("me", spec, parse)


# =========================================================================== profile
def _register_profile_urls(ctx: ClientContext, result: ProfileResult) -> None:
    ctx.register_media_url(result.bot.icon)
    ctx.register_media_url(result.profile.cover)
    for item in result.profile.gallery:
        ctx.register_media_url(item.url)
    if result.added is not None:
        ctx.register_media_url(result.added.url)


def _profile_result(ctx: ClientContext, resp: ApiResponse) -> ProfileResult:
    result = parse_model(ProfileResult, resp.data, "profile", resp)
    ctx.merge_bot_info(result.bot)
    _register_profile_urls(ctx, result)
    return result


def profile_patch_op(ctx: ClientContext, update: ProfileUpdate) -> Operation[ProfileResult]:
    """``PATCH /me``. An empty body only *reads* the profile (still charged to ``bot-profile``)."""
    wire = update.to_wire()
    spec = RequestSpec(
        "PATCH", "PATCH /me", "/me", json=wire, safety="unsafe" if wire else "idempotent"
    )
    return Operation("profile.update", spec, lambda resp: _profile_result(ctx, resp))


def profile_get_flow(ctx: ClientContext) -> Flow[Profile]:
    """Read the saved profile (``PATCH /me`` with ``{}``; ``GET /me`` does not include it)."""
    result: ProfileResult = yield profile_patch_op(ctx, ProfileUpdate())
    return result.profile


def profile_update_flow(ctx: ClientContext, update: ProfileUpdate) -> Flow[ProfileResult]:
    """Apply a partial profile update (omitted fields stay, ``None`` clears)."""
    if not update.to_wire():
        raise ValidationError(
            "nothing to update: pass at least one field (use profile.get() to read the profile)",
            field="update",
        )
    return (yield from one(profile_patch_op(ctx, update)))


_UPLOADS: Final = {
    "icon": ("PUT", "PUT /me/icon", "/me/icon"),
    "cover": ("PUT", "PUT /me/cover", "/me/cover"),
    "gallery": ("POST", "POST /me/gallery", "/me/gallery"),
}


def profile_upload_flow(ctx: ClientContext, kind: str, source: MediaSource) -> Flow[ProfileResult]:
    """Upload the bot picture, the cover or one more gallery image (raw bytes in the body)."""
    method, endpoint, path = _UPLOADS[kind]
    payload: MediaPayload = yield ReadMedia(source)
    spec = RequestSpec(
        method,
        endpoint,
        path,
        content=payload.data,
        content_type=_content_type(ctx, payload),
        safety="unsafe",
    )
    return (  # type: ignore[no-any-return]
        yield Operation(f"profile.upload_{kind}", spec, lambda resp: _profile_result(ctx, resp))
    )


def profile_with_gallery_flow(
    ctx: ClientContext,
    build: Callable[[tuple[GalleryItem, ...]], Sequence[GalleryEntry]],
) -> Flow[ProfileResult]:
    """Read the profile, compute the new gallery with ``build(current_gallery)``, write it back.

    ``build`` receives the current :class:`~AnarchyBots.models.GalleryItem` tuple and returns the new
    ``GalleryEntry`` list (images not named are removed upstream). Costs two ``bot-profile`` charges and is
    not atomic (another writer between the read and the write wins/loses silently): upstream offers no
    compare-and-set.
    """
    current: Profile = yield from profile_get_flow(ctx)
    entries = build(current.gallery)
    return (yield from profile_update_flow(ctx, ProfileUpdate(gallery=tuple(entries))))


def _ref_ids(values: Sequence[str] | str, name: str) -> list[str]:
    if isinstance(values, str) or not hasattr(values, "__iter__"):
        raise ValidationError(f"{name} must be a list of gallery refIds", field=name)
    ids: list[object] = list(values)
    if any(not isinstance(i, str) or not i for i in ids):
        raise ValidationError(f"{name} must contain non-empty refId strings", field=name)
    if len(set(ids)) != len(ids):
        raise ValidationError(f"{name} names a refId more than once", field=name)
    return [str(i) for i in ids]


def _require_known(known: Sequence[str], wanted: Sequence[str], name: str) -> None:
    missing = [r for r in wanted if r not in known]
    if missing:
        shown = ", ".join(repr(r) for r in missing[:5])
        raise ValidationError(
            f"unknown gallery refId(s) {shown}: only images already in the gallery can be named "
            "(add one with add_gallery_image first)",
            field=name,
        )


def reorder_gallery_flow(
    ctx: ClientContext, ref_ids: Sequence[str], *, drop_unlisted: bool = False
) -> Flow[ProfileResult]:
    """Put the gallery in the order of ``ref_ids``. Images not listed are **kept after** the listed
    ones (original order) unless ``drop_unlisted`` - upstream would otherwise silently remove them."""
    ids = _ref_ids(ref_ids, "ref_ids")

    def build(gallery: tuple[GalleryItem, ...]) -> list[GalleryEntry]:
        known = [item.ref_id for item in gallery]
        _require_known(known, ids, "ref_ids")
        entries = [GalleryEntry(ref_id=r) for r in ids]
        if not drop_unlisted:
            listed = set(ids)
            entries += [GalleryEntry(ref_id=r) for r in known if r not in listed]
        return entries

    return (yield from profile_with_gallery_flow(ctx, build))


def set_gallery_caption_flow(
    ctx: ClientContext, ref_id: str, caption: str | None
) -> Flow[ProfileResult]:
    """Set (``str``) or remove (``None``) one caption; every other image and caption stays."""
    target = _ref_ids([ref_id], "ref_id")[0]

    def build(gallery: tuple[GalleryItem, ...]) -> list[GalleryEntry]:
        _require_known([item.ref_id for item in gallery], [target], "ref_id")
        return [
            GalleryEntry(ref_id=item.ref_id, caption=caption)
            if item.ref_id == target
            else GalleryEntry(ref_id=item.ref_id)
            for item in gallery
        ]

    return (yield from profile_with_gallery_flow(ctx, build))


def remove_gallery_image_flow(ctx: ClientContext, ref_id: str) -> Flow[ProfileResult]:
    """Remove one gallery image (upstream removes every image the new list does not name)."""
    target = _ref_ids([ref_id], "ref_id")[0]

    def build(gallery: tuple[GalleryItem, ...]) -> list[GalleryEntry]:
        _require_known([item.ref_id for item in gallery], [target], "ref_id")
        return [GalleryEntry(ref_id=item.ref_id) for item in gallery if item.ref_id != target]

    return (yield from profile_with_gallery_flow(ctx, build))


# =========================================================================== media
def upload_media_flow(
    ctx: ClientContext, source: MediaSource, *, use_cache: bool = True
) -> Flow[MediaUpload]:
    """``POST /media``: validate locally, upload the bytes, remember the URL as sendable."""
    payload: MediaPayload = yield ReadMedia(source)
    cache = ctx.media_cache if use_cache else None
    if cache is not None:
        hit = cache.get(payload.sha256)
        if hit is not None:
            ctx.register_media_url(hit)
            return MediaUpload(url=hit)
    spec = RequestSpec(
        "POST",
        "POST /media",
        "/media",
        content=payload.data,
        content_type=_content_type(ctx, payload),
        safety="unsafe",
    )

    def parse(resp: ApiResponse) -> MediaUpload:
        upload = parse_model(
            MediaUpload, _member(resp, "media", "the media upload"), "media upload", resp
        )
        ctx.register_media_url(upload.url)
        return upload

    upload: MediaUpload = yield Operation("media.upload", spec, parse)
    if cache is not None:
        cache.put(payload.sha256, upload.url)
    return upload


# =========================================================================== messages
def _guard_images(ctx: ClientContext, request: SendMessageRequest) -> None:
    """Only URLs this client got from the server (or that the application explicitly trusted) may go out."""
    if request.image is not None:
        ctx.media_guard.check(request.image)
    if request.embed is not None and request.embed.image is not None:
        ctx.media_guard.check(request.embed.image)


def _send_op(
    ctx: ClientContext, thread_id: str, request: SendMessageRequest, key: str
) -> Operation[SentMessage]:
    _guard_images(ctx, request)
    spec = RequestSpec(
        "POST",
        "POST /threads/:threadId/messages",
        f"/threads/{path_segment(thread_id)}/messages",
        json=request.to_wire(),
        thread_id=thread_id,
        safety="keyed",
        idempotency_key=key,
    )

    def parse(resp: ApiResponse) -> SentMessage:
        payload = dict(_member(resp, "message", "the sent message"))
        payload["replayed"] = resp.replayed
        payload["idempotencyKey"] = key
        return parse_model(SentMessage, payload, "message", resp)

    return Operation("messages.send", spec, parse)


def send_message_flow(
    ctx: ClientContext,
    thread_id: str | int,
    *,
    content: str | None = None,
    buttons: Any = None,
    embed: Any = None,
    image: Any = None,
    reply_to: str | int | None = None,
    idempotency_key: str | None = None,
) -> Flow[SentMessage]:
    """Send text / photo / embed (``POST /threads/:threadId/messages``).

    **One** idempotency key is fixed here for the whole logical send and reused by every retry of it.
    """
    tid = _thread_id(thread_id)
    key = (
        validate_idempotency_key(idempotency_key)
        if idempotency_key is not None
        else new_idempotency_key()
    )
    request = SendMessageRequest.build(
        content=content, buttons=buttons, embed=embed, image=image, reply_to=reply_to
    )
    return (yield from one(_send_op(ctx, tid, request, key)))


def send_photo_flow(
    ctx: ClientContext,
    thread_id: str | int,
    source: Any,
    *,
    reply_to: str | int | None = None,
    idempotency_key: str | None = None,
) -> Flow[SentMessage]:
    """Send a photo alone: upload ``source`` (or reuse a known upload) and post it.

    ``source`` may be a :class:`~AnarchyBots.models.MediaUpload` / a URL previously returned by
    ``media.upload`` (no second upload), or anything ``media.upload`` accepts.
    """
    tid = _thread_id(thread_id)
    key = (
        validate_idempotency_key(idempotency_key)
        if idempotency_key is not None
        else new_idempotency_key()
    )
    if isinstance(source, MediaUpload):
        url = source.url
    elif _is_http_url(source):
        url = str(source)
    else:
        upload: MediaUpload = yield from upload_media_flow(ctx, source)
        url = upload.url
    request = SendMessageRequest.build(image=url, reply_to=reply_to)
    return (yield from one(_send_op(ctx, tid, request, key)))


def get_message_op(
    ctx: ClientContext, thread_id: str | int, message_id: str | int
) -> Operation[ChatMessage]:
    """``GET /threads/:threadId/messages/:messageId`` (own messages, or what the bot could have received)."""
    tid, mid = _thread_id(thread_id), _message_id(message_id)
    spec = RequestSpec(
        "GET",
        "GET /threads/:threadId/messages/:messageId",
        f"/threads/{path_segment(tid)}/messages/{path_segment(mid)}",
        safety="read",
    )
    return Operation(
        "messages.get",
        spec,
        lambda resp: parse_model(
            ChatMessage, _member(resp, "message", "the message"), "message", resp
        ),
    )


def _edit_op(thread_id: str, message_id: str, request: EditMessageRequest) -> Operation[Message]:
    spec = RequestSpec(
        "PATCH",
        "PATCH /threads/:threadId/messages/:messageId",
        f"/threads/{path_segment(thread_id)}/messages/{path_segment(message_id)}",
        json=request.to_wire(),
        thread_id=thread_id,
        safety="idempotent",
    )
    return Operation(
        "messages.edit",
        spec,
        lambda resp: parse_model(
            Message, _member(resp, "message", "the edited message"), "message", resp
        ),
    )


def edit_message_flow(
    ctx: ClientContext,
    thread_id: str | int,
    message_id: str | int,
    *,
    content: str | _Unset = UNSET,
    remove_buttons: bool | Sequence[str] | _Unset = UNSET,
) -> Flow[Message]:
    """Edit the text (within 15 minutes) and/or remove buttons (any time)."""
    request = EditMessageRequest(content=content, remove_buttons=_remove_arg(remove_buttons))
    return (yield from one(_edit_op(_thread_id(thread_id), _message_id(message_id), request)))


def edit_text_or_remove_buttons_flow(
    ctx: ClientContext,
    thread_id: str | int,
    message_id: str | int,
    content: str,
    *,
    remove_buttons: bool | Sequence[str] = True,
) -> Flow[EditResult]:
    """Edit the text and, if the 15-minute edit window has closed, still remove the buttons.

    Upstream: *"After 15 minutes the text can no longer be edited: the buttons are removed anyway and the
    result goes in a new message."* The returned :class:`EditResult` says which happened so the caller can
    post a new message. With ``remove_buttons=False`` there is nothing to fall back to and
    ``EditWindowClosedError`` propagates.
    """
    tid, mid = _thread_id(thread_id), _message_id(message_id)
    wants_removal = remove_buttons is not False
    first = EditMessageRequest(
        content=content, remove_buttons=_remove_arg(remove_buttons) if wants_removal else UNSET
    )
    try:
        message: Message = yield _edit_op(tid, mid, first)
    except EditWindowClosedError:
        if not wants_removal:
            raise
    else:
        return EditResult(
            message, text_edited=True, edit_window_closed=False, buttons_removed=wants_removal
        )
    only_buttons = EditMessageRequest(remove_buttons=_remove_arg(remove_buttons))
    message = yield _edit_op(tid, mid, only_buttons)
    return EditResult(message, text_edited=False, edit_window_closed=True, buttons_removed=True)


def delete_message_flow(
    ctx: ClientContext, thread_id: str | int, message_id: str | int, *, missing_ok: bool = False
) -> Flow[bool]:
    """``DELETE /threads/:threadId/messages/:messageId``. Returns ``False`` for an already-gone message
    when ``missing_ok`` (so deleting twice, or a retry after a delete that did land, is not an error).
    """
    tid, mid = _thread_id(thread_id), _message_id(message_id)
    spec = RequestSpec(
        "DELETE",
        "DELETE /threads/:threadId/messages/:messageId",
        f"/threads/{path_segment(tid)}/messages/{path_segment(mid)}",
        thread_id=tid,
        safety="idempotent",
        expect_envelope=False,
        allow_empty=True,
    )
    try:
        yield Operation("messages.delete", spec, lambda _resp: None)
    except MessageNotFoundError:
        if missing_ok:
            return False
        raise
    return True


# =========================================================================== threads
def get_thread_op(ctx: ClientContext, thread_id: str | int) -> Operation[Thread]:
    """``GET /threads/:threadId``."""
    tid = _thread_id(thread_id)
    spec = RequestSpec(
        "GET", "GET /threads/:threadId", f"/threads/{path_segment(tid)}", safety="read"
    )
    return Operation(
        "threads.get",
        spec,
        lambda resp: parse_model(Thread, _member(resp, "thread", "the chat"), "chat", resp),
    )


def list_threads_flow(ctx: ClientContext, *, refresh: bool = False) -> Flow[list[Thread]]:
    """The chats of ``GET /me`` ``threadList`` (documented cap: 200), from the cached identity unless
    ``refresh`` (``GET /me`` has a per-bot limit: do not call it in a loop)."""
    identity = ctx.identity
    if identity is None or refresh:
        identity = yield me_op(ctx)
    return list(identity.threads)


# =========================================================================== events / webhooks
def _normalise_after(after: object) -> str | None:
    if after is UNSET or after is None:
        return None
    if isinstance(after, bool):
        raise ValidationError("after must be a cursor string", field="after")
    if isinstance(after, int):
        if after < 0:
            raise ValidationError("after must not be negative", field="after")
        return str(after)
    if isinstance(after, str) and _CURSOR_RE.fullmatch(after):
        return after
    raise ValidationError(
        "after must be the cursor of a previous answer (a short printable string)", field="after"
    )


def _normalise_types(types: Sequence[str] | str | None) -> tuple[str, ...]:
    if types is None:
        return ()
    items = [types] if isinstance(types, str) else list(types)
    for item in cast("list[object]", items):
        if not isinstance(item, str) or not _EVENT_TYPE_RE.fullmatch(item):
            raise ValidationError(
                "event types are short names such as 'message' or 'room.join'", field="types"
            )
    return tuple(dict.fromkeys(items))


def events_poll_op(
    ctx: ClientContext,
    *,
    after: object = UNSET,
    wait: int = 0,
    limit: int | None = None,
    types: Sequence[str] | str | None = None,
) -> Operation[EventPage]:
    """``GET /events``: one page (long polling when ``wait`` > 0; never call it in a tight loop)."""
    if not _int_in_range(wait, 0, Limits.LONG_POLL_MAX_S):
        raise ValidationError(f"wait must be an integer 0..{Limits.LONG_POLL_MAX_S}", field="wait")
    if limit is not None and not _int_in_range(limit, 1, Limits.EVENTS_PAGE_MAX):
        raise ValidationError(
            f"limit must be an integer 1..{Limits.EVENTS_PAGE_MAX}", field="limit"
        )
    query: dict[str, str] = {}
    cursor = _normalise_after(after)
    if cursor is not None:
        query["after"] = cursor
    if wait:
        query["wait"] = str(wait)
    if limit is not None:
        query["limit"] = str(limit)
    wanted = _normalise_types(types)
    if wanted:
        query["types"] = ",".join(wanted)
    spec = RequestSpec(
        "GET", "GET /events", "/events", query=query, safety="read", long_poll_wait=wait
    )
    return Operation("events.poll", spec, lambda resp: EventPage.from_wire(resp.data))


def events_test_op(ctx: ClientContext) -> Operation[TestDelivery]:
    """``POST /events/test``: send a ``ping`` to the bot and report how the delivery went."""
    spec = RequestSpec("POST", "POST /events/test", "/events/test", safety="unsafe")
    return Operation(
        "events.test",
        spec,
        lambda resp: parse_model(TestDelivery, resp.data, "test delivery", resp),
    )


def webhook_health_flow(ctx: ClientContext, *, refresh: bool = False) -> Flow[WebhookHealth | None]:
    """The webhook health block of ``GET /me`` (``None`` for a polling bot), cached unless ``refresh``."""
    identity = ctx.identity
    if identity is None or refresh:
        identity = yield me_op(ctx)
    return identity.webhook


def webhook_failures_op(
    ctx: ClientContext, *, limit: int | None = None
) -> Operation[WebhookFailures]:
    """``GET /webhook/failures``: failed deliveries of the last 24 h (never the event content)."""
    if limit is not None and not _int_in_range(limit, 1, Limits.FAILURES_PAGE_MAX):
        raise ValidationError(
            f"limit must be an integer 1..{Limits.FAILURES_PAGE_MAX}", field="limit"
        )
    spec = RequestSpec(
        "GET",
        "GET /webhook/failures",
        "/webhook/failures",
        query={} if limit is None else {"limit": str(limit)},
        safety="read",
    )
    return Operation(
        "webhooks.failures",
        spec,
        lambda resp: parse_model(WebhookFailures, resp.data, "webhook failure list", resp),
    )


# =========================================================================== live rooms
def live_rooms_op(ctx: ClientContext) -> Operation[list[LiveRoom]]:
    """``GET /live-rooms`` (community bots only)."""
    spec = RequestSpec(
        "GET", "GET /live-rooms", "/live-rooms", safety="read", expect_envelope=False
    )

    def parse(resp: ApiResponse) -> list[LiveRoom]:
        rooms = resp.data.get("roomList")
        if not isinstance(rooms, list):
            raise ProtocolError(
                "The server's room list has no 'roomList' array", http_status=resp.http_status
            )
        return [
            parse_model(LiveRoom, room, "live room", resp) for room in cast("list[object]", rooms)
        ]

    return Operation("live.list_rooms", spec, parse)


def live_join_flow(ctx: ClientContext, thread_id: str | int) -> Flow[LiveGrant]:
    """``POST /live-rooms/:threadId/join``: a LiveKit grant valid 60 s (never logged, never reused)."""
    ctx.require_live_rooms()
    tid = _thread_id(thread_id)
    spec = RequestSpec(
        "POST",
        "POST /live-rooms/:threadId/join",
        f"/live-rooms/{path_segment(tid)}/join",
        thread_id=tid,
        safety="unsafe",
        expect_envelope=False,
    )
    return (
        yield from one(
            Operation(
                "live.join",
                spec,
                lambda resp: parse_model(LiveGrant, resp.data, "live grant", resp),
            )
        )
    )


def live_leave_flow(ctx: ClientContext, thread_id: str | int) -> Flow[None]:
    """``POST /live-rooms/:threadId/leave``."""
    ctx.require_live_rooms()
    tid = _thread_id(thread_id)
    spec = RequestSpec(
        "POST",
        "POST /live-rooms/:threadId/leave",
        f"/live-rooms/{path_segment(tid)}/leave",
        thread_id=tid,
        safety="idempotent",
        expect_envelope=False,
        allow_empty=True,
    )
    yield Operation("live.leave", spec, lambda _resp: None)
