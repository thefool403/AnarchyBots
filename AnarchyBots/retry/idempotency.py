"""Idempotency-key bookkeeping for retried message sends.

Upstream deduplicates a send by ``(chat, Idempotency-Key)`` for **10 minutes**: a replay inside the window
returns the first message with ``Idempotent-Replayed: true`` and posts nothing. The tracker lets the transport
guarantee the two client-side halves of that contract:

* **One key per logical send, reused byte-for-byte.** Every attempt of a logical request must carry the same
  key *and* an identical body. Re-using a key with a *different* payload inside the window would make the
  server silently return the first message, so it is rejected as a programming error
  (:class:`~AnarchyBots.exceptions.ValidationError`).
* **Never retry beyond the dedup guarantee.** The tracker remembers when a key was first sent so the retry
  policy can refuse (unless explicitly allowed) a retry that could double-post.

The tracker is per transport (i.e. per bot): no module-level state.
"""

from __future__ import annotations

import hashlib
import threading
from collections import OrderedDict
from typing import TYPE_CHECKING, Final

from AnarchyBots.constants import Limits
from AnarchyBots.exceptions import ValidationError

if TYPE_CHECKING:
    from AnarchyBots.utils.clock import Clock

__all__ = ["IdempotencyTracker", "request_digest"]

_DEFAULT_MAX_ENTRIES: Final = 10_000


def request_digest(method: str, path: str, body: bytes | None) -> bytes:
    """Fingerprint of what an idempotency key is bound to (method, rendered path, exact body bytes)."""
    h = hashlib.sha256()
    h.update(method.encode("ascii", "replace"))
    h.update(b"\x00")
    h.update(path.encode("utf-8", "replace"))
    h.update(b"\x00")
    h.update(body or b"")
    return h.digest()


class IdempotencyTracker:
    """Thread-safe, bounded registry of recently used idempotency keys."""

    def __init__(
        self,
        *,
        ttl: float = float(Limits.IDEMPOTENCY_KEY_TTL_S),
        max_entries: int = _DEFAULT_MAX_ENTRIES,
        clock: Clock | None = None,
    ) -> None:
        if clock is None:
            from AnarchyBots.utils.clock import SystemClock

            clock = SystemClock()
        if ttl <= 0 or max_entries < 1:
            msg = "ttl must be > 0 and max_entries >= 1"
            raise ValueError(msg)
        self._ttl = ttl
        self._max = max_entries
        self._clock = clock
        self._lock = threading.Lock()
        # (scope, key) -> (first_sent_monotonic, digest); insertion order == age order.
        self._entries: OrderedDict[tuple[str, str], tuple[float, bytes]] = OrderedDict()

    @property
    def ttl(self) -> float:
        """Server-side lifetime of a key, seconds."""
        return self._ttl

    def __len__(self) -> int:
        with self._lock:
            return len(self._entries)

    def _prune(self, now: float) -> None:
        while self._entries:
            first_key = next(iter(self._entries))
            first_sent, _ = self._entries[first_key]
            if now - first_sent >= self._ttl or len(self._entries) > self._max:
                del self._entries[first_key]
            else:
                break

    def register(self, scope: str | None, key: str, digest: bytes) -> float:
        """Record an attempt that uses ``key`` and return the key's age in seconds (``0.0`` for a new key).

        Args:
            scope: The chat (thread id) the key is scoped to upstream; ``None`` for unscoped.
            key: The idempotency key.
            digest: :func:`request_digest` of the request about to be sent.

        Raises:
            ValidationError: the same key was already used (inside the window) with a different request.
        """
        now = self._clock.monotonic()
        ident = (scope or "", key)
        with self._lock:
            self._prune(now)
            existing = self._entries.get(ident)
            if existing is None:
                self._entries[ident] = (now, digest)
                self._prune(now)
                return 0.0
            first_sent, known_digest = existing
            if known_digest != digest:
                raise ValidationError(
                    "this idempotency key was already used with a different request inside its 10-minute "
                    "lifetime; the server would return the first message. Use a new key for a new send.",
                    field="idempotency_key",
                    limit=self._ttl,
                )
            return now - first_sent

    def age(self, scope: str | None, key: str) -> float | None:
        """Seconds since ``key`` was first sent, or ``None`` if unknown/expired."""
        now = self._clock.monotonic()
        with self._lock:
            self._prune(now)
            existing = self._entries.get((scope or "", key))
            return None if existing is None else now - existing[0]

    def forget(self, scope: str | None, key: str) -> None:
        """Drop a key (e.g. after a definitive failure that proves nothing was stored)."""
        with self._lock:
            self._entries.pop((scope or "", key), None)

    def clear(self) -> None:
        with self._lock:
            self._entries.clear()
