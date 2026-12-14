"""Automatic help: ``!help`` (index) and ``!help <command>`` (details).

The framework only lists commands the asker is **allowed** to run (permission checks fail closed, so a
command whose policy errors is hidden rather than leaked) and skips ``hidden=True`` commands in the
index. Output is always clipped to the upstream 2000-character message limit.

Formatters are plain objects with three methods, so an application can supply its own (localised text,
branding). :class:`TextHelpFormatter` is the default; :class:`EmbedHelpFormatter` renders a card with the
SDK's validated :class:`~AnarchyBots.models.Embed` builder (apps that cannot draw cards show the text
summary the server generates).
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Final, Protocol, runtime_checkable

from AnarchyBots.constants import Limits

if TYPE_CHECKING:
    from collections.abc import Sequence

    from AnarchyBots.models import Embed

__all__ = [
    "EmbedHelpFormatter",
    "HelpEntry",
    "HelpFormatter",
    "HelpMessage",
    "TextHelpFormatter",
    "clip",
]

_ELLIPSIS: Final = "…"


def clip(text: str, limit: int = Limits.MESSAGE_MAX_CHARS) -> str:
    """Clip ``text`` to ``limit`` characters (ending with an ellipsis if it was cut)."""
    if len(text) <= limit:
        return text
    return text[: max(0, limit - 1)].rstrip() + _ELLIPSIS


@dataclass(frozen=True, slots=True)
class HelpEntry:
    """What a formatter needs to know about one command."""

    name: str
    usage: str
    description: str = ""
    aliases: tuple[str, ...] = ()
    subcommands: tuple[str, ...] = ()
    cooldown: str | None = None


@dataclass(frozen=True, slots=True)
class HelpMessage:
    """A ready-to-send help message: ``content`` and/or an ``embed``."""

    content: str | None = None
    embed: Embed | None = None


@runtime_checkable
class HelpFormatter(Protocol):
    """Turns :class:`HelpEntry` objects into messages."""

    def format_index(self, entries: Sequence[HelpEntry], *, prefix: str) -> HelpMessage: ...

    def format_command(self, entry: HelpEntry, *, prefix: str) -> HelpMessage: ...

    def format_not_found(self, name: str, *, prefix: str) -> HelpMessage: ...


class TextHelpFormatter:
    """Plain-text help (works in every app)."""

    def __init__(self, *, title: str = "Commands") -> None:
        self.title = title

    def format_index(self, entries: Sequence[HelpEntry], *, prefix: str) -> HelpMessage:
        if not entries:
            return HelpMessage(content="There are no commands you can use here.")
        lines = [f"{self.title}:"]
        for entry in entries:
            suffix = f" - {entry.description}" if entry.description else ""
            lines.append(f"{prefix}{entry.name}{suffix}")
        lines.append(f"Type {prefix}help <command> for details.")
        return HelpMessage(content=clip("\n".join(lines)))

    def format_command(self, entry: HelpEntry, *, prefix: str) -> HelpMessage:
        lines = [entry.usage]
        if entry.description:
            lines.append(entry.description)
        if entry.aliases:
            lines.append("Aliases: " + ", ".join(f"{prefix}{a}" for a in entry.aliases))
        if entry.subcommands:
            lines.append("Subcommands: " + ", ".join(entry.subcommands))
        if entry.cooldown:
            lines.append(f"Cooldown: {entry.cooldown}")
        return HelpMessage(content=clip("\n".join(lines)))

    def format_not_found(self, name: str, *, prefix: str) -> HelpMessage:
        return HelpMessage(content=f"No command with that name. Type {prefix}help for the list.")


class EmbedHelpFormatter:
    """Help rendered as a card (title, description, fields) with a text fallback in ``content``.

    Args:
        title: Card title for the index.
        color: Optional ``#RRGGBB`` accent bar.
        footer: Optional footer text (<= 200 characters).
    """

    def __init__(
        self, *, title: str = "Commands", color: str | None = None, footer: str | None = None
    ) -> None:
        self.title = title
        self.color = color
        self.footer = footer
        self._text = TextHelpFormatter(title=title)

    def _finish(self, embed: Embed, footer: str | None) -> Embed:
        text = footer if footer is not None else self.footer
        if text:
            embed = embed.set_footer(clip(text, Limits.EMBED_FOOTER_MAX))
        if self.color:
            embed = embed.set_color(self.color)
        return embed

    def format_index(self, entries: Sequence[HelpEntry], *, prefix: str) -> HelpMessage:
        from AnarchyBots.models import Embed

        if not entries:
            return self._text.format_index(entries, prefix=prefix)
        lines: list[str] = []
        for entry in entries:
            suffix = f" - {entry.description}" if entry.description else ""
            lines.append(f"{prefix}{entry.name}{suffix}")
        embed = Embed(title=clip(self.title, Limits.EMBED_TITLE_MAX)).set_description(
            clip("\n".join(lines), Limits.EMBED_DESCRIPTION_MAX)
        )
        return HelpMessage(embed=self._finish(embed, f"{prefix}help <command> for details"))

    def format_command(self, entry: HelpEntry, *, prefix: str) -> HelpMessage:
        from AnarchyBots.models import Embed

        embed = Embed(title=clip(f"{prefix}{entry.name}", Limits.EMBED_TITLE_MAX))
        if entry.description:
            embed = embed.set_description(clip(entry.description, Limits.EMBED_DESCRIPTION_MAX))
        embed = embed.add_field("Usage", clip(entry.usage, Limits.EMBED_FIELD_VALUE_MAX))
        if entry.aliases:
            embed = embed.add_field(
                "Aliases",
                clip(
                    ", ".join(f"{prefix}{a}" for a in entry.aliases), Limits.EMBED_FIELD_VALUE_MAX
                ),
            )
        if entry.subcommands:
            embed = embed.add_field(
                "Subcommands", clip(", ".join(entry.subcommands), Limits.EMBED_FIELD_VALUE_MAX)
            )
        if entry.cooldown:
            embed = embed.add_field("Cooldown", clip(entry.cooldown, Limits.EMBED_FIELD_VALUE_MAX))
        return HelpMessage(embed=self._finish(embed, None))

    def format_not_found(self, name: str, *, prefix: str) -> HelpMessage:
        return self._text.format_not_found(name, prefix=prefix)


def describe_cooldown(cooldown: Any) -> str:
    """``"1 per 5s (per user)"``."""
    per = f"{cooldown.per:g}s"
    return f"{cooldown.rate} per {per} (per {cooldown.scope})"
