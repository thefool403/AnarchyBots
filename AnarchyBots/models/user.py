"""People: the author of a message and the user of an interaction/room event."""

from __future__ import annotations

# ruff: noqa: TC001
# (pydantic resolves field annotations at runtime, so these imports must stay at module level.)
from AnarchyBots.constants import STAFF_ROLES
from AnarchyBots.models._base import ResponseModel
from AnarchyBots.models._types import UuidStr

__all__ = ["MessageAuthor", "User"]


class User(ResponseModel):
    """A person as seen in ``interaction`` and ``room.*`` events: account id and nickname only.

    Note: a button press does **not** carry the presser's community role (see the upstream
    *Security* section).
    """

    uid: UuidStr
    nickname: str | None = None


class MessageAuthor(ResponseModel):
    """The author of a message event (``author`` of ``message`` / ``message.edited``).

    ``role`` is the *community* role: ``100`` Agent, ``101`` leader, ``102`` curator, ``None`` if
    not a member. ``level`` is ``0`` when unknown. The role comes from the server-signed event,
    never from chat text.
    """

    uid: UuidStr
    nickname: str | None = None
    role: int | None = None
    level: int = 0

    @property
    def is_staff(self) -> bool:
        """``True`` for Agent / leader / curator. Fails closed: unknown role -> ``False``."""
        return self.role in STAFF_ROLES
