"""Builders for valid synthetic upstream payloads (responses, events, error bodies, images).

All functions return plain JSON-compatible ``dict`` / ``list`` values shaped exactly like the
examples in the upstream reference, with the same defaults as its samples (``botId 6f1c2b9e-...``,
thread ``48213`` ...).  They never touch the network and never contain real credentials.  Use them
to feed your own parsers and handlers in unit tests, or as building blocks of
:class:`~AnarchyBots.testing.FakeAnarchyServer`.

Every builder takes ``**overrides`` for the fields it returns (camelCase wire names), applied last.
"""

from __future__ import annotations

import struct
import uuid
import zlib
from typing import TYPE_CHECKING, Any

from AnarchyBots.testing._spec import ERROR_TABLE, EVENT_TYPES

if TYPE_CHECKING:
    from AnarchyBots.testing._util import JsonDict

__all__ = [
    "SAMPLE_BOT_ID",
    "SAMPLE_BOT_UID",
    "SAMPLE_THREAD_ID",
    "SAMPLE_USER_UID",
    "all_event_types",
    "make_author",
    "make_bot_identity",
    "make_bot_info",
    "make_button",
    "make_delivery",
    "make_embed_payload",
    "make_envelope",
    "make_error_body",
    "make_event",
    "make_event_message",
    "make_event_page",
    "make_gif",
    "make_jpeg",
    "make_live_grant",
    "make_live_room",
    "make_message",
    "make_png",
    "make_profile",
    "make_thread_info",
    "make_webhook_failure",
    "make_webhook_health",
    "make_webp",
]

SAMPLE_BOT_ID = "6f1c2b9e-3d4a-4e5f-8a7b-1c2d3e4f5a6b"
SAMPLE_BOT_UID = "b0715e2c-8a3f-4c6d-9e1b-2a3c4d5e6f70"
SAMPLE_USER_UID = "0a1b2c3d-4e5f-4a6b-8c7d-9e0f1a2b3c4d"
SAMPLE_THREAD_ID = "48213"
SAMPLE_TIME = "2026-11-11T12:00:00.000Z"
SAMPLE_MEDIA_URL = "https://api.anarchyapps.org/media/Qx7b2r1-640-480v2_00.webp"


def _with(base: JsonDict, overrides: JsonDict) -> JsonDict:
    base.update(overrides)
    return base


def make_envelope(
    statuscode: int = 0,
    *,
    timestamp: str = "2026-11-11T12:00:00.123Z",
    duration: str = "4",
    **extra: Any,
) -> JsonDict:
    """Success envelope plus ``extra`` body keys (use :func:`make_error_body` for errors)."""
    return {
        "anarchy:statuscode": statuscode,
        "anarchy:timestamp": timestamp,
        "anarchy:duration": duration,
        **extra,
    }


def make_error_body(
    cause: str,
    *,
    field: str | None = None,
    message: str | None = None,
    timestamp: str = "2026-11-11T12:00:00.123Z",
) -> tuple[int, JsonDict]:
    """``(http_status, body)`` of the documented error for ``cause`` (unknown causes -> 400, code
    400)."""
    http_status, code, default_message = ERROR_TABLE.get(cause) or (400, 400, "Error")
    body = make_envelope(code, timestamp=timestamp, duration="2")
    body["anarchy:message"] = message or default_message
    body["anarchy:error"] = cause
    if field is not None:
        body["anarchy:field"] = field
    return http_status, body


# --------------------------------------------------------------------------- bot / profile /
# threads
def make_bot_info(*, full: bool = True, kind: str = "developer", **overrides: Any) -> JsonDict:
    """The ``bot`` object.  ``full=True`` is the ``GET /me`` shape (adds ``kind`` and
    ``eventsMode``);
    write responses (``PATCH /me``, ``PUT /me/icon`` …) use ``full=False`` like upstream."""
    bot: JsonDict = {
        "botId": SAMPLE_BOT_ID,
        "uid": SAMPLE_BOT_UID,
        "name": "Mi bot",
        "webhookUrl": None,
        "status": 0,
        "ndcId": 12 if kind == "community" else None,
        "readAllMessages": False,
        "commandPrefix": "!",
        "statusText": None,
        "createdTime": SAMPLE_TIME,
        "icon": None,
    }
    if full:
        bot["kind"] = kind
        bot["eventsMode"] = "polling"
    return _with(bot, overrides)


def make_webhook_health(**overrides: Any) -> JsonDict:
    return _with(
        {
            "lastSuccessTime": SAMPLE_TIME,
            "lastFailureTime": None,
            "lastFailureReason": None,
            "failureStreak": 0,
            "paused": False,
        },
        overrides,
    )


def make_thread_info(thread_id: str = SAMPLE_THREAD_ID, **overrides: Any) -> JsonDict:
    """An item of ``threadList`` / the ``thread`` of ``GET /threads/:threadId``."""
    return _with(
        {
            "threadId": thread_id,
            "ndcId": 12,
            "title": "General",
            "icon": None,
            "addedTime": SAMPLE_TIME,
        },
        overrides,
    )


def make_bot_identity(
    *,
    kind: str = "developer",
    thread_ids: list[str] | None = None,
    envelope: bool = True,
    **bot_overrides: Any,
) -> JsonDict:
    """A complete ``GET /me`` response body."""
    ids = [SAMPLE_THREAD_ID] if thread_ids is None else list(thread_ids)
    body: JsonDict = {
        "bot": make_bot_info(full=True, kind=kind, **bot_overrides),
        "threadIds": ids,
        "threadList": [make_thread_info(t) for t in ids],
        "webhook": None,
    }
    return make_envelope(**body) if envelope else body


def make_profile(**overrides: Any) -> JsonDict:
    return _with(
        {
            "bio": None,
            "cover": None,
            "backgroundColor": None,
            "accentColor": None,
            "coverAnimation": None,
            "gallery": [],
        },
        overrides,
    )


# --------------------------------------------------------------------------- messages
def make_author(**overrides: Any) -> JsonDict:
    return _with(
        {"uid": SAMPLE_USER_UID, "nickname": "Ana", "role": 101, "level": 7},
        overrides,
    )


def make_event_message(
    message_id: str = "90210", content: str = "!play lofi", **overrides: Any
) -> JsonDict:
    """The ``message`` object of ``message`` events and of ``GET …/messages/:messageId``."""
    return _with(
        {
            "messageId": message_id,
            "content": content,
            "createdTime": SAMPLE_TIME,
            "mentions": [],
            "author": make_author(),
        },
        overrides,
    )


def make_button(button_id: str = "a", label: str = "Equipo A") -> JsonDict:
    return {"id": button_id, "label": label}


def make_embed_payload(**overrides: Any) -> JsonDict:
    """A valid ``embed`` *request* object using every documented component (image is a media
    URL)."""
    return _with(
        {
            "title": "Partida terminada",
            "description": "Ganó Ana en la ronda final.",
            "url": "https://bot.example/partidas/77",
            "color": "#5865f2",
            "author": {"name": "DJ"},
            "footer": {"text": "Ronda 3 de 3"},
            "fields": [
                {"name": "Puntos", "value": "12", "inline": True},
                {"name": "Racha", "value": "3", "inline": True},
            ],
            "image": SAMPLE_MEDIA_URL,
        },
        overrides,
    )


def make_message(
    kind: str = "text",
    *,
    message_id: str = "90211",
    thread_id: str = SAMPLE_THREAD_ID,
    **overrides: Any,
) -> JsonDict:
    """A stored message as returned by send/edit (``kind``: ``text``, ``photo`` or ``embed``)."""
    bot_ext: JsonDict = {"id": SAMPLE_BOT_ID, "buttons": []}
    msg: JsonDict = {
        "messageId": message_id,
        "threadId": thread_id,
        "uid": SAMPLE_BOT_UID,
        "type": 0,
        "content": "¿Quién gana?",
        "createdTime": SAMPLE_TIME,
        "mediaValue": None,
        "mediaType": 0,
        "extensions": {"bot": bot_ext},
    }
    if kind == "photo":
        msg.update(content=None, mediaValue=SAMPLE_MEDIA_URL, mediaType=100)
    elif kind == "embed":
        bot_ext["embed"] = {
            "title": "Partida terminada",
            "description": "Ganó Ana en la ronda final.",
            "image": {"url": SAMPLE_MEDIA_URL},
        }
        bot_ext["text"] = "Resultado:"
        msg["content"] = "Resultado:\n\n「Partida terminada」\nGanó Ana en la ronda final."
    elif kind != "text":
        raise ValueError(f"unknown message kind {kind!r}")
    return _with(msg, overrides)


# --------------------------------------------------------------------------- events
def make_event(
    event_type: str,
    *,
    bot_id: str = SAMPLE_BOT_ID,
    thread_id: str = SAMPLE_THREAD_ID,
    ndc_id: int = 12,
    event_id: str | None = None,
    event_time: str = SAMPLE_TIME,
    **overrides: Any,
) -> JsonDict:
    """A valid event of any of the 13 documented ``type`` values (unknown types get the common
    fields)."""
    user = {"uid": SAMPLE_USER_UID, "nickname": "Ana"}
    common: JsonDict = {
        "eventId": event_id or str(uuid.uuid4()),
        "eventTime": event_time,
        "botId": bot_id,
    }
    event: JsonDict
    if event_type == "ping":
        event = {"type": "ping", **common}
        return _with(event, overrides)
    head: JsonDict = {"type": event_type, "threadId": thread_id, "ndcId": ndc_id}
    if event_type == "message":
        event = {
            **head,
            "message": make_event_message(),
            "trigger": "command",
            "command": {"name": "play", "args": ["lofi"], "text": "lofi"},
        }
    elif event_type == "message.edited":
        event = {
            **head,
            "message": make_event_message(editedTime="2026-11-11T12:01:30.000Z"),
            "trigger": "command",
            "command": {"name": "play", "args": ["lofi"], "text": "lofi"},
        }
    elif event_type == "message.deleted":
        event = {**head, "messageId": "90210"}
    elif event_type == "interaction":
        event = {
            **head,
            "messageId": "90211",
            "buttonId": "a",
            "label": "Equipo A",
            "user": user,
        }
    elif event_type == "room.join":
        event = {**head, "user": user, "speaker": False}
    elif event_type == "room.leave":
        event = {**head, "user": user}
    elif event_type == "room.speaker":
        event = {**head, "user": user, "speaker": True}
    elif event_type in ("room.ready", "room.end", "thread.removed"):
        event = dict(head)
    elif event_type == "room.kicked":
        event = {**head, "retryAfter": 1800}
    elif event_type == "thread.added":
        event = {**head, "thread": {"title": "General"}}
    else:  # a type the SDK does not know: only the common fields
        event = dict(head)
    event.update(common)
    return _with(event, overrides)


def make_event_page(
    events: list[JsonDict] | None = None, cursor: str = "17", *, missed: bool = False
) -> JsonDict:
    """A ``GET /events`` response body."""
    return make_envelope(eventList=list(events or []), cursor=cursor, missed=missed)


def all_event_types() -> tuple[str, ...]:
    """The 13 documented event types."""
    return EVENT_TYPES


# --------------------------------------------------------------------------- misc responses
def make_delivery(**overrides: Any) -> JsonDict:
    """The ``delivery`` of ``POST /events/test`` (default: a webhook answering 500 three times)."""
    return _with(
        {
            "via": "webhook",
            "ok": False,
            "attempts": 3,
            "status": 500,
            "reason": "http_error",
            "durationMs": 2710,
        },
        overrides,
    )


def make_webhook_failure(**overrides: Any) -> JsonDict:
    return _with(
        {
            "eventId": "1d2e3f40-5a6b-4c7d-8e9f-0a1b2c3d4e5f",
            "type": "message",
            "threadId": SAMPLE_THREAD_ID,
            "time": SAMPLE_TIME,
            "reason": "http_error",
            "status": 500,
            "attempts": 3,
        },
        overrides,
    )


def make_live_room(thread_id: str = SAMPLE_THREAD_ID, **overrides: Any) -> JsonDict:
    return _with(
        {
            "threadId": thread_id,
            "title": "Música",
            "channelType": "voice",
            "participantCount": 4,
            "joined": False,
        },
        overrides,
    )


def make_live_grant(**overrides: Any) -> JsonDict:
    """A fake LiveKit grant (the token is **not** a valid LiveKit token)."""
    return _with(
        {
            "url": "wss://livekit.fake.anarchy.test",
            # synthetic placeholder LiveKit grant for the fake server, not a credential
            "token": "eyJhbGciOiJIUzI1NiJ9.e30.fake-signature",  # nosec B105
            "identity": f"bot:{SAMPLE_BOT_ID}:3f9a1c2b7d4e",
        },
        overrides,
    )


# --------------------------------------------------------------------------- tiny images (for
# upload tests)
def _chunk(tag: bytes, data: bytes) -> bytes:
    return (
        struct.pack(">I", len(data))
        + tag
        + data
        + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF)
    )


def make_png(width: int = 1, height: int = 1, *, size: int | None = None) -> bytes:
    """A valid PNG (solid black).  ``size`` pads it with an ancillary ``tEXt`` chunk to *at least*
    that many
    bytes — handy for testing the 512 KB limit without a real picture."""
    raw = b"".join(b"\x00" + b"\x00\x00\x00" * width for _ in range(height))
    parts = [
        b"\x89PNG\r\n\x1a\n",
        _chunk(b"IHDR", struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)),
        _chunk(b"IDAT", zlib.compress(raw)),
    ]
    if size is not None:
        current = sum(len(p) for p in parts) + 12
        pad = max(0, size - current)
        parts.append(_chunk(b"tEXt", b"pad\x00" + b"x" * max(0, pad - 4)))
    parts.append(_chunk(b"IEND", b""))
    return b"".join(parts)


def _lzw_black_pixels(count: int) -> bytes:
    """GIF LZW data (minimum code size 2) for ``count`` pixels of palette index 0.

    A clear code is emitted before every second pixel so the code table never grows past the 3-bit
    code width, which keeps the encoder trivial and the stream valid for any decoder.
    """
    codes: list[int] = []
    remaining = count
    while remaining > 0:
        take = min(2, remaining)
        codes.append(4)  # clear
        codes.extend([0] * take)
        remaining -= take
    codes.append(5)  # end of information
    out = bytearray()
    acc = nbits = 0
    for code in codes:
        acc |= code << nbits
        nbits += 3
        while nbits >= 8:
            out.append(acc & 0xFF)
            acc >>= 8
            nbits -= 8
    if nbits:
        out.append(acc & 0xFF)
    return bytes(out)


def make_gif(width: int = 1, height: int = 1) -> bytes:
    """A valid single-frame black GIF89a that image libraries can decode."""
    # logical screen: flags 0x80 = global colour table of 2 entries (black, white), background 0
    screen = struct.pack("<HH", width, height) + bytes([0x80, 0x00, 0x00])
    palette = bytes([0x00, 0x00, 0x00, 0xFF, 0xFF, 0xFF])
    data = _lzw_black_pixels(width * height)
    blocks = b"".join(
        bytes([len(chunk)]) + chunk
        for chunk in (data[i : i + 255] for i in range(0, len(data), 255))
    )
    # image descriptor (0x2C), left/top 0, size, no local table; LZW minimum code size 2; terminator
    frame = bytes([0x2C, 0, 0, 0, 0]) + struct.pack("<HH", width, height) + bytes([0x00, 0x02])
    return b"GIF89a" + screen + palette + frame + blocks + bytes([0x00, 0x3B])


def make_jpeg(width: int = 1, height: int = 1) -> bytes:
    """A minimal JPEG-signed blob with a valid SOF0 header (enough for signature/dimension
    sniffing, not
    decodable by an image library)."""
    sof = b"\xff\xc0\x00\x0b\x08" + struct.pack(">HH", height, width) + b"\x01\x01\x11\x00"
    return b"\xff\xd8\xff\xe0\x00\x04JF" + sof + b"\xff\xd9"


def make_webp(width: int = 1, height: int = 1) -> bytes:
    """A minimal WebP container (VP8X header; sniffable, not decodable)."""
    payload = b"WEBP" + b"VP8X" + struct.pack("<I", 10) + b"\x00\x00\x00\x00"
    payload += (width - 1).to_bytes(3, "little") + (height - 1).to_bytes(3, "little")
    return b"RIFF" + struct.pack("<I", len(payload)) + payload
