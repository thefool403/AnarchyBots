"""Coordination of the per-address ``bot-api-ip`` quota.

Upstream charges ``bot-api-ip`` to the **egress address**, before everything else and for *all*
routes. Several bots running behind the same address therefore share one quota, which no single bot
can see. The SDK models this with an explicit :class:`IPCoordinator` object:

* by default every limiter gets a private coordinator (correct for one process, one bot);
* applications that run several bots from the same address pass **the same coordinator instance** to
  every limiter (``MultiBotManager`` does this for you), optionally backed by a shared (Redis)
  backend so that several *processes* behind one address share the quota too.

There is deliberately **no module-level singleton**: shared state is always passed explicitly.

.. warning::

   Never "solve" an exhausted quota by rotating proxies or addresses. The server enforces every
   limit and Anarchy's rules forbid circumventing them; a coordinator exists to *respect* a shared
   quota, not to evade it.
"""

from __future__ import annotations

from typing import TYPE_CHECKING
from urllib.parse import quote

from AnarchyBots.rate_limits.rules import IP_RULE_NAME

if TYPE_CHECKING:
    from AnarchyBots.rate_limits.protocols import RateLimitBackend

__all__ = ["IPCoordinator"]


class IPCoordinator:
    """Holds the identity (and optionally the storage) of one address-level quota.

    Args:
        name: Label of the egress address this coordinator stands for (``"default"``, ``"nat-1"``, a
            documented IP...). Two coordinators with the same ``name`` *and* the same backend share
            the quota.
        backend: Where the ``bot-api-ip`` bucket lives. ``None`` (default) means "the backend of
            whichever limiter uses this coordinator" -- one atomic reservation covers the bot
            buckets and the address bucket. When a backend is given and differs from the limiter's
            own, the two are reserved in two steps (bot buckets first, then the address bucket not
            earlier than the first step finished), which can only charge the bot buckets *earlier*
            than needed, never later.
    """

    __slots__ = ("_backend", "_name")

    def __init__(self, *, name: str = "default", backend: RateLimitBackend | None = None) -> None:
        if not name or not name.strip():
            raise ValueError("IPCoordinator name must not be empty")
        self._name = name
        self._backend = backend

    @property
    def name(self) -> str:
        """The address label."""
        return self._name

    @property
    def backend(self) -> RateLimitBackend | None:
        """Dedicated backend, or ``None`` to use the limiter's own."""
        return self._backend

    def bucket_key(self, namespace: str) -> str:
        """Namespaced key of the ``bot-api-ip`` bucket."""
        return f"{namespace}:rl:ip:{quote(self._name, safe='')}:{IP_RULE_NAME}"

    def __repr__(self) -> str:
        return f"IPCoordinator(name={self._name!r}, dedicated_backend={self._backend is not None})"
