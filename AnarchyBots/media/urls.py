"""Provenance guard for image URLs.

Upstream only accepts an image reference that was hosted by *its own* server (the ``media.url`` that
``POST /media`` returns); any other URL gets ``invalid_image``. The SDK goes one step further and
**refuses locally to forward URLs of unknown provenance**, so that a URL typed by a chat participant
can never be passed on as if it were an Anarchy media reference.

A :class:`MediaUrlGuard` is a per-client allow-list:

* :meth:`~MediaUrlGuard.register` - called by the client with every URL returned by ``POST /media``.
* :meth:`~MediaUrlGuard.trust` - explicit, deliberate opt-in by the application for a URL it
  obtained
  from a trustworthy source of its own (for example one it stored after an earlier upload).
* :meth:`~MediaUrlGuard.check` - used before ``image=`` / ``embed.image`` are sent; raises
  :class:`UntrustedMediaUrlError` for anything else.

All URLs must be ``https``, carry no credentials, no fragment and no whitespace/control characters,
and respect a length cap. Matching is by canonical form (lower-case scheme/host, default port
removed); paths and queries are compared exactly.
"""

from __future__ import annotations

import threading
from collections import OrderedDict
from typing import TYPE_CHECKING, Final
from urllib.parse import SplitResult, urlsplit

from AnarchyBots.media._validate import positive_int
from AnarchyBots.media.errors import UntrustedMediaUrlError

if TYPE_CHECKING:
    from collections.abc import Collection

__all__ = ["DEFAULT_MAX_URL_LENGTH", "MediaUrlGuard", "canonical_media_url"]

DEFAULT_MAX_URL_LENGTH: Final = 2048
_DEFAULT_MAX_REGISTERED: Final = 4096


def _bad(reason: str) -> UntrustedMediaUrlError:
    return UntrustedMediaUrlError(f"Image URL rejected: {reason}")


def _as_nonempty_str(value: object) -> str:
    """Runtime guard for untyped callers (typed as ``object`` on purpose)."""
    if not isinstance(value, str) or not value:
        raise _bad("empty or not a string")
    return value


def canonical_media_url(url: str, *, max_length: int = DEFAULT_MAX_URL_LENGTH) -> str:
    """Validate ``url`` and return its canonical form.

    Raises:
        UntrustedMediaUrlError: not a plain, credential-free ``https`` URL within the length cap.
    """
    url = _as_nonempty_str(url)
    if len(url) > max_length:
        raise _bad(f"longer than {max_length} characters")
    if any(ord(ch) <= 0x20 or ord(ch) == 0x7F or ch == "\\" for ch in url):
        raise _bad("contains whitespace, control or backslash characters")
    try:
        parts: SplitResult = urlsplit(url)
        host = parts.hostname
        port = parts.port
    except ValueError as exc:  # invalid port, bad IPv6 bracket ...
        raise _bad("malformed URL") from exc
    if parts.scheme.lower() != "https":
        raise _bad("only https URLs are accepted")
    if parts.username is not None or parts.password is not None or "@" in parts.netloc:
        raise _bad("URLs with credentials are not accepted")
    if not host:
        raise _bad("missing host")
    if parts.fragment:
        raise _bad("fragments are not accepted")
    netloc = host.lower() if ":" not in host else f"[{host.lower()}]"
    if port is not None and port != 443:
        netloc = f"{netloc}:{port}"
    query = f"?{parts.query}" if parts.query else ""
    return f"https://{netloc}{parts.path}{query}"


class MediaUrlGuard:
    """Thread-safe allow-list of image URLs the client may send.

    Args:
        allowed_hosts: Optional host allow-list (exact, case-insensitive). When given, ``register``
            and
            ``trust`` reject URLs on other hosts. Useful for operators that know the media host.
        max_registered: Bound on remembered URLs (oldest are forgotten first), so a long-running
            bot cannot grow it without limit. ``trust`` entries are tracked separately and never
            evicted by uploads.
        max_url_length: Maximum accepted URL length.
    """

    def __init__(
        self,
        *,
        allowed_hosts: Collection[str] | None = None,
        max_registered: int = _DEFAULT_MAX_REGISTERED,
        max_url_length: int = DEFAULT_MAX_URL_LENGTH,
    ) -> None:
        max_registered = positive_int("max_registered", max_registered)
        max_url_length = positive_int("max_url_length", max_url_length)
        self._hosts = (
            frozenset(h.lower() for h in allowed_hosts) if allowed_hosts is not None else None
        )
        self._max_registered = max_registered
        self._max_len = max_url_length
        self._lock = threading.Lock()
        self._registered: OrderedDict[str, None] = OrderedDict()
        self._trusted: set[str] = set()

    def _canonical(self, url: str) -> str:
        canonical = canonical_media_url(url, max_length=self._max_len)
        if self._hosts is not None:
            host = (urlsplit(canonical).hostname or "").lower()
            if host not in self._hosts:
                raise _bad("host is not in the allowed host list")
        return canonical

    def register(self, url: str) -> str:
        """Record a URL returned by ``POST /media``. Returns the canonical form."""
        canonical = self._canonical(url)
        with self._lock:
            self._registered.pop(canonical, None)
            self._registered[canonical] = None
            while len(self._registered) > self._max_registered:
                self._registered.popitem(last=False)
        return canonical

    def trust(self, url: str) -> str:
        """Explicitly trust a URL (application decision). Returns the canonical form."""
        canonical = self._canonical(url)
        with self._lock:
            self._trusted.add(canonical)
        return canonical

    def check(self, url: str) -> str:
        """Return ``url`` unchanged if it was registered or trusted, else raise.

        Raises:
            UntrustedMediaUrlError: the URL is malformed, not https, or of unknown provenance.
        """
        canonical = self._canonical(url)
        with self._lock:
            if canonical in self._registered or canonical in self._trusted:
                return url
        raise UntrustedMediaUrlError(
            "Image URL was not returned by this client's media upload. Upload the image with "
            "media.upload() and use the returned URL, or call MediaUrlGuard.trust() if you "
            "obtained the URL from a trusted source of your own."
        )

    def is_trusted(self, url: str) -> bool:
        """Non-raising variant of :meth:`check`."""
        try:
            self.check(url)
        except UntrustedMediaUrlError:
            return False
        return True

    def forget(self, url: str) -> bool:
        """Remove a URL from both lists. Returns whether it was known."""
        try:
            canonical = self._canonical(url)
        except UntrustedMediaUrlError:
            return False
        with self._lock:
            known = canonical in self._registered or canonical in self._trusted
            self._registered.pop(canonical, None)
            self._trusted.discard(canonical)
        return known

    def clear(self) -> None:
        """Forget every registered and trusted URL."""
        with self._lock:
            self._registered.clear()
            self._trusted.clear()

    def __len__(self) -> int:
        with self._lock:
            return len(self._registered) + len(self._trusted)

    def __repr__(self) -> str:
        return f"MediaUrlGuard(known={len(self)})"
