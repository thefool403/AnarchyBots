"""Rich embeds (``embed`` of ``POST /threads/:threadId/messages``, added 2026-11-29).

Upstream rules: everything is optional but the embed needs at least a ``title``, a ``description``,
a field or an ``image``. ``title`` <= 256, ``description`` <= 2000, ``url`` ``https`` only and <=
512, ``color`` ``#RRGGBB``, ``author.name`` <= 100, ``footer.text`` <= 200, ``fields`` <= 10
(``name`` <= 100, ``value`` <= 500, optional ``inline``), ``image`` = a ``media.url`` returned by
``POST /media`` (never an arbitrary URL).

Two wire shapes exist and are modelled explicitly:

* **request** (what you send): ``"image": "<url>"`` — :meth:`Embed.to_wire`;
* **stored** (what you read back in ``extensions.bot.embed``): ``"image": {"url": "<url>"}`` —
  :meth:`Embed.to_stored_wire`. Parsing accepts both.

Lengths are counted in Unicode code points (``len(str)``). Upstream only says "characters"; if it
counts UTF-16 code units, text with astral characters (many emoji) may be rejected server-side as
``invalid_embed`` even though it passes the local check (see ``docs/known-limitations.md``).
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Annotated, Any, Self, cast

from pydantic import AfterValidator, BeforeValidator, ValidationInfo, model_validator
from pydantic_core import PydanticCustomError

from AnarchyBots.constants import COLOR_RRGGBB_RE, Limits
from AnarchyBots.exceptions import ValidationError
from AnarchyBots.models._base import BuilderModel
from AnarchyBots.models._types import HttpsUrl, bounded, is_lenient, media_url_validator

__all__ = ["Embed", "EmbedAuthor", "EmbedField", "EmbedFooter", "image_in"]


# --------------------------------------------------------------------------- field types
def _color_in(value: Any) -> Any:
    """Accept ``0x5865F2`` as a convenience and render it ``#5865F2``."""
    if isinstance(value, bool):
        raise PydanticCustomError("color_type", "Color must be a '#RRGGBB' string")
    if isinstance(value, int):
        if not 0 <= value <= 0xFFFFFF:
            raise PydanticCustomError(
                "color_range", "Color integer must be between 0x000000 and 0xFFFFFF"
            )
        return f"#{value:06X}"
    return value


def _check_color(value: str, info: ValidationInfo) -> str:
    if not is_lenient(info) and COLOR_RRGGBB_RE.fullmatch(value) is None:
        raise PydanticCustomError("color_format", "Color must be '#RRGGBB'")
    return value


def image_in(value: Any) -> Any:
    """Accept the stored shape ``{"url": "..."}`` (and any object with a ``url`` attribute, e.g.
    ``MediaUpload``).
    """
    if isinstance(value, Mapping):
        return cast("Mapping[str, Any]", value).get("url")
    url = getattr(value, "url", None)
    if isinstance(url, str) and not isinstance(value, str):
        return url
    return value


EmbedColor = Annotated[str, BeforeValidator(_color_in), AfterValidator(_check_color)]
EmbedImage = Annotated[str, BeforeValidator(image_in), media_url_validator]


class EmbedAuthor(BuilderModel):
    """``embed.author``: ``{"name": ...}`` (<= 100 characters)."""

    name: Annotated[str, bounded(Limits.EMBED_AUTHOR_MAX)]

    def to_wire(self) -> dict[str, Any]:
        return {"name": self.name}


class EmbedFooter(BuilderModel):
    """``embed.footer``: ``{"text": ...}`` (<= 200 characters)."""

    text: Annotated[str, bounded(Limits.EMBED_FOOTER_MAX)]

    def to_wire(self) -> dict[str, Any]:
        return {"text": self.text}


class EmbedField(BuilderModel):
    """One of up to 10 embed fields; ``inline=True`` places fields side by side."""

    name: Annotated[str, bounded(Limits.EMBED_FIELD_NAME_MAX)]
    value: Annotated[str, bounded(Limits.EMBED_FIELD_VALUE_MAX)]
    inline: bool = False

    def to_wire(self) -> dict[str, Any]:
        wire: dict[str, Any] = {"name": self.name, "value": self.value}
        if self.inline:
            wire["inline"] = True
        return wire


def _check_field_count(
    value: tuple[EmbedField, ...], info: ValidationInfo
) -> tuple[EmbedField, ...]:
    if not is_lenient(info) and len(value) > Limits.EMBED_FIELDS_MAX:
        raise PydanticCustomError(
            "too_long",
            "An embed has at most {max_length} fields",
            {"max_length": Limits.EMBED_FIELDS_MAX},
        )
    return value


class Embed(BuilderModel):
    """A rich card. Immutable: every ``set_*`` / ``add_*`` returns a *new* validated ``Embed``.

    >>> embed = (
    ...     Embed(title="Music player")
    ...     .set_description("Currently playing")
    ...     .add_field(name="Queue", value="3 tracks")
    ...     .set_footer("Anarchy Music Bot")
    ... )
    >>> embed.to_wire()["footer"]
    {'text': 'Anarchy Music Bot'}
    """

    title: Annotated[str, bounded(Limits.EMBED_TITLE_MAX)] | None = None
    description: Annotated[str, bounded(Limits.EMBED_DESCRIPTION_MAX)] | None = None
    url: HttpsUrl | None = None
    color: EmbedColor | None = None
    author: EmbedAuthor | None = None
    footer: EmbedFooter | None = None
    fields: Annotated[tuple[EmbedField, ...], AfterValidator(_check_field_count)] = ()
    image: EmbedImage | None = None

    @model_validator(mode="after")
    def _needs_content(self, info: ValidationInfo) -> Self:
        if is_lenient(info):
            return self
        if not (self.title or self.description or self.fields or self.image):
            raise PydanticCustomError(
                "embed_empty",
                "An embed needs at least one of: title, description, a field or an image",
            )
        return self

    # ------------------------------------------------------------------ builders (return new
    # objects)
    def set_title(self, title: str | None) -> Self:
        return self._evolve(title=title)

    def set_description(self, description: str | None) -> Self:
        return self._evolve(description=description)

    def set_url(self, url: str | None) -> Self:
        """Link opened when the title is tapped (``https`` only)."""
        return self._evolve(url=url)

    def set_color(self, color: str | int | None) -> Self:
        """``"#RRGGBB"`` or an ``0xRRGGBB`` integer."""
        return self._evolve(color=color)

    def set_author(self, name: str | None) -> Self:
        return self._evolve(author=None if name is None else EmbedAuthor(name=name))

    def set_footer(self, text: str | None) -> Self:
        return self._evolve(footer=None if text is None else EmbedFooter(text=text))

    def set_image(self, image: str | Any | None) -> Self:
        """Set the image to a ``media.url`` (or a ``MediaUpload``) obtained from ``POST /media``."""
        return self._evolve(image=image)

    def add_field(self, name: str, value: str, *, inline: bool = False) -> Self:
        return self._evolve(
            fields=(*self.fields, EmbedField(name=name, value=value, inline=inline))
        )

    def set_fields(self, fields: Sequence[EmbedField | Mapping[str, Any]]) -> Self:
        return self._evolve(fields=tuple(fields))

    def clear_fields(self) -> Self:
        return self._evolve(fields=())

    # ------------------------------------------------------------------ wire shapes
    def to_wire(self) -> dict[str, Any]:
        """The request shape (``image`` is a plain URL string). ``None``/empty parts are omitted."""
        wire: dict[str, Any] = {}
        if self.title is not None:
            wire["title"] = self.title
        if self.description is not None:
            wire["description"] = self.description
        if self.url is not None:
            wire["url"] = self.url
        if self.color is not None:
            wire["color"] = self.color
        if self.image is not None:
            wire["image"] = self.image
        if self.author is not None:
            wire["author"] = self.author.to_wire()
        if self.footer is not None:
            wire["footer"] = self.footer.to_wire()
        if self.fields:
            wire["fields"] = [f.to_wire() for f in self.fields]
        return wire

    def to_stored_wire(self) -> dict[str, Any]:
        """The shape found in ``extensions.bot.embed`` of a stored message (``image`` is
        ``{"url": ...}``).
        """
        wire = self.to_wire()
        if "image" in wire:
            wire["image"] = {"url": wire["image"]}
        return wire

    @classmethod
    def coerce(cls, value: Embed | Mapping[str, Any]) -> Self:
        """Accept an ``Embed`` or a mapping in either wire shape; always returns a *strictly*
        validated embed.
        """
        raw: Any = value
        if isinstance(raw, Embed):
            return cls.model_validate(raw.to_wire())
        if isinstance(raw, Mapping):
            return cls.model_validate(dict(cast("Mapping[str, Any]", raw)))
        raise ValidationError("Expected an Embed or a mapping", field="embed")
