"""``bot.profile``: the bot's identity card (name, seat status, prefix, bio, colours, cover, gallery).

Upstream: https://api.anarchyapps.org/developers/bots#perfil - routes ``PATCH /me``, ``PUT /me/icon``,
``PUT /me/cover`` and ``POST /me/gallery``.

Omitted versus null (the SDK keeps the distinction):

* a parameter you do **not** pass keeps its default :data:`~AnarchyBots.utils.sentinel.UNSET` and the key is
  not sent: the server leaves that field unchanged;
* ``None`` is sent as JSON ``null``: it clears the status, bio, colours, animation or (``cover=None``) the
  cover.

Every write returns :class:`~AnarchyBots.models.ProfileResult` (``.bot`` and ``.profile``). ``GET /me`` does
**not** include the profile: :meth:`get` reads it with ``PATCH /me {}``, which counts toward ``bot-profile``.
The gallery helpers (:meth:`reorder_gallery`, :meth:`set_gallery_caption`, :meth:`remove_gallery_image`)
read the profile first and so spend **two** ``bot-profile`` charges; they are not atomic.
Image uploads share the stricter ``bot-icon`` rule (3 burst, 10 per hour).
"""

from __future__ import annotations

from typing import TYPE_CHECKING, cast

from AnarchyBots.models import ProfileUpdate
from AnarchyBots.resources import _ops
from AnarchyBots.resources.base import AsyncResource, SyncResource
from AnarchyBots.utils.sentinel import UNSET, _Unset  # pyright: ignore[reportPrivateUsage]

if TYPE_CHECKING:
    from collections.abc import Sequence

    from AnarchyBots.media import MediaSource
    from AnarchyBots.models import GalleryEntry, Profile, ProfileResult

__all__ = ["AsyncProfileResource", "ProfileResource"]


def _update(
    *,
    name: str | _Unset,
    status: str | _Unset | None,
    command_prefix: str | _Unset,
    bio: str | _Unset | None,
    background_color: str | _Unset | None,
    accent_color: str | _Unset | None,
    cover_animation: str | Sequence[str] | _Unset | None,
    cover: _Unset | None,
    gallery: Sequence[GalleryEntry | str | dict[str, object]] | _Unset,
) -> ProfileUpdate:
    return ProfileUpdate(
        name=name,
        status=status,
        command_prefix=command_prefix,
        bio=bio,
        background_color=background_color,
        accent_color=accent_color,
        cover_animation=cast("str | _Unset | None", cover_animation),
        cover=cover,
        gallery=gallery,  # type: ignore[arg-type]
    )


class AsyncProfileResource(AsyncResource):
    """Asynchronous ``bot.profile``. See the module docstring for the null/omitted rules."""

    async def get(self) -> Profile:
        """Read the saved profile (``PATCH /me`` with ``{}``; counts toward ``bot-profile``)."""
        return await self._run(_ops.profile_get_flow(self._ctx))

    async def update(
        self,
        *,
        name: str | _Unset = UNSET,
        status: str | _Unset | None = UNSET,
        command_prefix: str | _Unset = UNSET,
        bio: str | _Unset | None = UNSET,
        background_color: str | _Unset | None = UNSET,
        accent_color: str | _Unset | None = UNSET,
        cover_animation: str | Sequence[str] | _Unset | None = UNSET,
        cover: _Unset | None = UNSET,
        gallery: Sequence[GalleryEntry | str | dict[str, object]] | _Unset = UNSET,
    ) -> ProfileResult:
        """``PATCH /me``: change only the fields you pass (``None`` clears a clearable field).

        ``cover`` accepts only ``None`` (removes the cover); upload one with :meth:`set_cover`. ``gallery`` is
        the *complete* new order by ``refId`` - images not named are removed upstream; prefer the helpers.

        Raises:
            ValidationError: nothing to update, or a value breaks a documented limit (nothing was sent).
            InvalidNameError: the server rejected the name (names may not pose as staff or the Team);
                likewise ``InvalidStatusError``, ``InvalidPrefixError``, ``InvalidBioError``,
                ``InvalidStyleError`` and ``InvalidGalleryError`` for the other fields.
        """
        update = _update(
            name=name,
            status=status,
            command_prefix=command_prefix,
            bio=bio,
            background_color=background_color,
            accent_color=accent_color,
            cover_animation=cover_animation,
            cover=cover,
            gallery=gallery,
        )
        return await self._run(_ops.profile_update_flow(self._ctx, update))

    async def set_name(self, name: str) -> ProfileResult:
        """Change the bot name (1-32 characters)."""
        return await self.update(name=name)

    async def set_status(self, text: str) -> ProfileResult:
        """Set the seat status shown above the bot's seat (up to 40 characters)."""
        return await self.update(status=text)

    async def clear_status(self) -> ProfileResult:
        """Clear the seat status (sends ``status: null``)."""
        return await self.update(status=None)

    async def set_command_prefix(self, prefix: str) -> ProfileResult:
        """Change the command prefix: 1-3 of ``! $ % & * + - = ~ > ;``."""
        return await self.update(command_prefix=prefix)

    async def set_bio(self, bio: str | None) -> ProfileResult:
        """Set the bio (rich text such as ``[B]..[/B]`` and ``[IMG=refId]``; ``None`` empties it).

        Do not write the ``BOT`` line: the public profile always prepends it.
        """
        return await self.update(bio=bio)

    async def set_colors(
        self,
        *,
        background: str | _Unset | None = UNSET,
        accent: str | _Unset | None = UNSET,
    ) -> ProfileResult:
        """Set the background (``#RRGGBB`` or ``#RRGGBBAA``) and/or accent (``#RRGGBB``) colour; ``None`` clears."""
        return await self.update(background_color=background, accent_color=accent)

    async def set_cover_animation(self, animation: str | Sequence[str] | None) -> ProfileResult:
        """Set the cover animation: ``none`` or ``slow``, plus ``blur`` (``"slow,blur"``); ``None`` clears."""
        return await self.update(cover_animation=animation)

    async def remove_cover(self) -> ProfileResult:
        """Remove the profile cover (``PATCH /me`` with ``cover: null``)."""
        return await self.update(cover=None)

    async def set_icon(self, source: MediaSource) -> ProfileResult:
        """Upload the profile picture (``PUT /me/icon``): PNG/JPEG/WebP/GIF up to 512 KB, validated locally first."""
        return await self._run(_ops.profile_upload_flow(self._ctx, "icon", source))

    async def set_cover(self, source: MediaSource) -> ProfileResult:
        """Upload the profile cover (``PUT /me/cover``)."""
        return await self._run(_ops.profile_upload_flow(self._ctx, "cover", source))

    async def add_gallery_image(self, source: MediaSource) -> ProfileResult:
        """Add an image at the end of the gallery (``POST /me/gallery``, up to 50). ``result.added.ref_id`` is
        what the bio uses in ``[IMG=refId]``."""
        return await self._run(_ops.profile_upload_flow(self._ctx, "gallery", source))

    async def reorder_gallery(
        self, ref_ids: Sequence[str], *, drop_unlisted: bool = False
    ) -> ProfileResult:
        """Order the gallery as ``ref_ids``; unlisted images stay (after the listed ones) unless ``drop_unlisted``."""
        return await self._run(
            _ops.reorder_gallery_flow(self._ctx, ref_ids, drop_unlisted=drop_unlisted)
        )

    async def set_gallery_caption(self, ref_id: str, caption: str | None) -> ProfileResult:
        """Set (up to 200 characters) or remove (``None``) the caption of one gallery image."""
        return await self._run(_ops.set_gallery_caption_flow(self._ctx, ref_id, caption))

    async def remove_gallery_image(self, ref_id: str) -> ProfileResult:
        """Remove one gallery image by ``refId``."""
        return await self._run(_ops.remove_gallery_image_flow(self._ctx, ref_id))


class ProfileResource(SyncResource):
    """Synchronous ``bot.profile`` (same methods and semantics as :class:`AsyncProfileResource`)."""

    def get(self) -> Profile:
        """Read the saved profile (``PATCH /me`` with ``{}``; counts toward ``bot-profile``)."""
        return self._run(_ops.profile_get_flow(self._ctx))

    def update(
        self,
        *,
        name: str | _Unset = UNSET,
        status: str | _Unset | None = UNSET,
        command_prefix: str | _Unset = UNSET,
        bio: str | _Unset | None = UNSET,
        background_color: str | _Unset | None = UNSET,
        accent_color: str | _Unset | None = UNSET,
        cover_animation: str | Sequence[str] | _Unset | None = UNSET,
        cover: _Unset | None = UNSET,
        gallery: Sequence[GalleryEntry | str | dict[str, object]] | _Unset = UNSET,
    ) -> ProfileResult:
        """``PATCH /me``: change only the fields you pass (``None`` clears a clearable field)."""
        update = _update(
            name=name,
            status=status,
            command_prefix=command_prefix,
            bio=bio,
            background_color=background_color,
            accent_color=accent_color,
            cover_animation=cover_animation,
            cover=cover,
            gallery=gallery,
        )
        return self._run(_ops.profile_update_flow(self._ctx, update))

    def set_name(self, name: str) -> ProfileResult:
        """Change the bot name (1-32 characters)."""
        return self.update(name=name)

    def set_status(self, text: str) -> ProfileResult:
        """Set the seat status shown above the bot's seat (up to 40 characters)."""
        return self.update(status=text)

    def clear_status(self) -> ProfileResult:
        """Clear the seat status (sends ``status: null``)."""
        return self.update(status=None)

    def set_command_prefix(self, prefix: str) -> ProfileResult:
        """Change the command prefix: 1-3 of ``! $ % & * + - = ~ > ;``."""
        return self.update(command_prefix=prefix)

    def set_bio(self, bio: str | None) -> ProfileResult:
        """Set the bio (rich text; ``None`` empties it)."""
        return self.update(bio=bio)

    def set_colors(
        self,
        *,
        background: str | _Unset | None = UNSET,
        accent: str | _Unset | None = UNSET,
    ) -> ProfileResult:
        """Set the background and/or accent colour; ``None`` clears."""
        return self.update(background_color=background, accent_color=accent)

    def set_cover_animation(self, animation: str | Sequence[str] | None) -> ProfileResult:
        """Set the cover animation (``none``/``slow`` plus ``blur``); ``None`` clears."""
        return self.update(cover_animation=animation)

    def remove_cover(self) -> ProfileResult:
        """Remove the profile cover (``PATCH /me`` with ``cover: null``)."""
        return self.update(cover=None)

    def set_icon(self, source: MediaSource) -> ProfileResult:
        """Upload the profile picture (``PUT /me/icon``), validated locally first."""
        return self._run(_ops.profile_upload_flow(self._ctx, "icon", source))

    def set_cover(self, source: MediaSource) -> ProfileResult:
        """Upload the profile cover (``PUT /me/cover``)."""
        return self._run(_ops.profile_upload_flow(self._ctx, "cover", source))

    def add_gallery_image(self, source: MediaSource) -> ProfileResult:
        """Add an image at the end of the gallery (``POST /me/gallery``)."""
        return self._run(_ops.profile_upload_flow(self._ctx, "gallery", source))

    def reorder_gallery(
        self, ref_ids: Sequence[str], *, drop_unlisted: bool = False
    ) -> ProfileResult:
        """Order the gallery as ``ref_ids``; unlisted images stay unless ``drop_unlisted``."""
        return self._run(_ops.reorder_gallery_flow(self._ctx, ref_ids, drop_unlisted=drop_unlisted))

    def set_gallery_caption(self, ref_id: str, caption: str | None) -> ProfileResult:
        """Set or remove (``None``) the caption of one gallery image."""
        return self._run(_ops.set_gallery_caption_flow(self._ctx, ref_id, caption))

    def remove_gallery_image(self, ref_id: str) -> ProfileResult:
        """Remove one gallery image by ``refId``."""
        return self._run(_ops.remove_gallery_image_flow(self._ctx, ref_id))
