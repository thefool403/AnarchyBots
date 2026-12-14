"""Optional per-bot cache of uploaded media references.

Uploading the same image repeatedly wastes the ``bot-media`` quota (5 burst, 1 per 6 s, 100 per
hour)
and the bot owner's *daily upload budget*. A :class:`MediaCache` remembers the ``media.url``
returned
by ``POST /media`` for an image's SHA-256, so a client can reuse the reference.

Design rules:

* **One cache per bot/client instance.** There is no module-level state and no cross-bot sharing;
  never hand the same cache to clients of different bots.
* **Bounded and expiring.** LRU with ``max_entries`` and an optional TTL on the monotonic clock. The
  upstream does not document how long a returned media URL stays valid, so the default TTL (1 hour)
  is a conservative SDK choice, not an upstream guarantee. Use ``ttl=None`` to disable expiry.
* **Explicit invalidation.** :meth:`MediaCache.invalidate` (by digest *or* URL) and :meth:`clear`.
  If the API ever answers ``invalid_image`` for a cached URL, the caller should invalidate it.
* **Thread-safe.** A plain lock guards short, non-blocking critical sections, so the same cache
  works
  from threads (sync client) and from the event loop (async client).
* It stores URL strings only (never image bytes) and is independent of the models package.
"""

from __future__ import annotations

import re
import threading
from collections import OrderedDict
from dataclasses import dataclass
from typing import Final

from AnarchyBots.exceptions import ValidationError
from AnarchyBots.media._validate import non_empty_str, positive_int, positive_number_or_none
from AnarchyBots.utils.clock import Clock, SystemClock

__all__ = ["MediaCache", "MediaCacheStats"]

_SHA256_RE: Final = re.compile(r"^[0-9a-f]{64}\Z")
DEFAULT_MAX_ENTRIES: Final = 256
DEFAULT_TTL: Final = 3600.0


@dataclass(frozen=True, slots=True)
class MediaCacheStats:
    """Counters of a :class:`MediaCache` (monotonic since creation / last
    :meth:`~MediaCache.clear`)."""

    size: int
    hits: int
    misses: int
    evictions: int
    expirations: int


class MediaCache:
    """A bounded, expiring ``sha256 -> media url`` map for one bot.

    Args:
        max_entries: Maximum number of cached references (LRU eviction).
        ttl: Seconds an entry stays valid, or ``None`` for no expiry.
        clock: Injectable clock (tests); uses the monotonic clock only.
    """

    def __init__(
        self,
        *,
        max_entries: int = DEFAULT_MAX_ENTRIES,
        ttl: float | None = DEFAULT_TTL,
        clock: Clock | None = None,
    ) -> None:
        self._max = positive_int("max_entries", max_entries)
        self._ttl = positive_number_or_none("ttl", ttl)
        self._clock: Clock = clock if clock is not None else SystemClock()
        self._lock = threading.Lock()
        # sha256 -> (url, expires_at | None); ordered oldest -> most recently used
        self._entries: OrderedDict[str, tuple[str, float | None]] = OrderedDict()
        self._by_url: dict[str, set[str]] = {}
        self._hits = 0
        self._misses = 0
        self._evictions = 0
        self._expirations = 0

    # ------------------------------------------------------------------------ internal (locked)
    @staticmethod
    def _digest(value: str) -> str:
        digest = value.strip().lower()
        if not _SHA256_RE.match(digest):
            msg = "must be a 64-character lower-case hex SHA-256 digest"
            raise ValidationError(msg, field="sha256")
        return digest

    def _drop(self, digest: str) -> None:
        entry = self._entries.pop(digest, None)
        if entry is None:
            return
        digests = self._by_url.get(entry[0])
        if digests is not None:
            digests.discard(digest)
            if not digests:
                del self._by_url[entry[0]]

    # ---------------------------------------------------------------------------- public API
    def get(self, sha256: str) -> str | None:
        """Return the cached media URL for ``sha256`` or ``None`` (expired entries are dropped)."""
        digest = self._digest(sha256)
        with self._lock:
            entry = self._entries.get(digest)
            if entry is None:
                self._misses += 1
                return None
            url, expires_at = entry
            if expires_at is not None and self._clock.monotonic() >= expires_at:
                self._drop(digest)
                self._expirations += 1
                self._misses += 1
                return None
            self._entries.move_to_end(digest)
            self._hits += 1
            return url

    def put(self, sha256: str, url: str) -> None:
        """Remember the media ``url`` returned by ``POST /media`` for ``sha256``."""
        digest = self._digest(sha256)
        url = non_empty_str("url", url)
        with self._lock:
            self._drop(digest)
            expires_at = None if self._ttl is None else self._clock.monotonic() + self._ttl
            self._entries[digest] = (url, expires_at)
            self._by_url.setdefault(url, set()).add(digest)
            while len(self._entries) > self._max:
                oldest = next(iter(self._entries))
                self._drop(oldest)
                self._evictions += 1

    def invalidate(self, key: str) -> int:
        """Forget one reference, identified by its SHA-256 digest **or** by its media URL.

        Returns:
            The number of entries removed (0 if unknown).
        """
        with self._lock:
            digest = key.strip().lower()
            if _SHA256_RE.match(digest) and digest in self._entries:
                self._drop(digest)
                return 1
            digests = self._by_url.get(key)
            if not digests:
                return 0
            removed = 0
            for item in list(digests):
                self._drop(item)
                removed += 1
            return removed

    def clear(self) -> None:
        """Forget every reference and reset the counters."""
        with self._lock:
            self._entries.clear()
            self._by_url.clear()
            self._hits = self._misses = self._evictions = self._expirations = 0

    def stats(self) -> MediaCacheStats:
        """Return a consistent snapshot of the counters."""
        with self._lock:
            return MediaCacheStats(
                len(self._entries), self._hits, self._misses, self._evictions, self._expirations
            )

    def __len__(self) -> int:
        with self._lock:
            return len(self._entries)

    def __contains__(self, sha256: object) -> bool:
        if not isinstance(sha256, str):
            return False
        try:
            digest = self._digest(sha256)
        except ValidationError:
            return False
        with self._lock:
            entry = self._entries.get(digest)
            if entry is None:
                return False
            return entry[1] is None or self._clock.monotonic() < entry[1]

    def __repr__(self) -> str:
        return f"MediaCache(size={len(self)}, max_entries={self._max}, ttl={self._ttl})"
