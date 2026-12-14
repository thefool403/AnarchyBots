"""Request validation for the fake server (what the real API checks, with the documented causes).

Everything raises :class:`ApiError`, which the HTTP layer turns into the upstream error envelope.

Assumptions where the upstream docs are silent (kept deliberately strict so SDK bugs surface):

* a value of the wrong JSON *type* is ``invalid_request`` with ``anarchy:field``; a value of the
  right type that breaks a documented *limit* gets the specific cause (``invalid_buttons``,
  ``invalid_embed`` ...);
* text longer than 2000 characters is ``message_too_long``; empty or blank text is
  ``invalid_content``;
* unknown keys in a JSON body are ignored (the API only grows).
"""

from __future__ import annotations

import json
import re
from typing import TYPE_CHECKING, Any, cast
from urllib.parse import urlsplit

from AnarchyBots.testing import _spec as spec
from AnarchyBots.testing._state import GalleryImage

if TYPE_CHECKING:
    from collections.abc import Callable

    from AnarchyBots.testing._util import JsonDict

__all__ = [
    "ApiError",
    "as_dict",
    "as_list",
    "embed_summary",
    "parse_json_object",
    "poses_as_staff",
    "validate_buttons",
    "validate_content",
    "validate_embed",
    "validate_numeric_id",
    "validate_profile_patch",
]


class ApiError(Exception):
    """An upstream-style error: ``cause`` is the stable ``anarchy:error``."""

    def __init__(
        self,
        cause: str,
        *,
        field: str | None = None,
        message: str | None = None,
        headers: dict[str, str] | None = None,
    ) -> None:
        super().__init__(cause)
        self.cause = cause
        self.field = field
        self.message = message
        self.headers = headers or {}


def as_dict(value: Any) -> dict[str, Any] | None:
    """``value`` as a typed JSON object, or ``None`` if it is not one."""
    return cast("dict[str, Any]", value) if isinstance(value, dict) else None


def as_list(value: Any) -> list[Any] | None:
    """``value`` as a typed JSON array, or ``None`` if it is not one."""
    # redundant for mypy (it already infers list[Any]) but needed by pyright's strict mode
    return cast("list[Any]", value) if isinstance(value, list) else None  # type: ignore[redundant-cast]


# --------------------------------------------------------------------------- ids and JSON
def validate_numeric_id(value: str, field: str) -> str:
    if not spec.NUMERIC_ID_RE.match(value):
        raise ApiError("invalid_request", field=field)
    return value


def parse_json_object(body: bytes, content_type: str | None) -> JsonDict:
    """Parse a JSON request body that must be an object."""
    if len(body) > spec.REQUEST_MAX_BYTES:
        raise ApiError("payload_too_large", message="Payload too large")
    if content_type is None or "json" not in content_type.lower():
        raise ApiError("invalid_request", field="header.content-type")
    try:
        parsed = json.loads(body.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as exc:
        raise ApiError("invalid_request", field="body") from exc
    obj = as_dict(parsed)
    if obj is None:
        raise ApiError("invalid_request", field="body")
    return obj


# --------------------------------------------------------------------------- "poses as staff"
# heuristics
_STAFF_RE = re.compile(
    r"\b(staff|team\s+anarchy|anarchy\s+team|anarchy\s+staff|equipo\s+anarchy)\b", re.IGNORECASE
)


def poses_as_staff(text: str) -> bool:
    """Heuristic for "poses as staff or the Team" (the real rule is server-side and richer)."""
    return _STAFF_RE.search(text) is not None


# --------------------------------------------------------------------------- messages
def validate_content(value: Any, field: str = "body.content") -> str:
    if not isinstance(value, str):
        raise ApiError("invalid_request", field=field)
    if not value.strip():
        raise ApiError("invalid_content")
    if len(value) > spec.MESSAGE_MAX:
        raise ApiError("message_too_long")
    return value


def validate_buttons(value: Any) -> list[dict[str, str]]:
    items = as_list(value)
    if items is None:
        raise ApiError("invalid_request", field="body.buttons")
    if len(items) > spec.BUTTONS_MAX:
        raise ApiError("invalid_buttons")
    seen: set[str] = set()
    out: list[dict[str, str]] = []
    for i, item in enumerate(items):
        raw = as_dict(item)
        if raw is None:
            raise ApiError("invalid_request", field=f"body.buttons.{i}")
        bid, label = raw.get("id"), raw.get("label")
        if not isinstance(bid, str):
            raise ApiError("invalid_request", field=f"body.buttons.{i}.id")
        if not isinstance(label, str):
            raise ApiError("invalid_request", field=f"body.buttons.{i}.label")
        label = label.strip()
        if (
            not spec.BUTTON_ID_RE.match(bid)
            or not 1 <= len(label) <= spec.BUTTON_LABEL_MAX
            or bid in seen
        ):
            raise ApiError("invalid_buttons")
        seen.add(bid)
        out.append({"id": bid, "label": label})
    return out


def _text(value: Any, field: str, limit: int, *, cause: str = "invalid_embed") -> str:
    if not isinstance(value, str):
        raise ApiError("invalid_request", field=field)
    cleaned = value.strip()
    if len(cleaned) > limit:
        raise ApiError(cause)
    return cleaned


def validate_embed(value: Any, is_media_url: Callable[[str], bool]) -> JsonDict:
    """Validate and normalise an ``embed`` (the stored shape: ``image`` becomes ``{"url":
    ...}``)."""
    data = as_dict(value)
    if data is None:
        raise ApiError("invalid_request", field="body.embed")
    value = data
    out: JsonDict = {}
    base = "body.embed"

    title = _text(value["title"], f"{base}.title", spec.EMBED_TITLE_MAX) if "title" in value else ""
    if title:
        if poses_as_staff(title):
            raise ApiError("invalid_embed")
        out["title"] = title
    if "description" in value:
        description = _text(value["description"], f"{base}.description", spec.EMBED_DESCRIPTION_MAX)
        if description:
            out["description"] = description
    if "url" in value:
        url = _text(value["url"], f"{base}.url", spec.EMBED_URL_MAX)
        parts = urlsplit(url)
        if parts.scheme != "https" or not parts.netloc or re.search(r"\s", url):
            raise ApiError("invalid_embed")
        out["url"] = url
    if "color" in value:
        color = value["color"]
        if not isinstance(color, str):
            raise ApiError("invalid_request", field=f"{base}.color")
        if not spec.COLOR_RGB_RE.match(color):
            raise ApiError("invalid_embed")
        out["color"] = color
    if "author" in value:
        author = as_dict(value["author"])
        if author is None or not isinstance(author.get("name"), str):
            raise ApiError("invalid_request", field=f"{base}.author.name")
        name = _text(author["name"], f"{base}.author.name", spec.EMBED_AUTHOR_MAX)
        if poses_as_staff(name):
            raise ApiError("invalid_embed")
        if name:
            out["author"] = {"name": name}
    if "footer" in value:
        footer = as_dict(value["footer"])
        if footer is None or not isinstance(footer.get("text"), str):
            raise ApiError("invalid_request", field=f"{base}.footer.text")
        text = _text(footer["text"], f"{base}.footer.text", spec.EMBED_FOOTER_MAX)
        if poses_as_staff(text):
            raise ApiError("invalid_embed")
        if text:
            out["footer"] = {"text": text}
    if "fields" in value:
        fields = as_list(value["fields"])
        if fields is None:
            raise ApiError("invalid_request", field=f"{base}.fields")
        if len(fields) > spec.EMBED_FIELDS_MAX:
            raise ApiError("invalid_embed")
        norm_fields: list[JsonDict] = []
        for i, entry in enumerate(fields):
            f = as_dict(entry)
            if f is None:
                raise ApiError("invalid_request", field=f"{base}.fields.{i}")
            fname = _text(f.get("name"), f"{base}.fields.{i}.name", spec.EMBED_FIELD_NAME_MAX)
            fvalue = _text(f.get("value"), f"{base}.fields.{i}.value", spec.EMBED_FIELD_VALUE_MAX)
            if not fname or not fvalue:
                raise ApiError("invalid_embed")
            item: JsonDict = {"name": fname, "value": fvalue}
            if "inline" in f:
                if not isinstance(f["inline"], bool):
                    raise ApiError("invalid_request", field=f"{base}.fields.{i}.inline")
                item["inline"] = f["inline"]
            norm_fields.append(item)
        if norm_fields:
            out["fields"] = norm_fields
    if "image" in value:
        image = value["image"]
        if not isinstance(image, str):
            raise ApiError("invalid_request", field=f"{base}.image")
        if not is_media_url(image):
            raise ApiError("invalid_image")
        out["image"] = {"url": image}

    if not any(k in out for k in ("title", "description", "fields", "image")):
        raise ApiError("invalid_embed")
    return out


def embed_summary(embed: JsonDict, text: str | None) -> str:
    """The text fallback the server stores in ``content`` for apps that cannot draw a card."""
    lines: list[str] = []
    if "author" in embed:
        lines.append(embed["author"]["name"])
    if "title" in embed:
        lines.append(f"「{embed['title']}」")
    if "description" in embed:
        lines.append(embed["description"])
    lines.extend(f"{f['name']}: {f['value']}" for f in embed.get("fields", []))
    if "footer" in embed:
        lines.append(embed["footer"]["text"])
    if "url" in embed:
        lines.append(embed["url"])
    if "image" in embed:
        lines.append(embed["image"]["url"])
    summary = "\n".join(lines)
    combined = f"{text}\n\n{summary}" if text else summary
    return combined[: spec.MESSAGE_MAX]


# --------------------------------------------------------------------------- profile
_ANIMATION_TOKENS = {"none", "slow", "blur"}
_TAG_RE = re.compile(r"\[[^\]]*\]")
_CONTROL_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")


def _first_text_line(bio: str) -> str | None:
    for line in bio.splitlines():
        stripped = _TAG_RE.sub("", line).strip()
        if any(ch.isalnum() for ch in stripped):
            return stripped
    return None


def validate_profile_patch(body: JsonDict, current_gallery: list[GalleryImage]) -> JsonDict:
    """Validate a ``PATCH /me`` body; returns only the attributes to change (python names)."""
    changes: JsonDict = {}
    if "name" in body:
        name = body["name"]
        if not isinstance(name, str):
            raise ApiError("invalid_request", field="body.name")
        name = name.strip()
        if not 1 <= len(name) <= spec.BOT_NAME_MAX or poses_as_staff(name):
            raise ApiError("invalid_name")
        changes["name"] = name
    if "status" in body:
        status = body["status"]
        if status is not None and not isinstance(status, str):
            raise ApiError("invalid_request", field="body.status")
        if isinstance(status, str):
            status = status.strip()
            if len(status) > spec.STATUS_MAX:
                raise ApiError("invalid_status")
        changes["status_text"] = status or None
    if "commandPrefix" in body:
        prefix = body["commandPrefix"]
        if not isinstance(prefix, str):
            raise ApiError("invalid_request", field="body.commandPrefix")
        if not 1 <= len(prefix) <= spec.PREFIX_MAX or any(
            c not in spec.ALLOWED_PREFIX_SYMBOLS for c in prefix
        ):
            raise ApiError("invalid_prefix")
        changes["command_prefix"] = prefix
    if "bio" in body:
        bio = body["bio"]
        if bio is not None and not isinstance(bio, str):
            raise ApiError("invalid_request", field="body.bio")
        if isinstance(bio, str):
            if _CONTROL_RE.search(bio):
                raise ApiError("invalid_bio")
            first = _first_text_line(bio)
            if first is not None and poses_as_staff(first):
                raise ApiError("invalid_bio")
            bio = bio[: spec.BIO_MAX]
        changes["bio"] = bio if bio and bio.strip() else None
    if "backgroundColor" in body:
        color = body["backgroundColor"]
        if color is not None and not (isinstance(color, str) and spec.COLOR_RGBA_RE.match(color)):
            raise ApiError("invalid_style")
        changes["background_color"] = color
    if "accentColor" in body:
        color = body["accentColor"]
        if color is not None and not (isinstance(color, str) and spec.COLOR_RGB_RE.match(color)):
            raise ApiError("invalid_style")
        changes["accent_color"] = color
    if "coverAnimation" in body:
        anim = body["coverAnimation"]
        if anim is not None:
            if not isinstance(anim, str):
                raise ApiError("invalid_style")
            tokens = [t.strip() for t in anim.split(",")]
            if (
                not tokens
                or any(t not in _ANIMATION_TOKENS for t in tokens)
                or len(set(tokens)) != len(tokens)
                or ("none" in tokens and len(tokens) > 1)
            ):
                raise ApiError("invalid_style")
        changes["cover_animation"] = anim
    if "cover" in body:
        if body["cover"] is not None:
            raise ApiError("invalid_request", field="body.cover")
        changes["cover"] = None
    if "gallery" in body:
        changes["gallery"] = _validate_gallery(body["gallery"], current_gallery)
    return changes


def _validate_gallery(value: Any, current: list[GalleryImage]) -> list[GalleryImage]:
    items = as_list(value)
    if items is None:
        raise ApiError("invalid_request", field="body.gallery")
    if len(items) > spec.GALLERY_MAX:
        raise ApiError("invalid_gallery")
    by_ref = {g.ref_id: g for g in current}
    seen: set[str] = set()
    out: list[GalleryImage] = []
    for i, item in enumerate(items):
        raw = as_dict(item)
        if raw is None or not isinstance(raw.get("refId"), str):
            raise ApiError("invalid_request", field=f"body.gallery.{i}.refId")
        ref: str = raw["refId"]
        if ref in seen or ref not in by_ref:
            raise ApiError("invalid_gallery")
        seen.add(ref)
        old = by_ref[ref]
        caption = old.caption
        if "caption" in raw:
            cap = raw["caption"]
            if cap is not None and not isinstance(cap, str):
                raise ApiError("invalid_request", field=f"body.gallery.{i}.caption")
            if isinstance(cap, str):
                cap = cap.strip()
                if len(cap) > spec.CAPTION_MAX or poses_as_staff(cap):
                    raise ApiError("invalid_gallery")
            caption = cap or None
        out.append(GalleryImage(url=old.url, ref_id=ref, caption=caption))
    return out
