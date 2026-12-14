"""``bot.messages``: send, read, edit and delete the bot's chat messages.

Upstream: https://api.anarchyapps.org/developers/bots#mensajes and ``#lectura``. Remember the platform rules:

* text is 1-2000 characters; at most 5 buttons (``id`` of letters/digits/``_``/``-`` up to 32, ``label`` up to 40);
* a **photo** goes alone (an embed with an image is how text + picture are combined);
* an **embed** needs at least a title, description, field or image;
* every send carries an ``Idempotency-Key`` (**one per logical send**, reused by every retry, honoured by the
  server for 10 minutes). Pass ``idempotency_key=`` to supply your own, e.g. derived from the business event
  that caused the message, so a retried *program* run cannot post twice either;
* only the bot's **own** messages can be edited (text within 15 minutes, buttons any time) or deleted.

``image`` / ``embed.image`` must be a URL returned by :meth:`media.upload <AnarchyBots.resources.media.AsyncMediaResource.upload>`
(or explicitly trusted with ``media.trust_url``): the SDK never forwards arbitrary external URLs.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from AnarchyBots.resources import _ops
from AnarchyBots.resources.base import AsyncResource, SyncResource
from AnarchyBots.utils.sentinel import UNSET, _Unset  # pyright: ignore[reportPrivateUsage]

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence

    from AnarchyBots.media import MediaSource
    from AnarchyBots.models import Button, ChatMessage, Embed, MediaUpload, Message
    from AnarchyBots.resources.results import EditResult, SentMessage

__all__ = ["AsyncMessagesResource", "MessagesResource"]


class AsyncMessagesResource(AsyncResource):
    """Asynchronous ``bot.messages``."""

    async def send(
        self,
        thread_id: str | int,
        content: str | None = None,
        *,
        buttons: Sequence[Button | Mapping[str, Any] | tuple[str, str]] | None = None,
        embed: Embed | Mapping[str, Any] | None = None,
        image: str | MediaUpload | None = None,
        reply_to: str | int | None = None,
        idempotency_key: str | None = None,
    ) -> SentMessage:
        """Send a text message, a photo (``image``, alone) or an embed (``embed``, + optional text/buttons).

        ``thread_id`` and ``reply_to`` are identifiers made of digits and are kept as strings (an ``int`` is
        accepted and converted). ``reply_to`` quotes a message; the full quote only comes back if the bot may
        read that message.

        Returns:
            The stored message. ``result.replayed`` is ``True`` if the server recognised the idempotency key
            and returned the first message instead of posting again.

        Raises:
            ValidationError: a documented limit is exceeded or the combination is invalid (nothing was sent).
            UntrustedMediaUrlError: ``image`` is not a URL this client obtained from ``media.upload``.
            NotInChatError: the bot is not in that chat.
            DeliveryUncertainError: the request may or may not have been applied; retry with the **same**
                ``idempotency_key`` (``exc.idempotency_key``) within 10 minutes.
        """
        return await self._run(
            _ops.send_message_flow(
                self._ctx,
                thread_id,
                content=content,
                buttons=buttons,
                embed=embed,
                image=image,
                reply_to=reply_to,
                idempotency_key=idempotency_key,
            )
        )

    async def reply(
        self,
        thread_id: str | int,
        message_id: str | int,
        content: str,
        *,
        buttons: Sequence[Button | Mapping[str, Any] | tuple[str, str]] | None = None,
        idempotency_key: str | None = None,
    ) -> SentMessage:
        """Send ``content`` quoting message ``message_id`` (a :meth:`send` with ``reply_to``)."""
        return await self.send(
            thread_id,
            content,
            buttons=buttons,
            reply_to=message_id,
            idempotency_key=idempotency_key,
        )

    async def send_photo(
        self,
        thread_id: str | int,
        source: MediaSource | MediaUpload,
        *,
        reply_to: str | int | None = None,
        idempotency_key: str | None = None,
    ) -> SentMessage:
        """Send a photo alone. ``source`` is image bytes, a path, a binary file, or a previous upload."""
        return await self._run(
            _ops.send_photo_flow(
                self._ctx,
                thread_id,
                source,
                reply_to=reply_to,
                idempotency_key=idempotency_key,
            )
        )

    async def send_embed(
        self,
        thread_id: str | int,
        embed: Embed | Mapping[str, Any],
        *,
        content: str | None = None,
        buttons: Sequence[Button | Mapping[str, Any] | tuple[str, str]] | None = None,
        reply_to: str | int | None = None,
        idempotency_key: str | None = None,
    ) -> SentMessage:
        """Send a rich card, optionally with text and buttons (embed-only messages are allowed)."""
        return await self.send(
            thread_id,
            content,
            buttons=buttons,
            embed=embed,
            reply_to=reply_to,
            idempotency_key=idempotency_key,
        )

    async def get(self, thread_id: str | int, message_id: str | int) -> ChatMessage:
        """Read one message: the bot's own, or what it could have received as an event (last 24 h).

        Anything else is ``MessageNotFoundError``. The SDK cannot read history or member lists.
        """
        return await self._run(_ops.one(_ops.get_message_op(self._ctx, thread_id, message_id)))

    async def edit(
        self,
        thread_id: str | int,
        message_id: str | int,
        *,
        content: str | _Unset = UNSET,
        remove_buttons: bool | Sequence[str] | _Unset = UNSET,
    ) -> Message:
        """Edit the text (plain text, within 15 minutes) and/or remove buttons (any time).

        ``remove_buttons=True`` removes all, a list removes those ids. Buttons can only be removed, never added
        or relabelled: send a new message for that. Photo/embed text is not editable (``NotEditableError``).
        """
        return await self._run(
            _ops.edit_message_flow(
                self._ctx, thread_id, message_id, content=content, remove_buttons=remove_buttons
            )
        )

    async def remove_buttons(
        self,
        thread_id: str | int,
        message_id: str | int,
        ids: Sequence[str] | None = None,
    ) -> Message:
        """Remove all buttons (``ids=None``) or only the listed ids; always allowed."""
        return await self.edit(
            thread_id, message_id, remove_buttons=True if ids is None else list(ids)
        )

    async def edit_text_or_remove_buttons(
        self,
        thread_id: str | int,
        message_id: str | int,
        content: str,
        *,
        remove_buttons: bool | Sequence[str] = True,
    ) -> EditResult:
        """Edit the text; if the 15-minute window is closed, still remove the buttons and say so.

        Check ``result.edit_window_closed`` and send a new message with the final text in that case.
        """
        return await self._run(
            _ops.edit_text_or_remove_buttons_flow(
                self._ctx, thread_id, message_id, content, remove_buttons=remove_buttons
            )
        )

    async def delete(
        self, thread_id: str | int, message_id: str | int, *, missing_ok: bool = False
    ) -> bool:
        """Delete one of the bot's own messages (any time). Returns ``True`` if it was deleted.

        With ``missing_ok=True`` a message that is already gone returns ``False`` instead of raising
        ``MessageNotFoundError`` (use it when a retry may follow a delete that did land). Deleting does not
        close the reports of the message; delete your own stored copy as well.
        """
        return await self._run(
            _ops.delete_message_flow(self._ctx, thread_id, message_id, missing_ok=missing_ok)
        )


class MessagesResource(SyncResource):
    """Synchronous ``bot.messages`` (same methods and semantics as :class:`AsyncMessagesResource`)."""

    def send(
        self,
        thread_id: str | int,
        content: str | None = None,
        *,
        buttons: Sequence[Button | Mapping[str, Any] | tuple[str, str]] | None = None,
        embed: Embed | Mapping[str, Any] | None = None,
        image: str | MediaUpload | None = None,
        reply_to: str | int | None = None,
        idempotency_key: str | None = None,
    ) -> SentMessage:
        """Send a text message, a photo (``image``, alone) or an embed. See the async twin for details."""
        return self._run(
            _ops.send_message_flow(
                self._ctx,
                thread_id,
                content=content,
                buttons=buttons,
                embed=embed,
                image=image,
                reply_to=reply_to,
                idempotency_key=idempotency_key,
            )
        )

    def reply(
        self,
        thread_id: str | int,
        message_id: str | int,
        content: str,
        *,
        buttons: Sequence[Button | Mapping[str, Any] | tuple[str, str]] | None = None,
        idempotency_key: str | None = None,
    ) -> SentMessage:
        """Send ``content`` quoting message ``message_id``."""
        return self.send(
            thread_id,
            content,
            buttons=buttons,
            reply_to=message_id,
            idempotency_key=idempotency_key,
        )

    def send_photo(
        self,
        thread_id: str | int,
        source: MediaSource | MediaUpload,
        *,
        reply_to: str | int | None = None,
        idempotency_key: str | None = None,
    ) -> SentMessage:
        """Send a photo alone."""
        return self._run(
            _ops.send_photo_flow(
                self._ctx,
                thread_id,
                source,
                reply_to=reply_to,
                idempotency_key=idempotency_key,
            )
        )

    def send_embed(
        self,
        thread_id: str | int,
        embed: Embed | Mapping[str, Any],
        *,
        content: str | None = None,
        buttons: Sequence[Button | Mapping[str, Any] | tuple[str, str]] | None = None,
        reply_to: str | int | None = None,
        idempotency_key: str | None = None,
    ) -> SentMessage:
        """Send a rich card, optionally with text and buttons."""
        return self.send(
            thread_id,
            content,
            buttons=buttons,
            embed=embed,
            reply_to=reply_to,
            idempotency_key=idempotency_key,
        )

    def get(self, thread_id: str | int, message_id: str | int) -> ChatMessage:
        """Read one message (the bot's own, or one it could have received as an event)."""
        return self._run(_ops.one(_ops.get_message_op(self._ctx, thread_id, message_id)))

    def edit(
        self,
        thread_id: str | int,
        message_id: str | int,
        *,
        content: str | _Unset = UNSET,
        remove_buttons: bool | Sequence[str] | _Unset = UNSET,
    ) -> Message:
        """Edit the text (within 15 minutes) and/or remove buttons (any time)."""
        return self._run(
            _ops.edit_message_flow(
                self._ctx, thread_id, message_id, content=content, remove_buttons=remove_buttons
            )
        )

    def remove_buttons(
        self,
        thread_id: str | int,
        message_id: str | int,
        ids: Sequence[str] | None = None,
    ) -> Message:
        """Remove all buttons (``ids=None``) or only the listed ids."""
        return self.edit(thread_id, message_id, remove_buttons=True if ids is None else list(ids))

    def edit_text_or_remove_buttons(
        self,
        thread_id: str | int,
        message_id: str | int,
        content: str,
        *,
        remove_buttons: bool | Sequence[str] = True,
    ) -> EditResult:
        """Edit the text; if the 15-minute window is closed, still remove the buttons and say so."""
        return self._run(
            _ops.edit_text_or_remove_buttons_flow(
                self._ctx, thread_id, message_id, content, remove_buttons=remove_buttons
            )
        )

    def delete(
        self, thread_id: str | int, message_id: str | int, *, missing_ok: bool = False
    ) -> bool:
        """Delete one of the bot's own messages; ``missing_ok`` turns "already gone" into ``False``."""
        return self._run(
            _ops.delete_message_flow(self._ctx, thread_id, message_id, missing_ok=missing_ok)
        )
