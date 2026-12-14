"""Safe normalisation of media sources into validated bytes.

Accepted ``source`` types (see ``docs/architecture.md`` §4.9):

* ``bytes`` / ``bytearray`` / ``memoryview``
* :class:`os.PathLike` and ``str`` **file paths**
* binary file objects (anything with a ``read(n)`` returning ``bytes``)

Safety properties (each one is covered by a test in ``tests/security/media``):

* **Bounded reads.** At most ``max_bytes + 1`` bytes are ever read from a stream or file, whatever
  its
  real length (endless readers, ``/dev/zero`` style sources, huge files) - the ``+ 1`` is only used
  to
  *detect* oversize.
* **No URLs, no network.** A ``str`` that looks like a URL (``http://``, ``https://``, ``file:``,
  ``data:``, any ``scheme://``) is refused. The SDK never fetches anything. UNC paths
  (``\\\\host\\share``), Windows device namespaces (``\\\\?\\``, ``\\\\.\\``), reserved device names
  (``NUL``, ``CON``, ``COM1`` ...) and NTFS alternate data streams are refused because they can
  reach
  the network or devices.
* **Regular files only.** The path is resolved, ``stat``-ed *before* opening (so a FIFO is never
  opened - that would block) and re-checked on the open descriptor (``st_dev``/``st_ino``) to narrow
  the check-then-open race window.
* **Optional confinement.** With ``base_dir`` the resolved path (symlinks followed) must stay inside
  it, which defeats ``../`` traversal and symlink escapes. Use it whenever a file name comes from an
  untrusted party.
* **Type from bytes.** The MIME type is sniffed from the content; a declared MIME type or the file
  extension is only compared (``MediaPayload.declared_mismatch``) and never trusted.

Relative paths are resolved against the current working directory. Streams are read from their
*current* position and are left open and un-rewound.
"""

from __future__ import annotations

import asyncio
import hashlib
import inspect
import os
import stat
from dataclasses import dataclass, field
from pathlib import Path
from typing import IO, Final, TypeAlias, cast

from AnarchyBots.constants import Limits
from AnarchyBots.media._validate import positive_int
from AnarchyBots.media.errors import (
    MediaSourceError,
    MediaTooLargeError,
)
from AnarchyBots.media.sniff import ImageInfo, mime_for_extension, normalize_mime, probe_image

__all__ = [
    "MediaPayload",
    "MediaSource",
    "aread_media_source",
    "read_media_source",
    "validate_path_string",
]

MediaSource: TypeAlias = "bytes | bytearray | memoryview | os.PathLike[str] | str | IO[bytes]"

_URL_PREFIXES: Final = (
    "file:",
    "data:",
    "http:",
    "https:",
    "ftp:",
    "ftps:",
    "ws:",
    "wss:",
    "javascript:",
    "blob:",
)
_WINDOWS_RESERVED: Final = frozenset(
    {"CON", "PRN", "AUX", "NUL", "CONIN$", "CONOUT$"}
    | {f"COM{i}" for i in range(1, 10)}
    | {f"LPT{i}" for i in range(1, 10)}
)
_CHUNK: Final = 64 * 1024


@dataclass(frozen=True, slots=True)
class MediaPayload:
    """A validated image ready for upload.

    Attributes:
        data: The raw image bytes (excluded from ``repr``).
        mime: Canonical MIME type **sniffed from the bytes**.
        sha256: Lower-case hex digest of ``data`` (cache key).
        width: Pixel width from the image header.
        height: Pixel height from the image header.
        frames: Number of frames (``> 1`` for animations).
        declared_mismatch: ``True`` if a declared MIME type or the file extension disagreed with the
            sniffed type. Informational only: the sniffed type is what is used.
    """

    data: bytes = field(repr=False)
    mime: str
    sha256: str
    width: int | None = None
    height: int | None = None
    frames: int = 1
    declared_mismatch: bool = False

    @property
    def size(self) -> int:
        """Size of ``data`` in bytes."""
        return len(self.data)


# ----------------------------------------------------------------------------------- helpers
def _too_large(limit: int, size: int | None = None) -> MediaTooLargeError:
    detail = f"{size} bytes" if size is not None else f"more than {limit} bytes"
    return MediaTooLargeError(
        f"Image is too large: {detail} (limit {limit} bytes)", size=size, limit=limit
    )


def _build_payload(
    data: bytes, *, declared_mime: str | None, extension_mime: str | None
) -> MediaPayload:
    info: ImageInfo = probe_image(data)
    declared = normalize_mime(declared_mime)
    mismatch = (declared is not None and declared != info.mime) or (
        extension_mime is not None and extension_mime != info.mime
    )
    return MediaPayload(
        data=data,
        mime=info.mime,
        sha256=hashlib.sha256(data).hexdigest(),
        width=info.width,
        height=info.height,
        frames=info.frames,
        declared_mismatch=mismatch,
    )


def _read_bytes_like(source: object, max_bytes: int) -> bytes:
    """Copy a bytes-like object after checking its size (``object``: dispatched by the caller)."""
    if isinstance(source, memoryview):
        if source.nbytes > max_bytes:
            raise _too_large(max_bytes, source.nbytes)
        return source.tobytes()
    if isinstance(source, bytes | bytearray):
        if len(source) > max_bytes:
            raise _too_large(max_bytes, len(source))
        return bytes(source)
    msg = f"Not a bytes-like object: {type(source).__name__}"
    raise MediaSourceError(msg)


def _is_bytes_like(obj: object) -> bool:
    return isinstance(obj, bytes | bytearray | memoryview)


def _is_path_like(obj: object) -> bool:
    return isinstance(obj, str | os.PathLike)


def _raw_read(stream: IO[bytes], size: int) -> object:
    """``stream.read`` typed as ``object``: arbitrary file-likes may return anything."""
    return stream.read(size)


def _pull(stream: IO[bytes], size: int) -> bytes:
    """Read one chunk, validating what an arbitrary (possibly misbehaving) file-like returned."""
    try:
        chunk = _raw_read(stream, size)
    except (OSError, ValueError) as exc:
        msg = f"Could not read the media stream: {type(exc).__name__}"
        raise MediaSourceError(msg) from exc
    if chunk is None:
        msg = "Non-blocking stream returned no data; provide a blocking binary stream"
        raise MediaSourceError(msg)
    if isinstance(chunk, str):
        msg = "File objects must be opened in binary mode ('rb')"
        raise MediaSourceError(msg)
    if isinstance(chunk, memoryview):
        chunk = chunk.tobytes()
    if not isinstance(chunk, bytes | bytearray):
        msg = f"File objects must return bytes, got {type(chunk).__name__}"
        raise MediaSourceError(msg)
    if len(chunk) > size:
        msg = "Stream returned more data than requested; refusing a misbehaving file object"
        raise MediaSourceError(msg)
    return bytes(chunk)


def _read_stream(stream: IO[bytes], max_bytes: int) -> bytes:
    """Read at most ``max_bytes + 1`` bytes from a binary stream."""
    if inspect.iscoroutinefunction(getattr(stream, "read", None)):
        msg = "Async file objects are not supported; read the bytes first or pass a path"
        raise MediaSourceError(msg)
    remaining = max_bytes + 1
    chunks: list[bytes] = []
    total = 0
    while remaining > 0:
        chunk = _pull(stream, min(remaining, _CHUNK))
        if not chunk:
            break
        chunks.append(chunk)
        total += len(chunk)
        remaining -= len(chunk)
    if total > max_bytes:
        raise _too_large(max_bytes)
    return b"".join(chunks)


def _looks_like_url(text: str) -> bool:
    return "://" in text or text.lstrip().lower().startswith(_URL_PREFIXES)


def validate_path_string(text: str, *, windows: bool | None = None) -> None:
    """Reject strings that must never be opened as local image files.

    Args:
        text: The candidate path.
        windows: Apply the Windows rules (device namespaces, UNC, reserved names, ADS). ``None``
            means "the platform we are running on"; tests pass an explicit value to cover both.

    Raises:
        MediaSourceError: if the string is empty, contains NUL, looks like a URL, or is a dangerous
            Windows path form.
    """
    if not text or not text.strip():
        msg = "Media path is empty"
        raise MediaSourceError(msg)
    if "\x00" in text:
        msg = "Media path contains a NUL byte"
        raise MediaSourceError(msg)
    if _looks_like_url(text):
        msg = (
            "URLs are not accepted as media sources: the SDK never fetches URLs; "
            "pass bytes or a local path"
        )
        raise MediaSourceError(msg)
    is_windows = (os.name == "nt") if windows is None else windows
    if not is_windows:
        return
    unified = text.replace("/", "\\")
    if unified.startswith("\\\\"):
        msg = "UNC paths and Windows device namespaces are not accepted as media sources"
        raise MediaSourceError(msg)
    has_drive = len(unified) >= 2 and unified[1] == ":" and unified[0].isalpha()
    rest = unified[2:] if has_drive else unified
    if ":" in rest:
        msg = "NTFS alternate data streams are not accepted as media sources"
        raise MediaSourceError(msg)
    for part in rest.split("\\"):
        # "NUL .png" and "nul..png" still name the NUL device: compare the stem before the
        # first dot, ignoring trailing spaces.
        if part.split(".", 1)[0].rstrip(" ").upper() in _WINDOWS_RESERVED:
            msg = "Reserved Windows device names are not accepted as media sources"
            raise MediaSourceError(msg)


def _safe_name(path: Path) -> str:
    return path.name or "<path>"


def _resolve_path(raw: object, base_dir: str | os.PathLike[str] | None) -> Path:
    try:
        text = os.fsdecode(raw)  # type: ignore[arg-type]  # str/bytes/PathLike, validated at runtime
    except TypeError as exc:
        msg = f"Unsupported media path type: {type(raw).__name__}"
        raise MediaSourceError(msg) from exc
    validate_path_string(text)
    try:
        resolved = Path(text).resolve(strict=True)
    except FileNotFoundError as exc:
        msg = f"Media file not found: {_safe_name(Path(text))}"
        raise MediaSourceError(msg) from exc
    except (OSError, RuntimeError, ValueError) as exc:  # symlink loops, bad names, permissions
        msg = f"Media path could not be resolved: {_safe_name(Path(text))} ({type(exc).__name__})"
        raise MediaSourceError(msg) from exc
    if base_dir is not None:
        try:
            base = Path(os.fspath(base_dir)).resolve(strict=True)
        except (OSError, RuntimeError, ValueError) as exc:
            msg = "base_dir does not exist or cannot be resolved"
            raise MediaSourceError(msg) from exc
        if not resolved.is_relative_to(base):
            msg = f"Media path escapes the allowed base directory: {_safe_name(resolved)}"
            raise MediaSourceError(msg)
    return resolved


def _read_file(path: Path, max_bytes: int) -> bytes:
    try:
        before = path.stat()
    except OSError as exc:
        msg = f"Media file cannot be inspected: {_safe_name(path)} ({type(exc).__name__})"
        raise MediaSourceError(msg) from exc
    if not stat.S_ISREG(before.st_mode):
        msg = f"Media path is not a regular file: {_safe_name(path)}"
        raise MediaSourceError(msg)
    if before.st_size > max_bytes:
        raise _too_large(max_bytes, before.st_size)
    # O_NOFOLLOW (POSIX): the path was resolved above, so a symlink appearing at the final component
    # afterwards (swap race against ``base_dir`` confinement) is refused instead of followed.
    flags = (
        os.O_RDONLY
        | getattr(os, "O_BINARY", 0)
        | getattr(os, "O_NONBLOCK", 0)
        | getattr(os, "O_NOFOLLOW", 0)
    )
    try:
        fd = os.open(path, flags)
    except OSError as exc:
        msg = f"Media file cannot be opened: {_safe_name(path)} ({type(exc).__name__})"
        raise MediaSourceError(msg) from exc
    try:
        after = os.fstat(fd)
        if not stat.S_ISREG(after.st_mode) or (
            before.st_ino
            and after.st_ino
            and (before.st_dev, before.st_ino) != (after.st_dev, after.st_ino)
        ):
            msg = f"Media file changed while being opened: {_safe_name(path)}"
            raise MediaSourceError(msg)
        with os.fdopen(fd, "rb", closefd=False) as handle:
            return _read_stream(handle, max_bytes)
    finally:
        os.close(fd)


# ---------------------------------------------------------------------------------- public API
def read_media_source(
    source: MediaSource,
    *,
    max_bytes: int = Limits.IMAGE_MAX_BYTES,
    base_dir: str | os.PathLike[str] | None = None,
    declared_mime: str | None = None,
) -> MediaPayload:
    """Read, bound and validate an image from any supported source.

    Args:
        source: Bytes-like object, path (``str``/:class:`os.PathLike`) or binary file object.
        max_bytes: Maximum accepted size (default: the upstream 512 KB).
        base_dir: If given, a path source must resolve inside this directory.
        declared_mime: A MIME type claimed by the caller; compared with the sniffed type but never
            trusted (see ``MediaPayload.declared_mismatch``).

    Returns:
        A :class:`MediaPayload` whose ``mime`` is derived from the bytes.

    Raises:
        MediaSourceError: unusable/unsafe source (URL, directory, device, outside ``base_dir`` ...).
        MediaTooLargeError: more than ``max_bytes`` bytes.
        UnsupportedMediaTypeError: not a PNG/JPEG/WebP/GIF.
        MalformedMediaError: right signature, broken structure.
    """
    limit = positive_int("max_bytes", max_bytes)
    data, extension_mime = _read_any(source, limit, base_dir)
    return _build_payload(data, declared_mime=declared_mime, extension_mime=extension_mime)


def _read_any(
    obj: object, max_bytes: int, base_dir: str | os.PathLike[str] | None
) -> tuple[bytes, str | None]:
    """Dispatch on the runtime type of ``obj`` (callers may pass anything, including junk)."""
    if _is_bytes_like(obj):
        return _read_bytes_like(obj, max_bytes), None
    if _is_path_like(obj):
        path = _resolve_path(obj, base_dir)
        return _read_file(path, max_bytes), mime_for_extension(path.name)
    if callable(getattr(obj, "read", None)):
        data = _read_stream(cast("IO[bytes]", obj), max_bytes)
        name = getattr(obj, "name", None)
        return data, mime_for_extension(name) if isinstance(name, str) else None
    msg = f"Unsupported media source type: {type(obj).__name__}"
    raise MediaSourceError(msg)


async def aread_media_source(
    source: MediaSource,
    *,
    max_bytes: int = Limits.IMAGE_MAX_BYTES,
    base_dir: str | os.PathLike[str] | None = None,
    declared_mime: str | None = None,
) -> MediaPayload:
    """Async twin of :func:`read_media_source` (blocking I/O runs in a worker thread).

    In-memory sources are validated inline without a thread hop.
    """
    if _is_bytes_like(source):
        return read_media_source(
            source, max_bytes=max_bytes, base_dir=base_dir, declared_mime=declared_mime
        )
    return await asyncio.to_thread(
        read_media_source,
        source,
        max_bytes=max_bytes,
        base_dir=base_dir,
        declared_mime=declared_mime,
    )
