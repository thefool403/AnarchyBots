"""Builds the synthetic fixtures under ``tests/fixtures`` (see README.md there).

Everything is synthetic. Ids are the public examples from the upstream docs; the token is a fake.
All files are written with LF newlines and UTF-8 so the webhook bodies stay byte-exact.
"""

from __future__ import annotations

import copy
import hashlib
import hmac
import json
import struct
import zlib
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

TOKEN = "anb_test_0123456789abcdef0123456789abcdef"
BOT = "6f1c2b9e-3d4a-4e5f-8a7b-1c2d3e4f5a6b"
OTHER_BOT = "9a8b7c6d-5e4f-4a3b-8c2d-1e0f9a8b7c6d"
UID = "b0715e2c-8a3f-4c6d-9e1b-2a3c4d5e6f70"
USER = "0a1b2c3d-4e5f-4a6b-8c7d-9e0f1a2b3c4d"
THREAD = "48213"
NDC = 12
NOW_ISO = "2026-11-11T12:00:00.123Z"
T0 = "2026-11-11T12:00:00.000Z"
MEDIA = "https://media.example.test/media/Qx7b2r1-640-480v2_00.webp"
WEBHOOK_SECRET = "whsec_test_synthetic_0123456789abcdef0123456789abcdef"
OLD_WEBHOOK_SECRET = "whsec_test_synthetic_OLD_fedcba9876543210fedcba9876543210"
WEBHOOK_NOW = int(datetime(2026, 11, 30, 12, 0, 0, tzinfo=UTC).timestamp())
JSON_CT = "application/json; charset=utf-8"


class Writer:
    def __init__(self, root: Path) -> None:
        self.root = root
        self.written: list[str] = []

    def json(self, rel: str, obj: Any) -> None:
        self.bytes(rel, (json.dumps(obj, ensure_ascii=False, indent=2) + "\n").encode("utf-8"))

    def bytes(self, rel: str, data: bytes) -> None:
        p = self.root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(data)
        self.written.append(rel)


def env(body: dict[str, Any] | None = None, *, code: int = 0, duration: str = "4") -> dict[str, Any]:
    out: dict[str, Any] = {
        "anarchy:statuscode": code,
        "anarchy:timestamp": NOW_ISO,
        "anarchy:duration": duration,
    }
    out.update(body or {})
    return out


def err_body(cause: str, code: int, message: str, field: str | None = None) -> dict[str, Any]:
    d = env({"anarchy:message": message, "anarchy:error": cause}, code=code, duration="2")
    if field:
        d["anarchy:field"] = field
    return d


def req_headers(extra: dict[str, str] | None = None, *, json_body: bool = False) -> dict[str, str]:
    h = {"Authorization": f"Bot {TOKEN}"}
    if json_body:
        h["Content-Type"] = "application/json"
    h.update(extra or {})
    return h


# ------------------------------------------------------------------------------------ shapes
def bot_dev() -> dict[str, Any]:
    return {
        "botId": BOT, "uid": UID, "name": "Mi bot", "webhookUrl": None, "status": 0, "ndcId": None,
        "readAllMessages": False, "commandPrefix": "!", "statusText": None, "createdTime": T0, "icon": None,
        "kind": "developer", "eventsMode": "polling",
    }


def bot_community() -> dict[str, Any]:
    return {
        "botId": BOT, "uid": UID, "name": "DJ", "webhookUrl": None, "status": 0, "ndcId": NDC,
        "readAllMessages": False, "commandPrefix": "!", "statusText": None, "createdTime": T0,
        "icon": "https://media.example.test/media/icon.webp", "kind": "community", "eventsMode": "polling",
    }


def strip_kind(bot: dict[str, Any]) -> dict[str, Any]:
    b = copy.deepcopy(bot)
    b.pop("kind", None)
    b.pop("eventsMode", None)
    return b


def profile(**over: Any) -> dict[str, Any]:
    p: dict[str, Any] = {
        "bio": "Hola, soy DJ.\n[B]Comandos[/B]: !play, !stop\n[IMG=g7k2p9]",
        "cover": None, "backgroundColor": None, "accentColor": "#5865F2", "coverAnimation": "slow",
        "gallery": [{"url": "https://media.example.test/media/Pq81a.webp", "refId": "g7k2p9", "caption": "Logo"}],
    }
    p.update(over)
    return p


def thread() -> dict[str, Any]:
    return {"threadId": THREAD, "ndcId": NDC, "title": "General", "icon": None, "addedTime": T0}


def author(role: int | None = 101, level: int = 7) -> dict[str, Any]:
    return {"uid": USER, "nickname": "Ana", "role": role, "level": level}


def event_message(*, edited: bool = False, content: str = "!play lofi") -> dict[str, Any]:
    m: dict[str, Any] = {
        "messageId": "90210", "content": content, "createdTime": T0, "mentions": [], "author": author(),
    }
    if edited:
        m["editedTime"] = "2026-11-11T12:01:30.000Z"
    return m


def stored_message(content: str | None = "¿Quién gana?", buttons: list[dict[str, str]] | None = None, **ext: Any) -> dict[str, Any]:
    bot_ext: dict[str, Any] = {"id": BOT, "buttons": buttons if buttons is not None else []}
    bot_ext.update(ext)
    return {
        "messageId": "90211", "threadId": THREAD, "uid": UID, "type": 0, "content": content, "createdTime": T0,
        "mediaValue": None, "mediaType": 0, "extensions": {"bot": bot_ext},
    }


# ------------------------------------------------------------------------------------ events
def common(type_: str, n: int) -> dict[str, Any]:
    return {
        "type": type_, "threadId": THREAD, "ndcId": NDC, "eventId": f"7c8d9e0f-1a2b-4c3d-8e4f-{n:012d}",
        "eventTime": T0, "botId": BOT,
    }


def events() -> dict[str, dict[str, Any]]:
    """All 13 documented events (key order follows the upstream samples)."""
    user = {"uid": USER, "nickname": "Ana"}
    out: dict[str, dict[str, Any]] = {}

    def add(type_: str, n: int, **fields: Any) -> None:
        base = common(type_, n)
        e: dict[str, Any] = {"type": type_, "threadId": THREAD}
        e.update(fields)
        e.update({k: base[k] for k in ("ndcId", "eventId", "eventTime", "botId")})
        out[type_] = e

    add("message", 1, message=event_message(), trigger="command", command={"name": "play", "args": ["lofi"], "text": "lofi"})
    add("message.edited", 2, message=event_message(edited=True), trigger="command",
        command={"name": "play", "args": ["lofi"], "text": "lofi"})
    add("message.deleted", 3, messageId="90210")
    add("interaction", 4, messageId="90211", buttonId="a", label="Equipo A", user=user)
    add("room.join", 5, user=user, speaker=False)
    add("room.leave", 6, user=user)
    add("room.speaker", 7, user=user, speaker=True)
    add("room.ready", 8)
    add("room.kicked", 9, retryAfter=1800)
    add("room.end", 10)
    add("thread.added", 11, thread={"title": "General"})
    add("thread.removed", 12)
    out["ping"] = {"type": "ping", "eventId": "7c8d9e0f-1a2b-4c3d-8e4f-000000000013", "eventTime": T0, "botId": BOT}
    return out


def extra_events() -> dict[str, dict[str, Any]]:
    ev = events()
    out: dict[str, dict[str, Any]] = {}
    out["unknown_future_type"] = {
        "type": "poll.vote", "threadId": THREAD, "ndcId": NDC, "pollId": "77", "choice": "a",
        "voter": {"uid": USER, "nickname": "Ana", "badge": "gold"},
        "eventId": "7c8d9e0f-1a2b-4c3d-8e4f-000000000100", "eventTime": T0, "botId": BOT,
    }
    m = copy.deepcopy(ev["message"])
    m["eventId"] = "7c8d9e0f-1a2b-4c3d-8e4f-000000000101"
    m["futureTopLevelField"] = {"nested": [1, 2, {"deep": True}]}
    m["message"]["futureMessageField"] = "x"
    m["message"]["author"]["futureAuthorField"] = 42
    m["command"]["futureCommandField"] = None
    out["message_extra_fields"] = m
    mention = copy.deepcopy(ev["message"])
    mention["eventId"] = "7c8d9e0f-1a2b-4c3d-8e4f-000000000102"
    mention["trigger"] = "mention"
    mention["message"]["content"] = "hola @DJ"
    mention["message"]["mentions"] = [BOT]
    del mention["command"]
    out["message_mention"] = mention
    reply = copy.deepcopy(ev["message"])
    reply["eventId"] = "7c8d9e0f-1a2b-4c3d-8e4f-000000000103"
    reply["trigger"] = "reply"
    reply["message"]["content"] = "gracias"
    reply["message"]["replyMessageId"] = "90200"
    del reply["command"]
    out["message_reply"] = reply
    readall = copy.deepcopy(ev["message"])
    readall["eventId"] = "7c8d9e0f-1a2b-4c3d-8e4f-000000000104"
    readall["trigger"] = None
    readall["message"]["content"] = "just chatting"
    readall["message"]["author"]["role"] = None
    readall["message"]["author"]["level"] = 0
    del readall["command"]
    out["message_read_all"] = readall
    inter = copy.deepcopy(ev["interaction"])
    inter["eventId"] = "7c8d9e0f-1a2b-4c3d-8e4f-000000000105"
    inter["user"]["nickname"] = None
    out["interaction_null_nickname"] = inter
    return out


# ------------------------------------------------------------------------------------ responses
class Resp:
    """Collects ``responses/*.json`` fixtures and the operation → files index."""

    def __init__(self, w: Writer) -> None:
        self.w = w
        self.ops: dict[str, list[str]] = {}

    def add(
        self,
        op: str,
        variant: str | None,
        description: str,
        method: str,
        path: str,
        *,
        query: dict[str, str] | None = None,
        body: Any = None,
        body_file: str | None = None,
        content_type: str | None = None,
        extra_req_headers: dict[str, str] | None = None,
        status: int = 200,
        resp_body: Any = None,
        resp_headers: dict[str, str] | None = None,
        notes: str | None = None,
    ) -> None:
        name = op if variant is None else f"{op}__{variant}"
        headers = req_headers(extra_req_headers, json_body=body is not None)
        if content_type:
            headers["Content-Type"] = content_type
        request: dict[str, Any] = {"method": method, "path": path, "full_path": "/bot-api/v1" + path, "query": query or {}, "headers": headers}
        if body_file:
            request["body"] = None
            request["body_file"] = body_file
        else:
            request["body"] = body
        fx: dict[str, Any] = {
            "operation": op,
            "description": description,
            "synthetic": True,
            "request": request,
            "response": {"status": status, "headers": {"Content-Type": JSON_CT, **(resp_headers or {})}, "body": resp_body},
        }
        if notes:
            fx["notes"] = notes
        rel = f"responses/{name}.json"
        self.w.json(rel, fx)
        self.ops.setdefault(op, []).append(rel)


def build_responses(w: Writer) -> dict[str, list[str]]:
    r = Resp(w)
    ev = events()
    # ---- GET /me
    r.add("getMe", None, "Developer bot with no chats yet (quick start step 2).", "GET", "/me",
          resp_body=env({"bot": bot_dev(), "threadIds": [], "threadList": [], "webhook": None}))
    r.add("getMe", "community", "Community bot in one chat.", "GET", "/me",
          resp_body=env({"bot": bot_community(), "threadIds": [THREAD],
                         "threadList": [{"threadId": THREAD, "ndcId": NDC, "title": "General", "icon": None, "addedTime": T0}],
                         "webhook": None}))
    wb = bot_dev()
    wb.update(webhookUrl="https://bot.example.test/hook", eventsMode="webhook", ndcId=NDC)
    r.add("getMe", "webhook_health", "Webhook bot whose webhook is paused after 10 failures (health shape from the official TS client types).",
          "GET", "/me",
          resp_body=env({"bot": wb, "threadIds": [THREAD],
                         "threadList": [{"threadId": THREAD, "ndcId": NDC, "title": "General", "icon": None, "addedTime": T0}],
                         "webhook": {"lastSuccessTime": "2026-11-11T11:00:00.000Z", "lastFailureTime": T0,
                                     "lastFailureReason": "http_error", "failureStreak": 10, "paused": True}}),
          notes="webhook health object keys are documented only by the official TS client types (anarchy-bot.ts).")
    # ---- PATCH /me
    patched = strip_kind(bot_community())
    patched["statusText"] = "Sonando: lofi"
    r.add("patchMe", None, "Update status, bio, accent color, cover animation and gallery caption.", "PATCH", "/me",
          body={"status": "Sonando: lofi", "bio": "Hola, soy DJ.\n[B]Comandos[/B]: !play, !stop\n[IMG=g7k2p9]",
                "accentColor": "#5865F2", "coverAnimation": "slow", "gallery": [{"refId": "g7k2p9", "caption": "Logo"}]},
          resp_body=env({"bot": patched, "profile": profile()}))
    r.add("patchMe", "read_profile", "PATCH {} only reads the profile (counts toward bot-profile).", "PATCH", "/me", body={},
          resp_body=env({"bot": strip_kind(bot_community()), "profile": profile()}))
    cleared = strip_kind(bot_community())
    r.add("patchMe", "clear_fields", "Explicit nulls clear status/bio/colors/animation and remove the cover.", "PATCH", "/me",
          body={"status": None, "bio": None, "backgroundColor": None, "accentColor": None, "coverAnimation": None, "cover": None},
          resp_body=env({"bot": cleared, "profile": profile(bio=None, cover=None, backgroundColor=None, accentColor=None, coverAnimation=None)}),
          notes="UNSET (omitted) vs null: only the keys present in the request body change.")
    two = [{"url": "https://media.example.test/media/Lm02b.webp", "refId": "h1x0c3", "caption": None},
           {"url": "https://media.example.test/media/Pq81a.webp", "refId": "g7k2p9", "caption": "Logo"}]
    r.add("patchMe", "reorder_gallery", "Reorder the gallery (unnamed images would be removed); caption left out keeps the old one, null removes it.",
          "PATCH", "/me", body={"gallery": [{"refId": "h1x0c3"}, {"refId": "g7k2p9", "caption": "Logo"}]},
          resp_body=env({"bot": strip_kind(bot_community()), "profile": profile(gallery=two)}))
    # ---- uploads
    r.add("putMeIcon", None, "Change the picture (raw PNG bytes).", "PUT", "/me/icon", body_file="images/tiny.png", content_type="image/png",
          resp_body=env({"bot": strip_kind(bot_community()), "profile": profile()}))
    r.add("putMeCover", None, "Change the cover (raw PNG bytes).", "PUT", "/me/cover", body_file="images/tiny.png", content_type="image/png",
          resp_body=env({"bot": strip_kind(bot_community()), "profile": profile(cover="https://media.example.test/media/Zk3c9.webp")}))
    r.add("postMeGallery", None, "Add a gallery image; added.refId is what the bio uses as [IMG=refId].", "POST", "/me/gallery",
          body_file="images/tiny.png", content_type="image/png",
          resp_body=env({"bot": strip_kind(bot_community()), "profile": profile(gallery=[
              {"url": "https://media.example.test/media/Pq81a.webp", "refId": "g7k2p9", "caption": "Logo"},
              {"url": "https://media.example.test/media/Lm02b.webp", "refId": "h1x0c3", "caption": None}]),
              "added": {"url": "https://media.example.test/media/Lm02b.webp", "refId": "h1x0c3"}}))
    r.add("postMedia", None, "Upload a chat image; returns media.url.", "POST", "/media", body_file="images/tiny.png", content_type="image/png",
          resp_body=env({"media": {"url": MEDIA}}))
    # ---- thread
    r.add("getThread", None, "A chat the bot is in.", "GET", f"/threads/{THREAD}", resp_body=env({"thread": thread()}))
    # ---- events
    page = [ev["message"], ev["interaction"], extra_events()["unknown_future_type"]]
    r.add("getEvents", None, "A page with a message, an interaction and an unknown future event type.", "GET", "/events",
          query={"after": "17"}, resp_body=env({"eventList": page, "cursor": "20", "missed": False}))
    r.add("getEvents", "empty", "First call without `after`: empty, starts keeping events (quick start step 3).", "GET", "/events",
          resp_body=env({"eventList": [], "cursor": "0", "missed": False}))
    r.add("getEvents", "missed", "Events were lost between the cursor and what came: go on from the new cursor.", "GET", "/events",
          query={"after": "3"}, resp_body=env({"eventList": [ev["message"]], "cursor": "1003", "missed": True}))
    r.add("getEvents", "long_poll", "Long poll (wait=25) answered by one interaction.", "GET", "/events",
          query={"after": "17", "wait": "25", "limit": "50", "types": "message,interaction"},
          resp_body=env({"eventList": [ev["interaction"]], "cursor": "18", "missed": False}))
    r.add("postEventsTest", None, "Webhook test where the bot's server answered 500 three times.", "POST", "/events/test",
          resp_body=env({"event": ev["ping"], "delivery": {"via": "webhook", "ok": False, "attempts": 3, "status": 500,
                                                           "reason": "http_error", "durationMs": 2710}}))
    r.add("postEventsTest", "queue", "No webhook: the ping waits in the queue ('queue' value comes from the official TS client type).",
          "POST", "/events/test",
          resp_body=env({"event": ev["ping"], "delivery": {"via": "queue", "ok": True, "attempts": 1, "durationMs": 3}}))
    r.add("getWebhookFailures", None, "Failed deliveries, newest first.", "GET", "/webhook/failures", query={"limit": "5"},
          resp_body=env({"webhookUrl": "https://bot.example.test/hook", "failureList": [
              {"eventId": "1d2e3f40-5a6b-4c7d-8e9f-0a1b2c3d4e5f", "type": "message", "threadId": THREAD, "time": T0,
               "reason": "http_error", "status": 500, "attempts": 3},
              {"eventId": "1d2e3f40-5a6b-4c7d-8e9f-0a1b2c3d4e60", "type": "ping", "threadId": None, "time": T0,
               "reason": "timeout", "status": None, "attempts": 1}]}))
    r.add("getWebhookFailures", "empty", "No failures (and no webhook).", "GET", "/webhook/failures",
          resp_body=env({"webhookUrl": None, "failureList": []}))
    # ---- messages
    btns = [{"id": "a", "label": "Equipo A"}, {"id": "b", "label": "Equipo B"}]
    r.add("postMessage", None, "Text with two buttons.", "POST", f"/threads/{THREAD}/messages",
          body={"content": "¿Quién gana?", "buttons": btns},
          extra_req_headers={"Idempotency-Key": "0123456789abcdef0123456789abcdef"},
          resp_body=env({"message": stored_message(buttons=btns)}))
    r.add("postMessage", "reply", "Quoting a message: only replyMessageId in the answer (full quote only if readable; its shape is undocumented).",
          "POST", f"/threads/{THREAD}/messages", body={"content": "pong", "replyMessageId": "90210"},
          extra_req_headers={"Idempotency-Key": "fedcba9876543210fedcba9876543210"},
          resp_body=env({"message": {**stored_message(content="pong"), "replyMessageId": "90210"}}))
    photo = stored_message(content=None)
    photo.update(mediaValue=MEDIA, mediaType=100)
    r.add("postMessage", "photo", "A photo alone (image = a media.url from POST /media).", "POST", f"/threads/{THREAD}/messages",
          body={"image": MEDIA}, extra_req_headers={"Idempotency-Key": "photo-0001"}, resp_body=env({"message": photo}))
    embed_req = {"title": "Partida terminada", "description": "Ganó Ana en la ronda final.", "url": "https://bot.example.test/partidas/77",
                 "color": "#5865f2", "author": {"name": "DJ"}, "footer": {"text": "Ronda 3 de 3"},
                 "fields": [{"name": "Puntos", "value": "12", "inline": True}, {"name": "Racha", "value": "3", "inline": True}], "image": MEDIA}
    embed_stored = {**{k: v for k, v in embed_req.items() if k != "image"}, "image": {"url": MEDIA}}
    summary = ("Resultado:\n\nDJ\n「Partida terminada」\nGanó Ana en la ronda final.\nPuntos: 12\nRacha: 3\nRonda 3 de 3\n"
               "https://bot.example.test/partidas/77\n" + MEDIA)
    r.add("postMessage", "embed", "Text + embed + one button. Note stored embed.image is {url} while the request sends a string.",
          "POST", f"/threads/{THREAD}/messages",
          body={"content": "Resultado:", "embed": embed_req, "buttons": [{"id": "otra", "label": "Otra partida"}]},
          extra_req_headers={"Idempotency-Key": "embed-0001"},
          resp_body=env({"message": stored_message(content=summary, buttons=[{"id": "otra", "label": "Otra partida"}],
                                                   embed=embed_stored, text="Resultado:")}))
    replay = stored_message(content="Ya empezó")
    r.add("postMessage", "idempotent_replay", "Same Idempotency-Key within 10 minutes: the first message again, Idempotent-Replayed: true, nothing posted.",
          "POST", f"/threads/{THREAD}/messages", body={"content": "Ya empezó"},
          extra_req_headers={"Idempotency-Key": "pedido-42"}, resp_body=env({"message": replay}),
          resp_headers={"Idempotent-Replayed": "true"})
    r.add("getMessage", None, "A person's message the bot could have received (event shape plus own=false).", "GET",
          f"/threads/{THREAD}/messages/90210",
          resp_body=env({"message": {**event_message(), "own": False}}))
    own = {**event_message(content="¿Quién gana?"), "messageId": "90211",
           "author": {"uid": UID, "nickname": "DJ", "role": None, "level": 0}, "own": True, "buttons": btns, "editedTime": None}
    r.add("getMessage", "own", "The bot's own message (adds buttons and editedTime; author shape for own messages is not documented, values synthetic).",
          "GET", f"/threads/{THREAD}/messages/90211", resp_body=env({"message": own}))
    edited = stored_message(content="Votación cerrada: gana A")
    edited["extensions"]["editedTime"] = "2026-11-11T12:05:00.000Z"
    r.add("patchMessage", None, "Edit the text and remove all buttons.", "PATCH", f"/threads/{THREAD}/messages/90211",
          body={"content": "Votación cerrada: gana A", "removeButtons": True}, resp_body=env({"message": edited}))
    r.add("patchMessage", "remove_selected_buttons", "Remove only button 'a'.", "PATCH", f"/threads/{THREAD}/messages/90211",
          body={"removeButtons": ["a"]}, resp_body=env({"message": stored_message(buttons=[btns[1]])}))
    r.add("deleteMessage", None, "Delete an own message (envelope only).", "DELETE", f"/threads/{THREAD}/messages/90211",
          resp_body=env({}))
    r.add("deleteMessage", "bare", "Delete as printed in the API reference: {} without envelope.", "DELETE", f"/threads/{THREAD}/messages/90211",
          resp_body={})
    rooms = [{"threadId": THREAD, "title": "Música", "channelType": "voice", "participantCount": 4, "joined": False}]
    r.add("getLiveRooms", None, "Live rooms (community bot) with envelope.", "GET", "/live-rooms", resp_body=env({"roomList": rooms}))
    r.add("getLiveRooms", "bare", "As printed in the API reference (no envelope).", "GET", "/live-rooms", resp_body={"roomList": rooms})
    grant = {"url": "wss://livekit.example.test", "token": "eyJhbGciOiJIUzI1NiJ9.eyJzeW50aGV0aWMiOnRydWV9.c3ludGhldGljLXNpZw",
             "identity": f"bot:{BOT}:3f9a1c2b7d4e"}
    r.add("postLiveRoomJoin", None, "LiveKit grant (valid 60 s) with envelope. Token is a synthetic non-JWT-valid string.", "POST",
          f"/live-rooms/{THREAD}/join", resp_body=env(grant))
    r.add("postLiveRoomJoin", "bare", "As printed in the API reference (no envelope).", "POST", f"/live-rooms/{THREAD}/join", resp_body=grant)
    r.add("postLiveRoomLeave", None, "Leave (envelope only).", "POST", f"/live-rooms/{THREAD}/leave", resp_body=env({}))
    r.add("postLiveRoomLeave", "bare", "As printed in the API reference: {}.", "POST", f"/live-rooms/{THREAD}/leave", resp_body={})
    return r.ops


# ------------------------------------------------------------------------------------ errors
def build_errors(w: Writer, rows: list[tuple[str, int, int, str, str]]) -> tuple[dict[str, str], dict[str, str]]:
    ctx: dict[str, tuple[str, str, dict[str, Any] | None]] = {
        "invalid_token": ("GET", "/me", None),
        "rate_limited": ("POST", f"/threads/{THREAD}/messages", {"content": "hi"}),
        "invalid_request": ("POST", f"/threads/{THREAD}/messages", {"content": "hi", "buttons": [{"id": "x", "label": ""}]}),
        "not_found": ("GET", "/no-such-route", None),
        "internal": ("GET", "/me", None),
        "unavailable": ("POST", f"/threads/{THREAD}/messages", {"content": "hi"}),
        "payload_too_large": ("POST", "/media", None),
        "invalid_name": ("PATCH", "/me", {"name": "Team Anarchy"}),
        "chat_not_found": ("GET", "/threads/99999999", None),
        "not_in_chat": ("POST", f"/threads/{THREAD}/messages", {"content": "hi"}),
        "invalid_buttons": ("POST", f"/threads/{THREAD}/messages", {"content": "hi", "buttons": [{"id": "bad id", "label": "x"}]}),
        "invalid_content": ("POST", f"/threads/{THREAD}/messages", {"content": ""}),
        "message_too_long": ("POST", f"/threads/{THREAD}/messages", {"content": "x" * 2001}),
        "not_community_bot": ("GET", "/live-rooms", None),
        "room_not_found": ("POST", f"/live-rooms/{THREAD}/join", None),
        "room_kicked": ("POST", f"/live-rooms/{THREAD}/join", None),
        "too_many_rooms": ("POST", f"/live-rooms/{THREAD}/join", None),
        "live_unavailable": ("POST", f"/live-rooms/{THREAD}/join", None),
        "invalid_status": ("PATCH", "/me", {"status": "x" * 41}),
        "invalid_prefix": ("PATCH", "/me", {"commandPrefix": "/"}),
        "invalid_icon": ("PUT", "/me/icon", None),
        "image_busy": ("POST", "/media", None),
        "edit_window_closed": ("PATCH", f"/threads/{THREAD}/messages/90211", {"content": "late edit"}),
        "not_editable": ("PATCH", f"/threads/{THREAD}/messages/90211", {"content": "edit a photo"}),
        "invalid_cursor": ("GET", "/events", None),
        "message_not_found": ("GET", f"/threads/{THREAD}/messages/1", None),
        "webhook_mode": ("GET", "/events", None),
        "invalid_idempotency_key": ("POST", f"/threads/{THREAD}/messages", {"content": "hi"}),
        "invalid_bio": ("PATCH", "/me", {"bio": "Team Anarchy official"}),
        "invalid_style": ("PATCH", "/me", {"accentColor": "red"}),
        "invalid_gallery": ("PATCH", "/me", {"gallery": [{"refId": "nope"}]}),
        "invalid_image": ("POST", "/media", None),
        "invalid_embed": ("POST", f"/threads/{THREAD}/messages", {"embed": {"title": "x", "url": "http://insecure.example.test"}}),
    }
    query = {"invalid_cursor": {"after": "999999"}}
    extra_req: dict[str, dict[str, str]] = {"invalid_idempotency_key": {"Idempotency-Key": "bad key!"}}
    raw_causes = {"payload_too_large", "invalid_icon", "image_busy", "invalid_image"}
    files: dict[str, str] = {}
    for cause, http, code, message, _action in rows:
        method, path, body = ctx[cause]
        headers: dict[str, str] = {"Content-Type": JSON_CT}
        if cause == "rate_limited":
            headers.update({"Retry-After": "2", "X-RateLimit-Rule": "bot-send"})
        if cause == "unavailable":
            headers["Retry-After"] = "3"
        req = {"method": method, "path": path, "query": query.get(cause, {}),
               "headers": req_headers(extra_req.get(cause), json_body=body is not None), "body": body}
        if cause in raw_causes:
            req["headers"]["Content-Type"] = "image/png"
            req["body"] = None
            req["body_file"] = "images/tiny.png"
        field = "body.buttons.0.label" if cause == "invalid_request" else None
        fx = {
            "cause": cause, "description": f"Documented error `{cause}` (HTTP {http}, anarchy:statuscode {code}).", "synthetic": True,
            "request": req,
            "response": {"status": http, "headers": headers, "body": err_body(cause, code, message, field)},
        }
        rel = f"errors/{cause}.json"
        w.json(rel, fx)
        files[cause] = rel
    # ------- transport / protocol edge cases (not documented causes)
    http_cases: dict[str, str] = {}

    def case(name: str, description: str, status: int, headers: dict[str, str], body: Any = None, body_bytes: bytes | None = None,
             method: str = "GET", path: str = "/me", **extra: Any) -> None:
        resp: dict[str, Any] = {"status": status, "headers": headers}
        if body_bytes is not None:
            w.bytes(f"errors/_http/{name}.body", body_bytes)
            resp["body_file"] = f"errors/_http/{name}.body"
        else:
            resp["body"] = body
        fx = {"case": name, "description": description, "synthetic": True,
              "request": {"method": method, "path": path, "query": {}, "headers": req_headers(), "body": None}, "response": resp, **extra}
        rel = f"errors/_http/{name}.json"
        w.json(rel, fx)
        http_cases[name] = rel

    jh = {"Content-Type": JSON_CT}
    case("rate_limited__bot_thread", "429 from the per-chat rule.", 429, {**jh, "Retry-After": "4", "X-RateLimit-Rule": "bot-thread"},
         err_body("rate_limited", 2105, "Too many requests"), method="PATCH", path=f"/threads/{THREAD}/messages/90211")
    case("rate_limited__ip", "429 from the per-address rule.", 429, {**jh, "Retry-After": "1", "X-RateLimit-Rule": "bot-api-ip"},
         err_body("rate_limited", 2105, "Too many requests"))
    case("rate_limited__no_retry_after", "429 without Retry-After (documented to always carry it; be defensive).", 429,
         {**jh, "X-RateLimit-Rule": "bot-read"}, err_body("rate_limited", 2105, "Too many requests"))
    case("rate_limited__garbage_retry_after", "429 with a non-numeric Retry-After.", 429,
         {**jh, "Retry-After": "soon", "X-RateLimit-Rule": "bot-read"}, err_body("rate_limited", 2105, "Too many requests"))
    case("rate_limited__huge_retry_after", "429 asking for a very long wait (SDK must cap/refuse, not sleep).", 429,
         {**jh, "Retry-After": "86400", "X-RateLimit-Rule": "bot-icon"}, err_body("rate_limited", 2105, "Too many requests"))
    case("unavailable__no_retry_after", "503 without Retry-After.", 503, jh, err_body("unavailable", 503, "The service is restarting, try again in a few seconds"))
    case("unknown_cause__4xx", "A future cause the SDK does not know (v1 only grows).", 403, jh,
         err_body("quota_exceeded", 3999, "Daily quota exceeded"))
    case("unknown_cause__5xx", "A future 5xx cause.", 502, jh, err_body("upstream_down", 3998, "Upstream is down"))
    case("unknown_cause__with_field", "Unknown cause that also carries anarchy:field.", 400, jh,
         err_body("invalid_sticker", 3997, "Invalid sticker", field="body.sticker.id"))
    case("non_json_502", "HTML error page from a proxy.", 502, {"Content-Type": "text/html; charset=utf-8"},
         body_bytes=b"<html><body><h1>502 Bad Gateway</h1></body></html>\n")
    case("empty_body_500", "500 with no body at all.", 500, {}, body_bytes=b"")
    case("empty_body_200", "200 with no body (documented answers always have JSON).", 200, jh, body_bytes=b"")
    case("malformed_json_200", "200 with truncated JSON.", 200, jh, body_bytes=b'{"anarchy:statuscode": 0, "bot": {"botId": "6f1c')
    case("json_array_200", "200 whose JSON is an array, not an object.", 200, jh, body_bytes=b"[]")
    case("json_scalar_200", "200 whose JSON is a scalar.", 200, jh, body_bytes=b"42")
    case("invalid_utf8_200", "200 with invalid UTF-8 in the body.", 200, jh, body_bytes=b'{"a": "\xff\xfe"}')
    case("wrong_content_type_200", "200 JSON body served as text/plain.", 200, {"Content-Type": "text/plain"},
         body_bytes=json.dumps(env({"bot": bot_dev(), "threadIds": [], "threadList": [], "webhook": None})).encode())
    case("api_error_in_200", "HTTP 200 whose envelope says it is an error (anarchy:statuscode != 0).", 200, jh,
         err_body("not_in_chat", 3210, "The bot is not in this chat"), method="POST", path=f"/threads/{THREAD}/messages")
    case("error_without_cause", "4xx JSON with no anarchy:error.", 400, jh, {"anarchy:statuscode": 400, "anarchy:message": "Bad request"})
    case("error_status_mismatch", "HTTP 400 but anarchy:statuscode 0 and an error cause.", 400, jh,
         {**env({"anarchy:error": "invalid_request", "anarchy:message": "Invalid request"})})
    case("redirect_302", "A redirect must never be followed (credentials!).", 302, {"Location": "https://evil.example.test/steal"}, body_bytes=b"")
    case("error_message_echoes_token", "A server message that echoes the bot token: the SDK must redact it from exceptions/logs.", 400, jh,
         err_body("invalid_request", 400, f"Invalid request for Authorization: Bot {TOKEN}", field="body.content"))
    case("error_message_html", "A server message containing markup/control characters.", 400, jh,
         err_body("invalid_request", 400, "<script>alert(1)</script>\r\nX-Injected: yes"))
    case("success_missing_envelope_keys", "200 object without any anarchy: keys (some routes are documented without the envelope).", 200, jh,
         {"roomList": []}, path="/live-rooms")
    return files, http_cases


# ------------------------------------------------------------------------------------ webhook
def sign(secret: str, ts: str, body: bytes) -> str:
    return hmac.new(secret.encode(), ts.encode() + b"." + body, hashlib.sha256).hexdigest()


def build_webhook(w: Writer) -> list[str]:
    ev = events()
    m = ev["message"]
    body_msg = json.dumps(m, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    inter = ev["interaction"]
    inter["label"] = "Sí"  # non-ASCII in the raw body
    body_uni = json.dumps(inter, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    tampered = json.loads(body_msg)
    tampered["message"]["content"] = "!play something-else"
    body_tampered = json.dumps(tampered, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    other = copy.deepcopy(m)
    other["botId"] = OTHER_BOT
    other["eventId"] = "7c8d9e0f-1a2b-4c3d-8e4f-000000000200"
    body_other = json.dumps(other, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    body_notjson = b"this is not json"
    pretty = (json.dumps(m, ensure_ascii=False, indent=2) + "\n").encode("utf-8")  # whitespace matters for signatures
    bodies = {
        "event_message": body_msg, "event_interaction_unicode": body_uni, "event_message_tampered": body_tampered,
        "event_other_bot": body_other, "not_json": body_notjson, "event_message_pretty": pretty,
        "event_ping": json.dumps(ev["ping"], separators=(",", ":")).encode(),
        "event_unknown_type": json.dumps(extra_events()["unknown_future_type"], ensure_ascii=False, separators=(",", ":")).encode("utf-8"),
    }
    for name, b in bodies.items():
        w.bytes(f"webhook/{name}.body", b)

    now = WEBHOOK_NOW
    vectors: list[dict[str, Any]] = []

    def vec(name: str, description: str, body_name: str, *, ts: int | str | None = None, secret: str = WEBHOOK_SECRET,
            signing_secret: str | None = None, sig: str | None = None, sig_override: str | None = None,
            valid: bool, reason: str | None = None, verify_secrets: list[str] | None = None, expect_bot_id: str | None = None,
            drop_headers: tuple[str, ...] = (), event_id_header: str | None = None, attempt: str = "1",
            sign_body: str | None = None, note: str | None = None, signature_valid: bool | None = None) -> None:
        tss = str(now if ts is None else ts)
        signed_body = bodies[sign_body or body_name]
        signature = sig_override
        if signature is None:
            signature = "v1=" + (sig if sig is not None else sign(signing_secret or secret, tss, signed_body))
        try:
            eid = json.loads(bodies[body_name]).get("eventId")
        except ValueError:
            eid = None
        headers = {"X-Anarchy-Bot-Timestamp": tss, "X-Anarchy-Bot-Signature": signature,
                   "X-Anarchy-Bot-Event-Id": event_id_header or eid or "none", "X-Anarchy-Bot-Attempt": attempt,
                   "Content-Type": "application/json"}
        for h in drop_headers:
            headers.pop(h, None)
        fx = {
            "name": name, "description": description, "synthetic": True,
            "reference_now": now,
            "verify_secrets": verify_secrets or [secret],
            "headers": headers, "body_file": f"webhook/{body_name}.body",
            "expected": {"valid": valid, "signature_valid": valid if signature_valid is None else signature_valid,
                         "reason": reason, "event_id": eid if valid else None, "reason_is_hint_only": True},
        }
        if expect_bot_id:
            fx["expect_bot_id"] = expect_bot_id
        if note:
            fx["note"] = note
        rel = f"webhook/{name}.json"
        w.json(rel, fx)
        vectors.append({"name": name, "file": rel})

    good = sign(WEBHOOK_SECRET, str(now), body_msg)
    vec("valid", "A correctly signed, fresh delivery.", "event_message", valid=True)
    vec("valid_unicode_body", "Signature over non-ASCII raw bytes (must verify bytes, not re-serialised JSON).", "event_interaction_unicode", valid=True)
    vec("valid_pretty_body", "Signed over a pretty-printed body: re-serialising would break the signature.", "event_message_pretty", valid=True)
    vec("valid_age_exactly_300", "Exactly at the tolerance edge (age 300 s) is accepted.", "event_message", ts=now - 300, valid=True)
    vec("valid_future_within_tolerance", "Timestamp 60 s in the future is accepted (|now-ts| <= 300).", "event_message", ts=now + 60, valid=True)
    vec("valid_ping", "A signed ping event (no threadId/ndcId).", "event_ping", valid=True)
    vec("valid_unknown_event_type", "Valid signature on an unknown future event type: verification passes, dispatch treats it as UnknownEvent.",
        "event_unknown_type", valid=True)
    vec("valid_retry_attempt_2", "Same event delivered again (attempt 2, later timestamp): de-duplicate on body eventId.", "event_message",
        ts=now + 5, attempt="2", valid=True)
    vec("valid_header_event_id_lies", "X-Anarchy-Bot-Event-Id header differs from the signed body eventId: trust the body only.",
        "event_message", event_id_header="00000000-0000-4000-8000-000000000000", valid=True)
    vec("stale_301", "Age 301 s: rejected.", "event_message", ts=now - 301, valid=False, reason="stale_timestamp")
    vec("stale_old", "Hours old: rejected (replay).", "event_message", ts=now - 7200, valid=False, reason="stale_timestamp")
    vec("future_301", "Timestamp 301 s ahead: rejected (the reference implementation uses abs()).", "event_message", ts=now + 301,
        valid=False, reason="future_timestamp")
    vec("bad_signature", "Right length and format, wrong value.", "event_message",
        sig=("0" if good[0] != "0" else "1") + good[1:], valid=False, reason="signature_mismatch")
    vec("signature_too_short", "Signature shorter than 64 hex chars: must reject, not raise.", "event_message", sig=good[:10], valid=False,
        reason="signature_length_mismatch")
    vec("signature_too_long", "Signature longer than 64 hex chars.", "event_message", sig=good + "ab", valid=False, reason="signature_length_mismatch")
    vec("signature_empty", "v1= with nothing after.", "event_message", sig_override="v1=", valid=False, reason="signature_length_mismatch")
    vec("signature_uppercase_hex", "Uppercase hex: the reference implementations compare case-sensitively against lowercase hex.",
        "event_message", sig=good.upper(), valid=False, reason="signature_mismatch",
        note="Strict reading of the reference implementation; the upstream docs do not discuss case.")
    vec("signature_wrong_prefix", "v2= prefix.", "event_message", sig_override="v2=" + good, valid=False, reason="invalid_signature_format")
    vec("signature_no_prefix", "Hex without the v1= prefix.", "event_message", sig_override=good, valid=False, reason="invalid_signature_format")
    vec("signature_missing", "No signature header.", "event_message", drop_headers=("X-Anarchy-Bot-Signature",), valid=False,
        reason="missing_signature")
    vec("timestamp_missing", "No timestamp header.", "event_message", drop_headers=("X-Anarchy-Bot-Timestamp",), valid=False,
        reason="missing_timestamp")
    vec("timestamp_non_digit", "Timestamp '12ab'.", "event_message", ts="12ab", sig=good, valid=False, reason="invalid_timestamp")
    vec("timestamp_negative", "Timestamp '-5'.", "event_message", ts="-5", sig=good, valid=False, reason="invalid_timestamp")
    vec("timestamp_whitespace", "Timestamp with surrounding whitespace.", "event_message", ts=f" {now} ", sig=good, valid=False,
        reason="invalid_timestamp")
    vec("timestamp_float", "Timestamp '1795000000.5'.", "event_message", ts=f"{now}.5", sig=good, valid=False, reason="invalid_timestamp")
    vec("tampered_body", "Body modified after signing.", "event_message_tampered", sign_body="event_message", valid=False,
        reason="signature_mismatch")
    vec("wrong_secret", "Signed with a different secret.", "event_message", signing_secret="whsec_test_synthetic_WRONG", valid=False,
        reason="signature_mismatch")
    vec("signed_not_json", "Valid signature over a body that is not JSON.", "not_json", valid=False, signature_valid=True,
        reason="invalid_body")
    vec("other_bot_event", "Valid signature, but the verified body belongs to another bot than expected.", "event_other_bot",
        valid=False, signature_valid=True, reason="bot_mismatch", expect_bot_id=BOT,
        note="The signature verifies; bot identity matching (expect_bot_id vs body.botId) must reject the delivery.")
    vec("rotation_old_secret_only_new_configured", "Signed with the OLD secret; only the NEW secret is configured: rejected.", "event_message",
        signing_secret=OLD_WEBHOOK_SECRET, valid=False, reason="signature_mismatch", verify_secrets=[WEBHOOK_SECRET])
    vec("rotation_old_secret_accepted_during_rotation", "Signed with the OLD secret; both configured: accepted.", "event_message",
        signing_secret=OLD_WEBHOOK_SECRET, valid=True, verify_secrets=[WEBHOOK_SECRET, OLD_WEBHOOK_SECRET])
    return [v["file"] for v in vectors]


# ------------------------------------------------------------------------------------ images
def _png(w: int = 1, h: int = 1, rgba: tuple[int, int, int, int] = (255, 0, 0, 255)) -> bytes:
    def chunk(tag: bytes, data: bytes) -> bytes:
        c = struct.pack(">I", len(data)) + tag + data
        return c + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF)

    raw = b"".join(b"\x00" + bytes(rgba) * w for _ in range(h))
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", w, h, 8, 6, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(raw, 9)) + chunk(b"IEND", b""))


GIF_1X1 = (b"GIF89a\x01\x00\x01\x00\x80\x00\x00\x00\x00\x00\xff\xff\xff!\xf9\x04\x01\x00\x00\x00\x00,"
           b"\x00\x00\x00\x00\x01\x00\x01\x00\x00\x02\x02D\x01\x00;")


def build_images(w: Writer) -> dict[str, Any]:
    from io import BytesIO

    from PIL import Image

    def pil(fmt: str, size: tuple[int, int] = (2, 2), **kw: Any) -> bytes:
        im = Image.new("RGB", size, (255, 0, 0))
        buf = BytesIO()
        im.save(buf, fmt, **kw)
        return buf.getvalue()

    frames = [Image.new("P", (4, 4), 0), Image.new("P", (4, 4), 1)]
    buf = BytesIO()
    frames[0].save(buf, "GIF", save_all=True, append_images=frames[1:], duration=100, loop=0)
    valid = {
        "tiny.png": ("PNG", "image/png", 1, 1, _png()),
        "tiny.jpg": ("JPEG", "image/jpeg", 2, 2, pil("JPEG", quality=50)),
        "tiny.webp": ("WEBP", "image/webp", 2, 2, pil("WEBP", lossless=True)),
        "tiny.gif": ("GIF", "image/gif", 1, 1, GIF_1X1),
        "animated.gif": ("GIF", "image/gif", 4, 4, buf.getvalue()),
        "tiny_rgba_16x16.png": ("PNG", "image/png", 16, 16, _png(16, 16, (0, 128, 255, 128))),
    }
    meta: dict[str, Any] = {"valid": {}, "malformed": {}}
    for name, (fmt, mime, wd, ht, data) in valid.items():
        w.bytes(f"images/{name}", data)
        meta["valid"][name] = {"format": fmt, "mime": mime, "width": wd, "height": ht, "bytes": len(data),
                               "sha256": hashlib.sha256(data).hexdigest()}
    png = valid["tiny.png"][4]
    jpg = valid["tiny.jpg"][4]
    bmp = BytesIO()
    Image.new("RGB", (1, 1), (0, 255, 0)).save(bmp, "BMP")
    malformed: dict[str, tuple[bytes, str]] = {
        "truncated.png": (png[:40], "valid PNG signature, truncated mid-chunk"),
        "png_signature_garbage.png": (b"\x89PNG\r\n\x1a\n" + bytes(range(100)), "PNG signature followed by garbage"),
        "truncated.jpg": (jpg[: len(jpg) // 2], "JPEG cut in half (no EOI)"),
        "gif_header_only.gif": (b"GIF89a", "GIF magic and nothing else"),
        "riff_not_webp.webp": (b"RIFF\x24\x00\x00\x00WAVEfmt " + b"\x00" * 20, "RIFF container that is WAVE, not WEBP"),
        "text_as_png.png": (b"hello, this is not an image\n", "plain text with a .png name"),
        "svg_as_png.png": (b'<svg xmlns="http://www.w3.org/2000/svg" width="1" height="1"></svg>', "SVG (unsupported, script-capable) with a .png name"),
        "html_as_jpg.jpg": (b"<!doctype html><html><script>alert(1)</script></html>", "HTML with a .jpg name"),
        "empty.bin": (b"", "zero bytes"),
        "one_byte.bin": (b"\x89", "a single byte"),
        "unsupported_bmp.bmp": (bmp.getvalue(), "a valid BMP: real image but not an accepted format"),
        "png_with_trailing_html.png": (png + b"<script>alert(1)</script>", "valid PNG followed by trailing bytes (polyglot-style)"),
    }
    for name, (data, desc) in malformed.items():
        w.bytes(f"images/malformed/{name}", data)
        meta["malformed"][name] = {"description": desc, "bytes": len(data)}
    # the oversize case is generated in tests (a 513 KiB file would bloat the repo): documented here
    meta["generated_in_tests"] = {"oversize": "bytes of a valid PNG header + padding > 512*1024 (build in the test)"}
    return meta
