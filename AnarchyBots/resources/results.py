"""Result types that belong to the REST layer (everything else lives in :mod:`AnarchyBots.models`)."""

from __future__ import annotations

from dataclasses import dataclass

# (pydantic resolves field annotations at runtime, so these imports must stay at module level.)
from pydantic import Field

from AnarchyBots.models.message import Message

__all__ = ["EditResult", "SentMessage"]


class SentMessage(Message):
    """The message returned by ``POST /threads/:threadId/messages``.

    A :class:`~AnarchyBots.models.Message` plus two client-side facts that are *not* part of the wire
    object (they are excluded from ``to_wire()`` / ``model_dump()``):

    Attributes:
        replayed: ``True`` when the server answered ``Idempotent-Replayed: true``: it recognised the
            ``Idempotency-Key`` and returned the **first** message instead of posting a new one.
        idempotency_key: The key that was sent with this logical send (generated once per send, or the
            one the caller supplied). Reuse it to retry the *same* send within 10 minutes.
    """

    replayed: bool = Field(default=False, exclude=True)
    idempotency_key: str | None = Field(default=None, exclude=True)


@dataclass(frozen=True, slots=True)
class EditResult:
    """Outcome of :meth:`messages.edit_text_or_remove_buttons <AnarchyBots.resources.messages.AsyncMessages>`.

    Attributes:
        message: The stored message as returned by the last successful ``PATCH``.
        text_edited: The text was changed.
        edit_window_closed: Upstream refused the text edit (``edit_window_closed``: text is only
            editable for 15 minutes). If ``remove_buttons`` was requested the buttons *were* removed
            anyway (that always works); send a **new** message if you need to show new text.
        buttons_removed: A button removal was requested and applied.
    """

    message: Message
    text_edited: bool
    edit_window_closed: bool
    buttons_removed: bool
