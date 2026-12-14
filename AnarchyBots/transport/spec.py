"""Request and response value objects shared by the sync and async transports (sans-IO).

:class:`RequestSpec` is the *only* thing a resource hands to a transport. It is validated eagerly (a bad path,
header or body is a programming error and never reaches the network) and immutable.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import TYPE_CHECKING, Any, Final
from urllib.parse import unquote

from AnarchyBots.constants import HEADER_IDEMPOTENCY_KEY, Limits
from AnarchyBots.exceptions import ValidationError
from AnarchyBots.retry.policy import SafetyClass
from AnarchyBots.utils.ids import validate_idempotency_key
from AnarchyBots.utils.sentinel import UNSET

if TYPE_CHECKING:
    from collections.abc import Mapping

    import httpx

__all__ = ["ApiResponse", "RawResponse", "RequestSpec", "SafetyClass"]

_METHODS: Final = frozenset({"GET", "POST", "PUT", "PATCH", "DELETE"})
_ENDPOINT_RE: Final = re.compile(r"^(GET|POST|PUT|PATCH|DELETE) /[\x21-\x7e]*\Z")
_HEADER_NAME_RE: Final = re.compile(r"^[!#$%&'*+\-.^_`|~0-9A-Za-z]+\Z")
_FORBIDDEN_HEADERS: Final = frozenset(
    {
        "authorization",
        "proxy-authorization",
        "host",
        "content-length",
        "content-type",
        "transfer-encoding",
        "connection",
        "upgrade",
        "te",
        "trailer",
        "cookie",
        "set-cookie",
        "expect",
    }
)
_CONTENT_TYPE_RE: Final = re.compile(
    r"^[A-Za-z0-9!#$&^_.+-]+/[A-Za-z0-9!#$&^_.+-]+(?:\s*;\s*[\x20-\x7e]+)?$"
)
_PATH_BAD_CHARS: Final = re.compile(r"[\x00-\x20\x7f?#\\]")


def _is_str(value: object) -> bool:
    return isinstance(value, str)


def _is_bytes_like(value: object) -> bool:
    return isinstance(value, (bytes, bytearray, memoryview))


def _is_plain_int(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _frozen(mapping: Mapping[str, str]) -> Mapping[str, str]:
    return MappingProxyType(dict(mapping))


def _check_path(path: str) -> None:
    if not _is_str(path) or not path.startswith("/") or path.startswith("//"):
        raise ValidationError("path must start with a single '/'", field="path")
    if _PATH_BAD_CHARS.search(path):
        raise ValidationError(
            "path contains forbidden characters (whitespace, control, '?', '#', '\\')", field="path"
        )
    for segment in path.split("/")[1:]:
        decoded = unquote(segment)
        if (
            decoded in {".", ".."}
            or "/" in decoded
            or "\\" in decoded
            or any(ord(c) < 0x20 for c in decoded)
        ):
            raise ValidationError(
                "path contains a dot-segment or an encoded separator", field="path"
            )


@dataclass(frozen=True, slots=True)
class RequestSpec:
    """One logical API call, independent of sync/async and of HTTP libraries.

    Attributes:
        method: ``GET|POST|PUT|PATCH|DELETE``.
        endpoint: Route *template* (``"POST /threads/:threadId/messages"``); used for rate rules, logs and errors.
        path: Rendered, percent-encoded path relative to the API prefix (``"/threads/48213/messages"``).
        query: Query parameters (strings only).
        json: JSON body (``UNSET`` = none). Mutually exclusive with ``content``.
        content: Raw bytes body (image upload).
        content_type: ``Content-Type`` of ``content``.
        headers: Extra request headers (never ``Authorization``/``Content-Type``/hop-by-hop).
        thread_id: Chat id for the per-chat rate rule.
        safety: Retry-safety class, see :mod:`AnarchyBots.retry.policy`.
        idempotency_key: Key for ``safety="keyed"`` requests (generated once by the transport when ``None``).
        long_poll_wait: Seconds of server-side wait; the read timeout becomes ``wait + margin``.
        expect_envelope: Require the ``anarchy:*`` envelope in a successful answer.
        allow_empty: Accept an empty body (treated as ``{}``).
    """

    method: str
    endpoint: str
    path: str
    query: Mapping[str, str] = field(default_factory=lambda: MappingProxyType({}))
    json: Any = UNSET
    content: bytes | None = None
    content_type: str | None = None
    headers: Mapping[str, str] = field(default_factory=lambda: MappingProxyType({}))
    thread_id: str | None = None
    safety: SafetyClass = "unsafe"
    idempotency_key: str | None = None
    long_poll_wait: int | None = None
    expect_envelope: bool = True
    allow_empty: bool = False

    def __post_init__(self) -> None:
        if self.method not in _METHODS:
            raise ValidationError(f"unsupported HTTP method {self.method!r}", field="method")
        if not _ENDPOINT_RE.match(self.endpoint) or not self.endpoint.startswith(self.method + " "):
            raise ValidationError(
                "endpoint must look like 'POST /threads/:threadId/messages'", field="endpoint"
            )
        _check_path(self.path)
        if self.safety not in ("read", "idempotent", "keyed", "unsafe"):
            raise ValidationError(f"unknown safety class {self.safety!r}", field="safety")

        query: dict[str, str] = {}
        for key, value in dict(self.query).items():
            if not _is_str(key) or not _is_str(value) or not key:
                raise ValidationError(
                    "query keys and values must be non-empty strings / strings", field="query"
                )
            query[key] = value
        object.__setattr__(self, "query", _frozen(query))

        has_json = self.json is not UNSET
        if has_json and self.content is not None:
            raise ValidationError("json and content are mutually exclusive", field="content")
        if self.content is not None:
            if not _is_bytes_like(self.content):
                raise ValidationError("content must be bytes", field="content")
            object.__setattr__(self, "content", bytes(self.content))
            if not self.content_type or not _CONTENT_TYPE_RE.match(self.content_type):
                raise ValidationError("content requires a valid content_type", field="content_type")
        elif self.content_type is not None:
            raise ValidationError(
                "content_type is only valid together with content", field="content_type"
            )
        if self.method in ("GET", "DELETE") and (has_json or self.content is not None):
            raise ValidationError(f"{self.method} requests cannot carry a body", field="json")

        headers: dict[str, str] = {}
        for name, value in dict(self.headers).items():
            if not _is_str(name) or not _HEADER_NAME_RE.match(name):
                raise ValidationError("invalid header name", field="headers")
            lowered = name.lower()
            if lowered in _FORBIDDEN_HEADERS:
                raise ValidationError(
                    f"header {name!r} cannot be set on a request spec", field="headers"
                )
            if not _is_str(value) or any(not (0x20 <= ord(c) < 0x7F or c == "\t") for c in value):
                raise ValidationError(f"invalid value for header {name!r}", field="headers")
            if lowered in {h.lower() for h in headers}:
                raise ValidationError(f"duplicate header {name!r}", field="headers")
            headers[name] = value
        key_header = next(
            (v for k, v in headers.items() if k.lower() == HEADER_IDEMPOTENCY_KEY.lower()), None
        )
        if self.idempotency_key is not None:
            validate_idempotency_key(self.idempotency_key)
            if self.safety != "keyed":
                raise ValidationError(
                    "idempotency_key requires safety='keyed'", field="idempotency_key"
                )
            if key_header is not None and key_header != self.idempotency_key:
                raise ValidationError(
                    "Idempotency-Key header conflicts with idempotency_key", field="headers"
                )
        elif key_header is not None:
            validate_idempotency_key(key_header)
            if self.safety != "keyed":
                raise ValidationError(
                    "an Idempotency-Key header requires safety='keyed'", field="headers"
                )
            object.__setattr__(self, "idempotency_key", key_header)
        # the canonical copy lives in idempotency_key; the transport re-adds the header
        headers = {k: v for k, v in headers.items() if k.lower() != HEADER_IDEMPOTENCY_KEY.lower()}
        object.__setattr__(self, "headers", _frozen(headers))

        if self.long_poll_wait is not None and not (
            _is_plain_int(self.long_poll_wait)
            and 0 <= self.long_poll_wait <= Limits.LONG_POLL_MAX_S
        ):
            raise ValidationError(
                f"long_poll_wait must be an integer 0..{Limits.LONG_POLL_MAX_S}",
                field="long_poll_wait",
            )
        if self.thread_id is not None and not _is_str(self.thread_id):
            raise ValidationError("thread_id must be a string", field="thread_id")

    @property
    def has_body(self) -> bool:
        return self.json is not UNSET or self.content is not None


@dataclass(frozen=True, slots=True)
class RawResponse:
    """A fully read HTTP answer (body bounded by ``max_response_bytes``)."""

    status: int
    headers: httpx.Headers
    body: bytes
    overflow: bool = False


@dataclass(frozen=True, slots=True)
class ApiResponse:
    """A successful, parsed API answer.

    Attributes:
        http_status: HTTP status (2xx).
        headers: Response headers (case-insensitive mapping).
        data: Parsed JSON object **without** ``anarchy:*`` envelope keys.
        statuscode / timestamp / duration: The envelope values (``None`` when the route has no envelope).
        replayed: ``Idempotent-Replayed: true`` - the server returned the first message and posted nothing new.
        request_id: SDK-side correlation id of the logical request (or the server's, if it sent one).
        attempts: Number of HTTP attempts it took (>= 1).
        raw: The full original JSON object (including envelope).
    """

    http_status: int
    headers: Mapping[str, str]
    data: dict[str, Any]
    statuscode: int | None
    timestamp: str | None
    duration: str | None
    replayed: bool
    request_id: str | None
    attempts: int
    raw: Mapping[str, Any]
