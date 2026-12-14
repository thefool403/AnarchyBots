"""The bot profile: ``PATCH /me``, ``PUT /me/icon``, ``PUT /me/cover``, ``POST /me/gallery``.

Omitted vs null
---------------

Upstream: *"What you do not send does not change; null clears a color or the animation."* Request
models therefore use :data:`AnarchyBots.utils.sentinel.UNSET` (omit the key) versus ``None`` (send
JSON ``null``). The default of every :class:`ProfileUpdate` field is ``UNSET``;
``ProfileUpdate()`` serialises to ``{}``, which upstream treats as "read the profile without
changing anything" (it still counts toward ``bot-profile``).
"""

from __future__ import annotations

# ruff: noqa: TC001
# (pydantic resolves field annotations at runtime, so these imports must stay at module level.)
from collections.abc import Mapping, Sequence
from typing import Annotated, Any, cast

from pydantic_core import PydanticCustomError

from AnarchyBots.constants import (
    ALLOWED_PREFIX_SYMBOLS,
    COLOR_RRGGBB_RE,
    COLOR_RRGGBBAA_RE,
    COVER_ANIMATION_FLAGS,
    Limits,
)
from AnarchyBots.exceptions import ValidationError
from AnarchyBots.models._base import RequestModel, ResponseModel
from AnarchyBots.models._types import omittable, require_str
from AnarchyBots.models.bot import BotInfo
from AnarchyBots.utils.sentinel import UNSET, _Unset  # pyright: ignore[reportPrivateUsage]

__all__ = [
    "GalleryAdded",
    "GalleryEntry",
    "GalleryItem",
    "Profile",
    "ProfileResult",
    "ProfileUpdate",
    "normalize_cover_animation",
]


# --------------------------------------------------------------------------- responses
class GalleryItem(ResponseModel):
    """One gallery image: ``url``, the server-assigned ``ref_id`` (used as ``[IMG=refId]`` in the
    bio), caption.
    """

    url: str
    ref_id: str
    caption: str | None = None


class GalleryAdded(ResponseModel):
    """``added`` of ``POST /me/gallery``."""

    url: str
    ref_id: str


class Profile(ResponseModel):
    """The saved profile (``bio`` is *without* the ``🤖 BOT`` line the public profile always
    prepends).
    """

    bio: str | None = None
    cover: str | None = None
    background_color: str | None = None
    accent_color: str | None = None
    cover_animation: str | None = None
    gallery: tuple[GalleryItem, ...] = ()

    def gallery_ref_ids(self) -> tuple[str, ...]:
        return tuple(item.ref_id for item in self.gallery)


class ProfileResult(ResponseModel):
    """Answer of every profile write: ``bot`` and ``profile`` (+ ``added`` for
    ``POST /me/gallery``).
    """

    bot: BotInfo
    profile: Profile
    added: GalleryAdded | None = None


# --------------------------------------------------------------------------- field checks
def _text(max_len: int, *, min_len: int = 1, nullable: bool = False) -> Any:
    def check(value: Any) -> Any:
        if value is None and nullable:
            return None
        text = require_str(value)
        if len(text) < min_len:
            raise PydanticCustomError(
                "string_too_short",
                "String should have at least {min_length} character(s)",
                {"min_length": min_len},
            )
        if len(text) > max_len:
            raise PydanticCustomError(
                "string_too_long",
                "String should have at most {max_length} characters",
                {"max_length": max_len},
            )
        return text

    return check


def _prefix(value: Any) -> str:
    text = require_str(value)
    if not 1 <= len(text) <= Limits.PREFIX_MAX:
        raise PydanticCustomError(
            "prefix_length",
            "Command prefix must be 1-{max_length} symbols",
            {"max_length": Limits.PREFIX_MAX},
        )
    bad = sorted({c for c in text if c not in ALLOWED_PREFIX_SYMBOLS})
    if bad:
        raise PydanticCustomError(
            "prefix_symbols",
            "Command prefix may only use these symbols: {allowed}",
            {"allowed": " ".join(ALLOWED_PREFIX_SYMBOLS)},
        )
    return text


def _color(*, alpha: bool) -> Any:
    def check(value: Any) -> Any:
        if value is None:
            return None
        text = require_str(value)
        ok = COLOR_RRGGBB_RE.fullmatch(text) or (alpha and COLOR_RRGGBBAA_RE.fullmatch(text))
        if not ok:
            raise PydanticCustomError(
                "color_format",
                "Color must be {fmt}",
                {"fmt": "#RRGGBB or #RRGGBBAA" if alpha else "#RRGGBB"},
            )
        return text

    return check


def normalize_cover_animation(value: str | Sequence[str] | None) -> str | None:
    """Return the wire form (``"none"``, ``"slow"``, ``"slow,blur"`` ...) or ``None`` (clears the
    animation).

    Accepts a comma-separated string or a sequence of flags. Flags come from ``none | slow | blur``
    ("``none`` or ``slow``, and ``blur``"); duplicates and ``none`` combined with ``slow`` are
    rejected.
    """
    if value is None:
        return None
    flags = value.split(",") if isinstance(value, str) else list(value)
    flags = [f.strip() for f in flags]
    if not flags or any(f not in COVER_ANIMATION_FLAGS for f in flags):
        raise PydanticCustomError(
            "cover_animation",
            "cover_animation flags must come from: {allowed} (comma separated, e.g. 'slow,blur')",
            {"allowed": ", ".join(COVER_ANIMATION_FLAGS)},
        )
    if len(set(flags)) != len(flags) or ("none" in flags and "slow" in flags):
        raise PydanticCustomError(
            "cover_animation", "cover_animation has duplicate or contradictory flags"
        )
    return ",".join(flags)


def _cover_animation(value: Any) -> Any:
    if (
        value is None
        or isinstance(value, str)
        or (isinstance(value, Sequence) and not isinstance(value, bytes))
    ):
        return normalize_cover_animation(cast("str | Sequence[str] | None", value))
    raise PydanticCustomError(
        "cover_animation", "cover_animation must be a string or a list of flags"
    )


def _cover_null_only(value: Any) -> None:
    if value is not None:
        raise PydanticCustomError(
            "cover_null_only",
            "cover can only be set to None here (removes the cover); upload one with PUT /me/cover",
        )


def _caption(value: Any) -> Any:
    return _text(Limits.CAPTION_MAX, min_len=0, nullable=True)(value)


# --------------------------------------------------------------------------- request models
class GalleryEntry(RequestModel):
    """One entry of the ``gallery`` list of ``PATCH /me``: a ``ref_id`` already in the gallery plus
    an optional caption.

    ``caption=UNSET`` (default) leaves the old caption, ``caption=None`` removes it, a string
    replaces it (<= 200).
    """

    ref_id: Annotated[str, omittable(_text(256))]
    caption: Annotated[str | _Unset | None, omittable(_caption)] = UNSET

    def to_wire(self) -> dict[str, Any]:
        wire: dict[str, Any] = {"refId": self.ref_id}
        if self.caption is not UNSET:
            wire["caption"] = self.caption
        return wire


def _gallery_entry(index: int, item: Any) -> GalleryEntry:
    if isinstance(item, GalleryEntry):
        return item
    try:
        if isinstance(item, Mapping):
            return GalleryEntry.model_validate(dict(cast("Mapping[str, Any]", item)))
        if isinstance(item, str):
            return GalleryEntry(ref_id=item)
    except ValidationError as exc:
        inner = exc.field
        text = exc.message.removeprefix(f"{inner}: ") if inner else exc.message
        raise ValidationError(
            text, field=f"{index}.{inner}" if inner else str(index), limit=exc.limit
        ) from None
    raise ValidationError("must be a GalleryEntry, a mapping or a ref id", field=str(index))


def _gallery(value: Any) -> Any:
    if isinstance(value, (str, bytes, Mapping)) or not isinstance(value, Sequence):
        raise PydanticCustomError("gallery_type", "gallery must be a list of entries")
    seq: Sequence[Any] = value  # pyright: ignore[reportUnknownVariableType]
    entries = [_gallery_entry(i, item) for i, item in enumerate(seq)]
    if len(entries) > Limits.GALLERY_MAX:
        raise PydanticCustomError(
            "too_long",
            "The gallery has at most {max_length} images",
            {"max_length": Limits.GALLERY_MAX},
        )
    ids = [e.ref_id for e in entries]
    if len(set(ids)) != len(ids):
        raise PydanticCustomError("gallery_duplicate", "Name each refId only once in the gallery")
    return tuple(entries)


class ProfileUpdate(RequestModel):
    """Body of ``PATCH /me``.

    Every field defaults to ``UNSET`` (= not sent = unchanged); ``None`` sends ``null``.

    * ``name``: 1-32 characters (the server rejects names posing as staff).
    * ``status``: seat status of at most 40 characters; ``None`` clears it.
    * ``command_prefix``: 1-3 of ``! $ % & * + - = ~ > ;``.
    * ``bio``: at most 10000 characters of rich text (``[B]``, ``[IMG=refId]``...); ``None`` empties
      it.
    * ``background_color``: ``#RRGGBB`` or ``#RRGGBBAA``; ``None`` clears it.
    * ``accent_color``: ``#RRGGBB``; ``None`` clears it.
    * ``cover_animation``: ``none`` / ``slow`` plus ``blur``, as ``"slow,blur"`` or
      ``("slow", "blur")``; ``None`` clears it.
    * ``cover``: only ``None`` (removes the cover); upload one with ``PUT /me/cover``.
    * ``gallery``: the new order by ``refId`` (at most 50, each once); images not named are removed.
    """

    name: Annotated[str | _Unset, omittable(_text(Limits.BOT_NAME_MAX))] = UNSET
    status: Annotated[str | _Unset | None, omittable(_text(Limits.STATUS_MAX, nullable=True))] = (
        UNSET
    )
    command_prefix: Annotated[str | _Unset, omittable(_prefix)] = UNSET
    bio: Annotated[
        str | _Unset | None, omittable(_text(Limits.BIO_MAX, min_len=0, nullable=True))
    ] = UNSET
    background_color: Annotated[str | _Unset | None, omittable(_color(alpha=True))] = UNSET
    accent_color: Annotated[str | _Unset | None, omittable(_color(alpha=False))] = UNSET
    cover_animation: Annotated[str | _Unset | None, omittable(_cover_animation)] = UNSET
    cover: Annotated[_Unset | None, omittable(_cover_null_only)] = UNSET
    gallery: Annotated[tuple[GalleryEntry, ...] | _Unset, omittable(_gallery)] = UNSET

    def to_wire(self) -> dict[str, Any]:
        """JSON body: ``UNSET`` keys are omitted, ``None`` is sent as ``null``; ``{}`` reads."""
        wire: dict[str, Any] = {}
        for attr, key in (
            ("name", "name"),
            ("status", "status"),
            ("command_prefix", "commandPrefix"),
            ("bio", "bio"),
            ("background_color", "backgroundColor"),
            ("accent_color", "accentColor"),
            ("cover_animation", "coverAnimation"),
            ("cover", "cover"),
        ):
            value = getattr(self, attr)
            if value is not UNSET:
                wire[key] = value
        if self.gallery is not UNSET:
            wire["gallery"] = [entry.to_wire() for entry in self.gallery]  # type: ignore[union-attr]
        return wire
